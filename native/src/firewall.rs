//! `firewall-help`: the UFW commands a user can run so that AirPlay speakers
//! reach PipeWire, as text (the contract is in `main.rs`).
//!
//! PipeWire's RAOP sink receives timing and control traffic from each speaker
//! on UDP 6001-6002. The suggested rule is scoped to the speakers' network:
//! only the most specific local subnet that holds them (on the interface that
//! reaches them) may send to those ports, so they stay closed on any other
//! network the computer joins later. A rule for every address (/0) is never
//! suggested.
//!
//! This module only computes text. It never runs `ufw`, `sudo` or `pkexec`
//! and never reads the firewall. Its one child is the unprivileged `ip`. The
//! interface and the network go into text that a user pastes into a shell,
//! so both are built from validated values only: `valid_interface` and the
//! canonical form of a parsed network. The comment is one of two fixed forms
//! (`RecordedRule::comment`).

use std::ffi::{OsStr, OsString};
use std::fs::File;
use std::io::{self, Read, Seek};
use std::net::IpAddr;
use std::os::fd::{AsFd, AsRawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Duration, Instant};

use foamy_helper::{Failure, json};
use rustix::fs::{self, AtFlags, Mode, OFlags, RenameFlags};
use rustix::io::Errno;
use serde::de::{self, Deserialize, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Value, json};

use crate::py;
use crate::run::{Runner, System};

const PORT_RANGE: &str = "6001:6002";
const COMMENT: &str = "Foamy Audio AirPlay";
const MAX_RECORD: u64 = 1 << 20;
/// The AirPlay scan accepts this many receivers; more peers are an error.
const MAX_PEERS: usize = 256;
/// Earlier versions added one rule per network of the speakers. A record
/// with more rules than this is not one of theirs.
const MAX_RULES: usize = 256;
/// The caller wraps this tool in `timeout 30s`: reply before that, also when
/// `ip` hangs for many peers.
const RUN_BUDGET: Duration = Duration::from_secs(25);
/// How long `--forget` waits for the record lock, inside the run budget.
const LOCK_WAIT: Duration = Duration::from_secs(10);
/// The UI shows this much of `details`; `ip` can print megabytes.
const MAX_DETAIL: usize = 2000;
const USAGE: &str =
    "usage: foamy-audio-helper firewall-help [--peer ADDRESS]... | --forget --revision REVISION";
const REPLY: &str = "REPLY";

// ---- networks --------------------------------------------------------------

/// An IP network with its host bits cleared (Python's `ip_network`). Its
/// text form holds only hex digits, `.`, `:` and `/`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct Net {
    addr: IpAddr,
    prefix: u8,
}

fn max_prefix(addr: IpAddr) -> u8 {
    if addr.is_ipv4() { 32 } else { 128 }
}

fn masked(addr: IpAddr, prefix: u8) -> IpAddr {
    match addr {
        IpAddr::V4(v4) => {
            let mask = u32::MAX.checked_shl(32 - u32::from(prefix)).unwrap_or(0);
            IpAddr::V4((u32::from(v4) & mask).into())
        }
        IpAddr::V6(v6) => {
            let mask = u128::MAX.checked_shl(128 - u32::from(prefix)).unwrap_or(0);
            IpAddr::V6((u128::from(v6) & mask).into())
        }
    }
}

impl Net {
    fn host(addr: IpAddr) -> Net {
        Net {
            addr,
            prefix: max_prefix(addr),
        }
    }

    fn contains(&self, addr: IpAddr) -> bool {
        addr.is_ipv4() == self.addr.is_ipv4() && masked(addr, self.prefix) == self.addr
    }
}

impl std::fmt::Display for Net {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}/{}", self.addr, self.prefix)
    }
}

/// `ip_address(text)`: IPv4 dotted quads or IPv6 (no zone IDs).
fn address(text: &str) -> Option<IpAddr> {
    text.parse().ok()
}

/// A prefix from an IPv4 netmask (`255.255.255.0`) or hostmask (`0.0.0.255`).
fn mask_prefix(text: &str) -> Option<u8> {
    let IpAddr::V4(mask) = address(text)? else {
        return None;
    };
    let contiguous = |bits: u32| {
        let zeros = bits.trailing_zeros();
        let prefix = 32 - zeros;
        let ones = bits.checked_shr(zeros).unwrap_or(0);
        let all = 1u64.checked_shl(prefix).map_or(u64::MAX, |v| v - 1);
        (u64::from(ones) == all).then_some(prefix as u8)
    };
    let bits = u32::from(mask);
    contiguous(bits).or_else(|| contiguous(!bits))
}

/// `ip_network(text, strict)`: `address[/prefix]`; IPv4 also takes a
/// netmask or hostmask. `strict` refuses host bits.
fn network(text: &str, strict: bool) -> Option<Net> {
    let mut parts = text.split('/');
    let addr = address(parts.next()?)?;
    let prefix = match parts.next() {
        None => max_prefix(addr),
        Some(prefix) if !prefix.is_empty() && prefix.bytes().all(|b| b.is_ascii_digit()) => {
            let value: u64 = prefix.parse().ok()?;
            u8::try_from(value)
                .ok()
                .filter(|&p| p <= max_prefix(addr))?
        }
        Some(prefix) if addr.is_ipv4() => mask_prefix(prefix)?,
        Some(_) => return None,
    };
    if parts.next().is_some() {
        return None;
    }
    let net = masked(addr, prefix);
    if strict && net != addr {
        return None;
    }
    Some(Net { addr: net, prefix })
}

/// The words of UFW's rule grammar (`ufw/parser.py`, `UFWCommandRule.parse`)
/// that it looks for anywhere in a rule. An interface with one of these
/// names makes `ufw` read the command as another rule or refuse it.
const UFW_WORDS: [&str; 10] = [
    "in", "out", "proto", "from", "to", "port", "app", "comment", "log", "log-all",
];

/// `[A-Za-z0-9_.-]{1,15}`, and no word of UFW's rule grammar: a name the
/// command can hold as its interface.
fn valid_interface(name: &str) -> bool {
    (1..=15).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'.' || b == b'-')
        && !UFW_WORDS.contains(&name)
}

// ---- commands --------------------------------------------------------------

/// What one rule covers: an interface and a network. Only `new` builds one,
/// so every scope that reaches command text has a valid interface name.
#[derive(Debug, Clone, PartialEq, Eq)]
struct Scope {
    interface: String,
    network: Net,
}

impl Scope {
    fn new(interface: &str, network: Net) -> Option<Scope> {
        valid_interface(interface).then(|| Scope {
            interface: interface.into(),
            network,
        })
    }

    fn rule(&self, comment: &str) -> String {
        format!(
            "allow in on {} proto udp from {} to any port {PORT_RANGE} comment '{comment}'",
            self.interface, self.network
        )
    }

    fn allow_command(&self, comment: &str) -> String {
        format!("sudo ufw {}", self.rule(comment))
    }

    fn delete_command(&self, comment: &str) -> String {
        format!("sudo ufw delete {}", self.rule(comment))
    }

    fn to_json(&self, command: String) -> Value {
        json!({"interface": self.interface, "network": self.network.to_string(), "command": command})
    }
}

// ---- record ----------------------------------------------------------------

/// A rule an earlier version added with `ufw allow`.
struct RecordedRule {
    scope: Scope,
    // Later versions tagged the comment with the user; the first ones used
    // the same comment for every user's rules.
    user_tagged: bool,
}

impl RecordedRule {
    /// The comment the rule has in UFW. `ufw delete` needs it to match.
    fn comment(&self) -> String {
        if self.user_tagged {
            format!("{COMMENT} uid {}", rustix::process::getuid().as_raw())
        } else {
            COMMENT.into()
        }
    }
}

fn record_path() -> PathBuf {
    let set = |name: &str| std::env::var_os(name).filter(|value| !value.is_empty());
    let base = set("XDG_STATE_HOME").map(PathBuf::from).unwrap_or_else(|| {
        PathBuf::from(set("HOME").unwrap_or_else(|| "/".into())).join(".local/state")
    });
    base.join("foamy-audio/firewall.json")
}

/// Why a file is not a record.
#[derive(Debug, PartialEq)]
enum RecordError {
    TooManyRules,
    Invalid(String),
}

const TOO_MANY_RULES: &str = "more rules than a record can hold";

/// One rule of the record file, as written.
struct RawRule {
    interface: String,
    network: String,
    user_tagged: bool,
}

/// Stores a field's value. A key that is there twice is an error: a JSON
/// map would keep only the last one, and the user would be shown (and
/// Forget would delete) a file with content nobody saw.
fn field<'de, A, T>(map: &mut A, slot: &mut Option<T>, key: &str) -> Result<(), A::Error>
where
    A: MapAccess<'de>,
    T: Deserialize<'de>,
{
    if slot.is_some() {
        return Err(de::Error::custom(format!("the key {key:?} is there twice")));
    }
    *slot = Some(map.next_value()?);
    Ok(())
}

impl<'de> Deserialize<'de> for RawRule {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Rule;
        impl<'de> Visitor<'de> for Rule {
            type Value = RawRule;
            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a rule with interface, network and optional userTagged")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<RawRule, A::Error> {
                let (mut interface, mut network, mut user_tagged) = (None, None, None);
                while let Some(key) = map.next_key::<String>()? {
                    match key.as_str() {
                        "interface" => field(&mut map, &mut interface, &key)?,
                        "network" => field(&mut map, &mut network, &key)?,
                        "userTagged" => field(&mut map, &mut user_tagged, &key)?,
                        _ => {
                            return Err(de::Error::custom(format!(
                                "a rule has the key {key:?} that no record has"
                            )));
                        }
                    }
                }
                Ok(RawRule {
                    interface: interface.ok_or_else(|| de::Error::missing_field("interface"))?,
                    network: network.ok_or_else(|| de::Error::missing_field("network"))?,
                    user_tagged: user_tagged.unwrap_or(false),
                })
            }
        }
        deserializer.deserialize_map(Rule)
    }
}

/// The `rules` list, read one by one and never past the limit.
struct RawRules(Vec<RawRule>);

impl<'de> Deserialize<'de> for RawRules {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Rules;
        impl<'de> Visitor<'de> for Rules {
            type Value = RawRules;
            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a list of rules")
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<RawRules, A::Error> {
                let mut rules = Vec::new();
                while let Some(rule) = seq.next_element()? {
                    if rules.len() == MAX_RULES {
                        return Err(de::Error::custom(TOO_MANY_RULES));
                    }
                    rules.push(rule);
                }
                Ok(RawRules(rules))
            }
        }
        deserializer.deserialize_seq(Rules)
    }
}

/// The record file: an object with `rules` and nothing else.
struct RawRecord(Vec<RawRule>);

impl<'de> Deserialize<'de> for RawRecord {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Top;
        impl<'de> Visitor<'de> for Top {
            type Value = RawRecord;
            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("an object with rules")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<RawRecord, A::Error> {
                let mut rules: Option<RawRules> = None;
                while let Some(key) = map.next_key::<String>()? {
                    if key != "rules" {
                        return Err(de::Error::custom(format!(
                            "it has the key {key:?} that no record has"
                        )));
                    }
                    field(&mut map, &mut rules, &key)?;
                }
                Ok(RawRecord(
                    rules.ok_or_else(|| de::Error::missing_field("rules"))?.0,
                ))
            }
        }
        deserializer.deserialize_map(Top)
    }
}

/// The rules of a record, exactly as every earlier version wrote it:
/// `{"rules": [{"interface", "network", "userTagged"?}]}`, each key once.
/// Any other key makes it not a record: Forget would delete fields that
/// nobody was shown.
fn parse_record(bytes: &[u8]) -> Result<Vec<RecordedRule>, RecordError> {
    let raw: RawRecord = serde_json::from_slice(bytes).map_err(|error| {
        let why = error.to_string();
        if why.starts_with(TOO_MANY_RULES) {
            RecordError::TooManyRules
        } else {
            RecordError::Invalid(why.chars().take(200).collect())
        }
    })?;
    raw.0
        .iter()
        .map(|rule| {
            let scope = Scope::new(&rule.interface, network(&rule.network, true)?)?;
            Some(RecordedRule {
                scope,
                user_tagged: rule.user_tagged,
            })
        })
        .collect::<Option<Vec<_>>>()
        .ok_or_else(|| RecordError::Invalid("a rule has no valid interface and network".into()))
}

/// Keep the open file and its bounded bytes for the final identity and content checks.
struct Record {
    file: File,
    rules: Vec<RecordedRule>,
    bytes: Vec<u8>,
}

/// Names the content of a record, so that `--forget` deletes only the
/// record the user was shown: the length and the 64-bit FNV-1a hash of its
/// bytes. It tells an edited record from the shown one; it is no defence
/// against a forged one (the file is the user's own).
fn revision(bytes: &[u8]) -> String {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for &byte in bytes {
        hash = (hash ^ u64::from(byte)).wrapping_mul(0x0000_0100_0000_01b3);
    }
    format!("{:x}-{hash:016x}", bytes.len())
}

/// `[0-9a-f-]{1,40}`: the shape of a revision.
fn valid_revision(text: &str) -> bool {
    (1..=40).contains(&text.len())
        && text
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b) || b == b'-')
}

/// `None`: there is no record.
fn read_record(path: &Path) -> Result<Option<Record>, String> {
    let file = match crate::open_owned_record(path) {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(format!("Cannot read {}: {error}", path.display())),
    };
    let bytes = foamy_helper::io::read_limited(&file, MAX_RECORD)
        .map_err(|error| format!("Cannot read {}: {error}", path.display()))?;
    let rules = parse_record(&bytes).map_err(|why| match why {
        RecordError::TooManyRules => format!(
            "The record has more than {MAX_RULES} rules, too many to show. Open the file to see them: {}",
            path.display()
        ),
        RecordError::Invalid(why) => {
            format!("Invalid firewall rule record ({why}): {}", path.display())
        }
    })?;
    Ok(Some(Record { file, rules, bytes }))
}

/// The record part of the reply: the delete command of every recorded rule.
fn record_reply(path: &Path, record: &Result<Option<Record>, String>) -> Value {
    let shown = path.display().to_string();
    match record {
        Ok(None) => {
            json!({"state": "none", "path": shown, "details": "", "revision": "", "commands": []})
        }
        Ok(Some(record)) => {
            let commands: Vec<Value> = record
                .rules
                .iter()
                .map(|rule| {
                    rule.scope
                        .to_json(rule.scope.delete_command(&rule.comment()))
                })
                .collect();
            let state = if commands.is_empty() { "none" } else { "rules" };
            json!({"state": state, "path": shown, "details": "", "revision": revision(&record.bytes), "commands": commands})
        }
        Err(detail) => {
            json!({"state": "invalid", "path": shown, "details": detail, "revision": "", "commands": []})
        }
    }
}

/// The lock file next to the record. The earlier versions took an exclusive
/// `flock` on it around every read-modify-write of the record.
fn lock_path(record: &Path) -> PathBuf {
    let mut lock = record.as_os_str().to_os_string();
    lock.push(".lock");
    PathBuf::from(lock)
}

/// Why `--forget` did not get the record lock.
#[derive(Debug)]
enum LockError {
    /// Another process held it for the whole wait.
    Busy,
    Failed(String),
}

/// Takes the lock of the earlier versions (same file, same kind of lock,
/// same checks of the file), waiting at most `wait`. The lock file is
/// created when missing, as they did, and stays in place: a lock file that
/// is removed lets two holders lock two different files.
fn lock_record(record: &Path, wait: Duration) -> Result<File, LockError> {
    let path = lock_path(record);
    let failed =
        |error: io::Error| LockError::Failed(format!("Cannot lock {}: {error}", path.display()));
    let flags = OFlags::RDWR
        | OFlags::CREATE
        | OFlags::NOFOLLOW
        | OFlags::NOCTTY
        | OFlags::NONBLOCK
        | OFlags::CLOEXEC;
    let file = File::from(
        rustix::fs::open(&path, flags, Mode::from_raw_mode(0o600))
            .map_err(|error| failed(error.into()))?,
    );
    let meta = file.metadata().map_err(failed)?;
    if !meta.is_file()
        || meta.uid() != rustix::process::geteuid().as_raw()
        || meta.mode() & 0o022 != 0
        || meta.len() != 0
    {
        return Err(LockError::Failed(format!(
            "Expected an empty lock file owned and writable only by this user: {}",
            path.display()
        )));
    }
    let deadline = Instant::now() + wait;
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(file),
            Err(std::fs::TryLockError::WouldBlock) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(std::fs::TryLockError::WouldBlock) => return Err(LockError::Busy),
            Err(std::fs::TryLockError::Error(error)) => return Err(failed(error)),
        }
    }
}

// A single slot bounds interrupted operations. An occupied slot is never reused.
const FORGET_DIR: &str = ".firewall-forget";

fn private_dir(at: impl AsFd, path: &Path) -> io::Result<File> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC | OFlags::NOFOLLOW;
    let private = File::from(fs::openat(at, path, flags, Mode::empty())?);
    let meta = private.metadata()?;
    if meta.uid() != rustix::process::geteuid().as_raw() || meta.mode() & 0o077 != 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "expected a private Forget directory owned by this user",
        ));
    }
    Ok(private)
}

fn pending_forget(path: &Path) -> Result<Option<PathBuf>, String> {
    let dir = path.with_file_name(FORGET_DIR);
    let failed = |e: io::Error| format!("Cannot check {}: {e}", dir.display());
    let private = match private_dir(fs::CWD, &dir) {
        Ok(private) => private,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(failed(e)),
    };
    // At most the two dot entries and one real entry: never enumerate a user's files.
    for entry in fs::Dir::read_from(private).map_err(|e| failed(e.into()))? {
        let entry = entry.map_err(|e| failed(e.into()))?;
        let name = entry.file_name().to_bytes();
        if name != b"." && name != b".." {
            return Ok(Some(dir.join(OsStr::from_bytes(name))));
        }
    }
    Ok(None)
}

fn review_retained(retained: &Path) -> String {
    format!(
        "Review the retained entry at {} before retrying Forget",
        retained.display()
    )
}

struct ForgetSlot<'a> {
    path: &'a Path,
    name: &'a OsStr,
    parent: File,
    private: File,
    saved_name: String,
    retained: PathBuf,
}

impl<'a> ForgetSlot<'a> {
    fn open(path: &'a Path) -> io::Result<Self> {
        let name = path.file_name().ok_or(io::ErrorKind::InvalidInput)?;
        let parent_path = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
        let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC;
        let parent = File::from(fs::open(parent_path, flags, Mode::empty())?);
        match fs::mkdirat(&parent, FORGET_DIR, Mode::from_raw_mode(0o700)) {
            Ok(()) | Err(Errno::EXIST) => {}
            Err(error) => return Err(error.into()),
        }
        let private = private_dir(&parent, Path::new(FORGET_DIR))?;
        parent.sync_all()?;
        // An editor may still save to an earlier recovery path after the user moved
        // its contents away. Give this capture a fresh name inside the private directory.
        let mut nonce = [0; 16];
        File::open("/dev/urandom")?.read_exact(&mut nonce)?;
        let saved_name = format!("firewall-{:032x}.json", u128::from_ne_bytes(nonce));
        let retained = parent_path.join(FORGET_DIR).join(&saved_name);
        Ok(Self {
            path,
            name,
            parent,
            private,
            saved_name,
            retained,
        })
    }

    fn capture(&self) -> Result<bool, String> {
        match fs::renameat_with(
            &self.parent,
            self.name,
            &self.private,
            &self.saved_name,
            RenameFlags::NOREPLACE,
        ) {
            Ok(()) => Ok(true),
            Err(Errno::NOENT) => Ok(false),
            Err(Errno::EXIST) => Err(review_retained(&self.retained)),
            Err(error) => Err(format!(
                "Cannot move {} to {}: {error}",
                self.path.display(),
                self.retained.display()
            )),
        }
    }

    fn sync_capture(&self) -> io::Result<()> {
        self.private.sync_all()?;
        self.parent.sync_all()
    }

    fn finish(&self, record: Record) -> Result<&'static str, String> {
        let outcome = self.check_and_remove(record);
        if matches!(outcome, Ok("forgotten")) {
            // Removal already succeeded. An fsync failure cannot be rolled back.
            self.private
                .sync_all()
                .map_err(|e| format!("Cannot confirm removal of {}: {e}", self.path.display()))?;
            return Ok("forgotten");
        }
        // Restore the actual captured entry, including a symlink or a still-open inode.
        // A new editor save at the public name always wins.
        fs::renameat_with(
            &self.private,
            &self.saved_name,
            &self.parent,
            self.name,
            RenameFlags::NOREPLACE,
        )
        .map_err(|e| {
            format!(
                "Retained the entry at {} because it could not be restored to {}: {e}",
                self.retained.display(),
                self.path.display()
            )
        })?;
        self.parent
            .sync_all()
            .and_then(|()| self.private.sync_all())
            .map_err(|e| format!("Cannot confirm restoration of {}: {e}", self.path.display()))?;
        outcome.map_err(|e| format!("Could not forget {}: {e}", self.path.display()))
    }

    fn check_and_remove(&self, mut record: Record) -> io::Result<&'static str> {
        self.sync_capture()?;
        let checked = record.file.metadata()?;
        let captured = fs::statat(&self.private, &self.saved_name, AtFlags::SYMLINK_NOFOLLOW)?;
        if (captured.st_dev, captured.st_ino) != (checked.dev(), checked.ino())
            || checked.uid() != rustix::process::geteuid().as_raw()
            || checked.mode() & 0o022 != 0
        {
            return Ok("changed");
        }
        // A Linux read lease refuses even a writer that has not written yet.
        // Take it after capture so opens of the public name now reach a new entry.
        // This single-purpose command starts no other SIGIO users. A lease-break
        // request must leave time to return the file and the recovery information.
        // SAFETY: SIG_IGN is a valid disposition for SIGIO.
        if unsafe { libc::signal(libc::SIGIO, libc::SIG_IGN) } == libc::SIG_ERR {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: the descriptor is open and F_SETLEASE takes an integer lock type.
        if unsafe { libc::fcntl(record.file.as_raw_fd(), libc::F_SETLEASE, libc::F_RDLCK) } == -1 {
            let e = io::Error::last_os_error();
            return Err(if e.kind() == io::ErrorKind::WouldBlock {
                io::Error::new(
                    e.kind(),
                    "a writer has the record open; finish the edit and retry",
                )
            } else {
                io::Error::new(
                    e.kind(),
                    format!("cannot protect the record with a Linux read lease: {e}"),
                )
            });
        }
        record.file.rewind()?;
        let bytes = foamy_helper::io::read_limited(&record.file, MAX_RECORD)?;
        if bytes != record.bytes {
            return Ok("changed");
        }
        // F_GETLEASE also reports a pending writer asking to break our lease.
        // SAFETY: the descriptor stays open through unlink and fcntl takes no argument.
        match unsafe { libc::fcntl(record.file.as_raw_fd(), libc::F_GETLEASE) } {
            libc::F_RDLCK => {}
            -1 => return Err(io::Error::last_os_error()),
            _ => return Err(io::ErrorKind::WouldBlock.into()),
        }
        fs::unlinkat(&self.private, &self.saved_name, AtFlags::empty())?;
        Ok("forgotten")
    }
}

fn remove_read_record(path: &Path, record: Record) -> Result<&'static str, String> {
    let slot = ForgetSlot::open(path)
        .map_err(|error| format!("Cannot prepare to forget {}: {error}", path.display()))?;
    if !slot.capture()? {
        return Ok("changed");
    }
    slot.finish(record)
}

/// Under the record lock: reads the record again with every check and
/// deletes it only when it is the record the user was shown (revision
/// `shown`). An unreadable or invalid file is reported and stays.
fn forget_locked(path: &Path, shown: &str) -> Result<&'static str, String> {
    if let Some(retained) = pending_forget(path)? {
        return Err(review_retained(&retained));
    }
    let Some(record) = read_record(path)? else {
        return Ok("none");
    };
    if revision(&record.bytes) != shown {
        return Ok("changed");
    }
    remove_read_record(path, record)
}

/// `--forget`: the reply and the exit code. The re-read, the comparison and
/// the delete run under the lock the earlier versions wrote the record
/// under. Editors need not take that lock: only the captured entry can be deleted.
fn forget(path: &Path, shown: &str, wait: Duration) -> (Value, u8) {
    let reply = |state: &str, details: String, code: u8| {
        (json!({"state": state, "details": details}), code)
    };
    // Without a file at the name there is nothing to delete, and no lock
    // file (or state directory) is created for it.
    match std::fs::symlink_metadata(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => match pending_forget(path) {
            Ok(None) => return reply("none", String::new(), 0),
            Err(why) => return reply("error", why, 1),
            Ok(Some(_)) => {}
        },
        _ => {}
    }
    let _lock = match lock_record(path, wait) {
        Ok(lock) => lock,
        Err(LockError::Busy) => {
            return reply(
                "busy",
                format!(
                    "Another program holds {}; the record was left in place",
                    lock_path(path).display()
                ),
                1,
            );
        }
        Err(LockError::Failed(detail)) => return reply("error", detail, 1),
    };
    match forget_locked(path, shown) {
        Ok(state) => reply(state, String::new(), 0),
        Err(detail) => reply("error", detail, 1),
    }
}

// ---- scope -----------------------------------------------------------------

fn run_ip(runner: &mut dyn Runner, argv: &[&str]) -> Result<Value, String> {
    let result = runner.run(argv)?;
    if result.code != 0 {
        let detail = py::strip(result.diagnostics());
        return Err(if detail.is_empty() {
            "ip failed".into()
        } else {
            detail.chars().take(MAX_DETAIL).collect()
        });
    }
    serde_json::from_str(&result.stdout).map_err(|error| error.to_string())
}

/// The interface and network through which this computer reaches a speaker.
fn scope_for(peer: IpAddr, runner: &mut dyn Runner) -> Result<Scope, String> {
    let shown = peer.to_string();
    let routes = run_ip(runner, &["ip", "-j", "route", "get", &shown])?;
    let empty = Map::new();
    let route = match &routes {
        routes if !py::truthy(routes) => &empty,
        Value::Array(routes) => routes[0]
            .as_object()
            .ok_or("ip returned an unexpected route")?,
        _ => return Err("ip returned an unexpected route".into()),
    };
    // The whole name, as the command will name it. A name the command cannot
    // hold (it may have an "@" or a space) is an error, never a shorter name:
    // that would be another interface.
    let interface = route.get("dev").and_then(Value::as_str).unwrap_or("");
    if !valid_interface(interface) {
        return Err(format!("No local interface reaches {shown}."));
    }
    // A routed speaker (not on the local subnet) gets a rule for its address
    // only. So does one that no local network of the interface holds.
    let mut net = Net::host(peer);
    let mut best: Option<Net> = None;
    let mut on_link = match route.get("gateway") {
        None | Some(Value::Null) => true,
        Some(Value::String(gateway)) if gateway.is_empty() => true,
        Some(Value::String(gateway)) if address(gateway).is_some() => false,
        _ => return Err("ip returned an unexpected route".into()),
    };
    // A next hop of the other address family (an IPv4 route through an IPv6
    // router) is printed as `via`, not `gateway`: also a routed speaker.
    if !matches!(route.get("via"), None | Some(Value::Null)) {
        on_link = false;
    }
    if on_link {
        let family = if peer.is_ipv6() { "-6" } else { "-4" };
        let links = run_ip(
            runner,
            &["ip", "-j", family, "addr", "show", "dev", interface],
        )?;
        let unexpected = || "ip returned an unexpected address list".to_string();
        for link in links.as_array().ok_or_else(unexpected)? {
            let link = link.as_object().ok_or_else(unexpected)?;
            // Only the addresses of the interface the command names.
            if link.get("ifname").and_then(Value::as_str) != Some(interface) {
                continue;
            }
            let infos = match link.get("addr_info") {
                None => continue,
                Some(Value::Array(infos)) => infos,
                Some(_) => return Err(unexpected()),
            };
            for info in infos {
                let info = info.as_object().ok_or_else(unexpected)?;
                let (Some(local), Some(prefix)) = (info.get("local"), info.get("prefixlen")) else {
                    continue;
                };
                // A point-to-point address: `ip` prints the other end as
                // `address`, and the prefix is that end's, not a local
                // network. The key decides, whatever its value is.
                if info.contains_key("address") {
                    continue;
                }
                let Some(local) = network(
                    &format!("{}/{}", py::str_of(local), py::str_of(prefix)),
                    false,
                ) else {
                    continue;
                };
                // The most specific network that holds the speaker. Two
                // networks of one length that hold one address are the same
                // network, so the longest prefix names exactly one. A /0
                // holds every address: it is never suggested.
                if local.prefix > 0
                    && local.contains(peer)
                    && best.is_none_or(|best| local.prefix > best.prefix)
                {
                    best = Some(local);
                }
            }
        }
    }
    if let Some(best) = best {
        net = best;
    }
    Scope::new(interface, net).ok_or_else(|| format!("No local interface reaches {shown}."))
}

/// One allow command per distinct scope of the peers, in first-seen order.
///
/// UFW treats an `allow` that equals an existing rule except for its comment
/// as a change of that comment. So for a scope that a recorded rule already
/// covers the command carries that rule's comment (of the first such rule):
/// it adds the rule when it is gone, changes nothing when it is there, and
/// the recorded delete command matches in both cases.
fn allow_commands(
    peers: &[IpAddr],
    runner: &mut dyn Runner,
    recorded: &[RecordedRule],
) -> Result<Vec<Value>, String> {
    let mut scopes: Vec<Scope> = Vec::new();
    for &peer in peers {
        let scope = scope_for(peer, runner)?;
        if !scopes.contains(&scope) {
            scopes.push(scope);
        }
    }
    Ok(scopes
        .iter()
        .map(|scope| {
            let comment = recorded
                .iter()
                .find(|rule| rule.scope == *scope)
                .map_or_else(|| COMMENT.to_string(), RecordedRule::comment);
            scope.to_json(scope.allow_command(&comment))
        })
        .collect())
}

// ---- entry -----------------------------------------------------------------

/// Report an abandoned capture only after its owner has released the lock.
fn abandoned_capture(path: &Path) -> Result<Option<PathBuf>, String> {
    if pending_forget(path)?.is_none() {
        return Ok(None);
    }
    let lock_path = lock_path(path);
    let problem = |e: &dyn std::fmt::Display| format!("Cannot check {}: {e}", lock_path.display());
    let _lock = match crate::open_owned_record(&lock_path) {
        Ok(lock) => match lock.try_lock_shared() {
            Ok(()) => Some(lock),
            Err(std::fs::TryLockError::WouldBlock) => return Ok(None),
            Err(e) => return Err(problem(&e)),
        },
        Err(e) if e.kind() == io::ErrorKind::NotFound => None,
        Err(e) => return Err(problem(&e)),
    };
    // The capture we first observed may have finished while we opened the lock.
    pending_forget(path)
}

fn help(peers: &[IpAddr], runner: &mut dyn Runner, path: &Path) -> (Value, u8) {
    let retained = abandoned_capture(path);
    let mut record = read_record(path);
    let mut displayed_path = path;
    let mut recovery = None;
    match &retained {
        Ok(Some(saved)) if matches!(&record, Ok(Some(r)) if !r.rules.is_empty()) => {
            // Keep the new record's commands and UFW comments visible alongside the warning.
            recovery = Some(review_retained(saved));
        }
        Ok(Some(saved)) => {
            displayed_path = saved;
            record = Err(review_retained(saved));
        }
        Err(why) if matches!(record, Ok(None)) => record = Err(why.clone()),
        Err(why) => recovery = Some(why.clone()),
        Ok(None) => {}
    }
    // An invalid record changes no suggestion: the speakers' command stays
    // usable next to the report.
    let recorded: &[RecordedRule] = match &record {
        Ok(Some(record)) => &record.rules,
        _ => &[],
    };
    let (state, details, commands) = match allow_commands(peers, runner, recorded) {
        Ok(commands) if commands.is_empty() => ("nopeers", String::new(), commands),
        Ok(commands) => ("ok", String::new(), commands),
        Err(detail) => ("error", detail, Vec::new()),
    };
    let mut reply = record_reply(displayed_path, &record);
    if let Ok(Some(saved)) = retained {
        reply["recoveryPath"] = saved.display().to_string().into();
    }
    if let Some(warning) = recovery {
        reply["details"] = warning.into();
    }
    (
        json!({"state": state, "details": details, "commands": commands, "record": reply}),
        u8::from(state == "error" || record.is_err()),
    )
}

fn error(details: String, code: u8) -> (Value, u8) {
    (json!({"state": "error", "details": details}), code)
}

fn usage(detail: &str) -> (Value, u8) {
    error(format!("{USAGE}: {detail}"), 2)
}

fn dispatch(parsed: Result<py::Args, py::Usage>) -> (Value, u8) {
    let args = match parsed {
        Ok(args) => args,
        Err(py::Usage(detail)) => return usage(&detail),
    };
    if !args.positional.is_empty() {
        return usage(&format!(
            "unrecognized arguments: {}",
            args.positional.join(" ")
        ));
    }
    let mut raw: Vec<String> = Vec::new();
    for peer in args.values("--peer") {
        if !raw.contains(&peer) {
            raw.push(peer);
        }
    }
    let path = record_path();
    let revisions = args.values("--revision");
    if args.flag("--forget") {
        if !raw.is_empty() {
            return usage("--forget takes no --peer");
        }
        let [shown] = revisions.as_slice() else {
            return usage("--forget needs one --revision");
        };
        if !valid_revision(shown) {
            return usage("--revision is not a revision");
        }
        return forget(&path, shown, LOCK_WAIT);
    }
    if !revisions.is_empty() {
        return usage("--revision needs --forget");
    }
    if raw.len() > MAX_PEERS {
        return error(format!("more than {MAX_PEERS} --peer addresses"), 1);
    }
    let mut peers = Vec::with_capacity(raw.len());
    for peer in &raw {
        match address(peer) {
            Some(addr) => peers.push(addr),
            None => return error(format!("{peer:?} is not an IPv4 or IPv6 address"), 1),
        }
    }
    let mut local = System {
        timeout: Duration::from_secs(10),
        c_locale: true,
    };
    help(&peers, &mut local, &path)
}

pub fn main(args: Vec<OsString>) -> ExitCode {
    foamy_helper::process::set_run_budget(RUN_BUDGET);
    // `-h`/`--help` counts only where an option can stand, never as the
    // value of `--peer` or after `--`.
    let parsed = py::parse(args, &["--peer", "--revision"], &["--forget"]);
    if parsed.as_ref().is_ok_and(|args| args.help) {
        println!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    json::run(
        move || match dispatch(parsed) {
            (reply, 0) => Ok(reply),
            (reply, code) => Err(Failure::coded(REPLY, reply.to_string()).with_exit_code(code)),
        },
        |failure: &Failure| {
            if failure.code == REPLY
                && let Ok(reply) = serde_json::from_str(&failure.message)
            {
                return reply;
            }
            json!({"state": "error", "details": failure.message})
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::run::tests::Script;

    fn ip(text: &str) -> IpAddr {
        text.parse().unwrap()
    }

    #[test]
    fn networks_parse_like_ipaddress() {
        assert_eq!(
            network("192.0.2.5/24", false).unwrap().to_string(),
            "192.0.2.0/24"
        );
        assert_eq!(network("192.0.2.5/24", true), None);
        assert_eq!(
            network("192.0.2.0/024", true).unwrap().to_string(),
            "192.0.2.0/24"
        );
        assert_eq!(
            network("192.0.2.39", true).unwrap().to_string(),
            "192.0.2.39/32"
        );
        assert_eq!(
            network("10.1.2.3/255.255.0.0", false).unwrap().to_string(),
            "10.1.0.0/16"
        );
        assert_eq!(
            network("10.1.2.3/0.0.255.255", false).unwrap().to_string(),
            "10.1.0.0/16"
        );
        assert_eq!(network("0.0.0.0/0", true).unwrap().to_string(), "0.0.0.0/0");
        assert_eq!(
            network("2001:DB8::1/64", false).unwrap().to_string(),
            "2001:db8::/64"
        );
        for bad in [
            "",
            "x",
            "192.0.2.0/33",
            "192.0.2.0/",
            "192.0.2.0/24/1",
            "2001:db8::/ffff::",
            "192.0.2.0/+24",
            "10.0.0.0/255.0.255.0",
            "01.2.3.4",
            "fe80::1%eth0",
        ] {
            assert_eq!(network(bad, false), None, "{bad}");
        }
        assert!(
            network("192.0.2.0/24", true)
                .unwrap()
                .contains(ip("192.0.2.200"))
        );
        assert!(
            !network("192.0.2.0/24", true)
                .unwrap()
                .contains(ip("::ffff:192.0.2.1"))
        );
    }

    /// The command of a scope for `peer` when `ip` gives these two answers.
    fn command_for(peer: &str, route: &str, addresses: &str) -> Result<String, String> {
        let mut run = Script::new().ok(route).ok(addresses);
        scope_for(ip(peer), &mut run).map(|scope| scope.allow_command(COMMENT))
    }

    // Only the editor process opens the writable descriptor. Parallel tests
    // that fork tools cannot inherit it and spuriously block a read lease.
    fn editor_save(path: &Path, contents: &str) {
        let status = std::process::Command::new("/bin/sh")
            .args(["-c", r#"umask 077; printf '%s' "$2" > "$1""#, "editor"])
            .arg(path)
            .arg(contents)
            .status()
            .unwrap();
        assert!(status.success());
    }

    fn record_at(path: &Path, payload: &Value) -> Record {
        assert!(!path.exists());
        editor_save(path, &payload.to_string());
        read_record(path).unwrap().unwrap()
    }

    /// The delete is for the file that was read. Another record renamed over
    /// the name after the read was never validated: it stays.
    #[test]
    fn forget_keeps_a_record_that_replaced_the_one_that_was_read() {
        let dir = crate::tests::Dir::new();
        let path = dir.0.join("firewall.json");
        let lan = json!({"rules": [{"interface": "wlan0", "network": "192.0.2.0/24"}]});
        let read = record_at(&path, &lan);
        let other = dir.0.join("other.json");
        let wide = json!({"rules": [{"interface": "eth0", "network": "10.0.0.0/8"}]});
        record_at(&other, &wide);
        std::fs::rename(&other, &path).unwrap();
        assert_eq!(remove_read_record(&path, read), Ok("changed"));
        assert_eq!(std::fs::read(&path).unwrap(), wide.to_string().as_bytes());
        // Gone meanwhile: nothing to delete, and not this record any more.
        let read = read_record(&path).unwrap().unwrap();
        std::fs::remove_file(&path).unwrap();
        assert_eq!(remove_read_record(&path, read), Ok("changed"));
        // The file that was read is deleted.
        let read = record_at(&path, &lan);
        assert_eq!(remove_read_record(&path, read), Ok("forgotten"));
        assert!(!path.exists());
    }

    #[test]
    fn forget_keeps_an_in_place_save_after_the_record_was_read() {
        let dir = crate::tests::Dir::new();
        let path = dir.0.join("firewall.json");
        let read = record_at(&path, &json!({"rules": []}));
        let edited = "an editor's new bytes";
        editor_save(&path, edited);
        assert_eq!(remove_read_record(&path, read), Ok("changed"));
        assert_eq!(std::fs::read(&path).unwrap(), edited.as_bytes());
    }

    #[test]
    fn a_save_at_the_public_name_survives_both_removal_and_conflict_recovery() {
        for held_writer in [false, true] {
            let dir = crate::tests::Dir::new();
            let path = dir.0.join("firewall.json");
            let record = record_at(&path, &json!({"rules": []}));
            let editor = held_writer.then(|| File::options().append(true).open(&path).unwrap());
            let slot = ForgetSlot::open(&path).unwrap();
            assert!(slot.capture().unwrap());
            std::fs::write(&path, b"a new public entry").unwrap();
            let result = slot.finish(record);
            assert_eq!(
                std::fs::read(&path).ok().as_deref(),
                Some(b"a new public entry".as_slice()),
                "Forget removed or overwrote the editor's newer public entry"
            );
            if let Some(mut editor) = editor {
                let detail = result.expect_err("an open writer must keep its inode");
                assert!(detail.contains(slot.retained.to_str().unwrap()), "{detail}");
                io::Write::write_all(&mut editor, b"later edit").unwrap();
                drop(editor);
                assert!(
                    std::fs::read(&slot.retained)
                        .unwrap()
                        .ends_with(b"later edit")
                );
            } else {
                assert_eq!(result, Ok("forgotten"));
                assert!(!slot.retained.exists());
            }
        }
    }

    #[test]
    fn a_later_forget_leaves_an_editors_save_to_an_old_recovery_name() {
        let dir = crate::tests::Dir::new();
        let path = dir.0.join("firewall.json");
        record_at(&path, &json!({"rules": []}));
        let interrupted = ForgetSlot::open(&path).unwrap();
        assert!(interrupted.capture().unwrap());
        let previous = pending_forget(&path).unwrap().unwrap();
        std::fs::rename(&previous, dir.0.join("recovered")).unwrap();
        let next = record_at(&path, &json!({"rules": []}));
        let slot = ForgetSlot::open(&path).unwrap();
        assert!(slot.capture().unwrap());
        std::fs::write(&previous, b"a later save from the recovery editor").unwrap();
        assert_eq!(slot.finish(next), Ok("forgotten"));
        assert_eq!(
            std::fs::read(previous).unwrap(),
            b"a later save from the recovery editor"
        );
    }

    #[test]
    fn forget_waits_for_the_record_lock_and_gives_up_as_busy() {
        let dir = crate::tests::Dir::new();
        let path = dir.0.join("firewall.json");
        let read = record_at(&path, &json!({"rules": []}));
        let held = foamy_helper::lock::FileLock::exclusive(&lock_path(&path)).unwrap();
        let (reply, code) = forget(&path, &revision(&read.bytes), Duration::from_millis(60));
        assert_eq!(
            (reply["state"].as_str(), code),
            (Some("busy"), 1),
            "{reply}"
        );
        assert!(path.exists());
        drop(held);
        let (reply, code) = forget(&path, &revision(&read.bytes), Duration::from_millis(60));
        assert_eq!(
            (reply["state"].as_str(), code),
            (Some("forgotten"), 0),
            "{reply}"
        );
        assert!(!path.exists() && lock_path(&path).exists());
    }

    /// The network of the scope for `peer` on an interface with these
    /// `address/prefix` entries, in this order.
    fn network_for(peer: &str, locals: &[&str]) -> String {
        let infos: Vec<Value> = locals
            .iter()
            .map(|local| {
                let (address, prefix) = local.split_once('/').unwrap();
                json!({"local": address, "prefixlen": prefix.parse::<u8>().unwrap()})
            })
            .collect();
        let route = json!([{"dst": peer, "dev": "wlan0"}]).to_string();
        let mut run = Script::new()
            .ok(&route)
            .ok(&json!([{"ifname": "wlan0", "addr_info": infos}]).to_string());
        scope_for(ip(peer), &mut run).unwrap().network.to_string()
    }

    #[test]
    fn the_most_specific_network_that_holds_the_speaker_is_suggested() {
        for (peer, locals, expected) in [
            (
                "10.1.2.39",
                vec!["10.1.2.10/24", "10.1.0.10/16"],
                "10.1.2.0/24",
            ),
            (
                "10.1.2.39",
                vec!["10.1.0.10/16", "10.1.2.10/24"],
                "10.1.2.0/24",
            ),
            (
                "10.1.2.39",
                vec!["10.1.2.10/24", "10.1.0.10/16", "10.1.2.33/27"],
                "10.1.2.32/27",
            ),
            // Only the wider one holds this speaker.
            (
                "10.1.9.9",
                vec!["10.1.2.10/24", "10.1.0.10/16"],
                "10.1.0.0/16",
            ),
            // Two addresses in one network: that network.
            (
                "10.1.2.39",
                vec!["10.1.2.10/24", "10.1.2.11/24"],
                "10.1.2.0/24",
            ),
            // A /0 holds every address: the speaker's own address instead.
            ("10.1.2.39", vec!["10.1.2.10/0"], "10.1.2.39/32"),
            (
                "10.1.2.39",
                vec!["10.1.2.10/0", "10.1.0.10/16"],
                "10.1.0.0/16",
            ),
            (
                "10.1.2.39",
                vec!["10.1.0.10/16", "10.1.2.10/0"],
                "10.1.0.0/16",
            ),
            ("10.1.2.39", vec!["192.0.2.10/24"], "10.1.2.39/32"),
            (
                "2001:db8::39",
                vec!["2001:db8::1/32", "2001:db8::2/64"],
                "2001:db8::/64",
            ),
            (
                "2001:db8::39",
                vec!["2001:db8::2/64", "2001:db8::1/32"],
                "2001:db8::/64",
            ),
            ("2001:db8::39", vec!["2001:db8::1/0"], "2001:db8::39/128"),
        ] {
            assert_eq!(network_for(peer, &locals), expected, "{peer} {locals:?}");
        }
    }

    /// A word of UFW's grammar is refused only as the whole name.
    #[test]
    fn interface_names_that_only_look_like_ufw_words_are_fine() {
        for name in [
            "on", "any", "From", "from0", "into", "log0", "allow", "wlan0",
        ] {
            assert!(valid_interface(name), "{name}");
        }
    }

    #[test]
    fn a_revision_names_the_content() {
        assert_eq!(revision(b""), "0-cbf29ce484222325");
        assert_eq!(revision(b"a"), "1-af63dc4c8601ec8c");
        assert_ne!(revision(b"{\"rules\":[]}"), revision(b"{\"rules\":[] }"));
        assert!(valid_revision(&revision(&[0; 1 << 20])));
        for bad in ["", "x", "1-AF", "1 2", &"a".repeat(41)] {
            assert!(!valid_revision(bad), "{bad:?}");
        }
    }

    /// A user pastes the command into a shell. Whatever `ip` answers, the
    /// command holds only the fixed words, a valid interface name and a
    /// canonical network, or there is no command.
    #[test]
    fn a_hostile_ip_answer_never_reaches_the_command_text() {
        let lan = r#"[{"ifname":"wlan0","addr_info":[{"local":"192.0.2.10","prefixlen":24}]}]"#;
        let route = |dev: &str| json!([{"dst": "192.0.2.39", "dev": dev}]).to_string();
        for dev in [
            "wlan0; rm -rf ~",
            "wlan0 from any",
            "$(reboot)",
            "`id`",
            "wlan0'",
            "wl\"an0",
            "wlan0\nsudo reboot",
            "wlan0|sh",
            "wlan0&",
            "wl*",
            "wl\\an0",
            "abcdefghijklmnop",
            "",
            "wlän0",
            // The whole name counts: the part before "@" is another interface.
            "eth0@if3",
            "wlan0@; reboot",
            // Words of UFW's rule grammar: `ufw` would read another rule.
            "from",
            "to",
            "in",
            "out",
            "proto",
            "port",
            "app",
            "comment",
            "log",
            "log-all",
        ] {
            assert_eq!(
                command_for("192.0.2.39", &route(dev), lan),
                Err("No local interface reaches 192.0.2.39.".into()),
                "{dev:?}"
            );
        }
        // A local address or prefix that is no network is skipped: the rule
        // then covers the speaker's own address.
        for (local, prefix) in [
            (json!("192.0.2.10; reboot"), json!(24)),
            (json!("192.0.2.10"), json!("24; reboot")),
            (json!("192.0.2.10"), json!("24 to any")),
            (json!("$(id)"), json!(24)),
            (json!("192.0.2.10"), json!(99)),
            (json!(["192.0.2.10"]), json!(24)),
        ] {
            let addresses =
                json!([{"ifname": "wlan0", "addr_info": [{"local": local, "prefixlen": prefix}]}]);
            assert_eq!(
                command_for("192.0.2.39", &route("wlan0"), &addresses.to_string()).unwrap(),
                "sudo ufw allow in on wlan0 proto udp from 192.0.2.39/32 to any port 6001:6002 comment 'Foamy Audio AirPlay'",
                "{addresses}"
            );
        }
        // A gateway that is no address is not a route this helper understands.
        let routed = json!([{"dev": "wlan0", "gateway": "192.0.2.1; reboot"}]).to_string();
        assert_eq!(
            command_for("192.0.2.39", &routed, lan),
            Err("ip returned an unexpected route".into())
        );
    }
}
