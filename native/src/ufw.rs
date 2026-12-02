//! `ufw`: check, add and remove UFW rules that let AirPlay speakers reach
//! PipeWire (was `ufw_check.py`; the contract is in `main.rs`).
//!
//! PipeWire's RAOP sink receives timing and control traffic from each speaker
//! on UDP 6001-6002. The rule added here is scoped to the speakers' network:
//! only the local subnet (on the interface that reaches them) may send to
//! those ports, so they stay closed on any other network the computer joins
//! later. Only `/usr/bin/ufw` is elevated (`/usr/bin/pkexec`), always with
//! arguments built here.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::ffi::OsString;
use std::fs::File;
use std::io;
use std::net::IpAddr;
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::mpsc;
use std::thread;
use std::time::Duration;

use foamy_helper::{Failure, json};
use rustix::fs::{Mode, OFlags};
use serde_json::{Map, Value, json};

use crate::py;
use crate::run::{Runner, System, UfwRunner};

const PORTS: [u16; 2] = [6001, 6002];
const ALL_PORTS: u8 = 0b11;
const PORT_RANGE: &str = "6001:6002";
const LEGACY_PORTS: &str = "6001:6002/udp";
const COMMENT: &str = "Foamy Audio AirPlay";
const PKEXEC: &str = "/usr/bin/pkexec";
const UFW: &str = "/usr/bin/ufw";
const CANCELLED: &str = "Administrator authorization was cancelled or denied.";
const MAX_RECORD: u64 = 1 << 20;
/// How long `open` or `remove` waits for an earlier UFW command holding the
/// record lock. One elevated UFW run may wait up to 120 s for authorization.
const LOCK_WAIT: Duration = Duration::from_secs(130);
const USAGE: &str = "usage: foamy-audio-helper ufw {verify,open,remove} [--peer PEER] [--legacy]";
const REPLY: &str = "REPLY";

// ---- networks --------------------------------------------------------------

/// An IP network with its host bits cleared (Python's `ip_network`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct Net {
    pub addr: IpAddr,
    pub prefix: u8,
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
    pub fn host(addr: IpAddr) -> Net {
        Net {
            addr,
            prefix: max_prefix(addr),
        }
    }

    pub fn contains(&self, addr: IpAddr) -> bool {
        addr.is_ipv4() == self.addr.is_ipv4() && masked(addr, self.prefix) == self.addr
    }
}

impl std::fmt::Display for Net {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}/{}", self.addr, self.prefix)
    }
}

/// `ip_address(text)`: IPv4 dotted quads or IPv6 (no zone IDs).
pub fn address(text: &str) -> Option<IpAddr> {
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
pub fn network(text: &str, strict: bool) -> Option<Net> {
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

/// Python's `repr()` of a string, for error messages.
fn repr(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in text.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => {
                out.push_str(&format!("\\x{:02x}", c as u32))
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// `[A-Za-z0-9_.-]{1,15}`.
pub fn valid_interface(name: &str) -> bool {
    (1..=15).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'.' || b == b'-')
}

// ---- record ----------------------------------------------------------------

/// One rule this helper added: an interface and a network.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Scope {
    pub interface: String,
    pub network: String,
}

impl Scope {
    fn to_json(&self) -> Value {
        json!({"interface": self.interface, "network": self.network})
    }

    fn rule_arguments(&self) -> Vec<String> {
        [
            "in",
            "on",
            &self.interface,
            "proto",
            "udp",
            "from",
            &self.network,
            "to",
            "any",
            "port",
            PORT_RANGE,
        ]
        .iter()
        .map(|s| s.to_string())
        .collect()
    }

    fn allow_command(&self, comment: &str) -> Vec<String> {
        let mut argv = vec![PKEXEC.to_string(), UFW.to_string(), "allow".to_string()];
        argv.extend(self.rule_arguments());
        argv.extend(["comment".to_string(), comment.to_string()]);
        argv
    }

    fn delete_command(&self, comment: &str) -> Vec<String> {
        let mut argv = self.allow_command(comment);
        argv.insert(2, "delete".into());
        argv
    }

    // UFW may update an existing rule's action or comment on allow. Inspect
    // the configured rules (including inactive UFW) before requesting a write.
    fn configured_rule<'a>(&self, rules: &[&'a str]) -> Option<&'a str> {
        let net = network(&self.network, true)?;
        rules.iter().copied().find(|line| {
            let spec = line
                .split_once(" comment '")
                .map_or(*line, |(spec, _)| spec);
            let mut words = spec.split_ascii_whitespace();
            if words.next() != Some("ufw")
                || !matches!(words.next(), Some("allow" | "deny" | "reject" | "limit"))
                || words.next() != Some("in")
                || words.next() != Some("on")
                || words.next() != Some(self.interface.as_str())
            {
                return false;
            }
            let mut words = words.peekable();
            if matches!(words.peek(), Some(&"log" | &"log-all")) {
                words.next();
            }
            if words.peek() == Some(&"from") {
                words.next();
                if words.next().and_then(|n| network(n, true)) != Some(net) {
                    return false;
                }
            } else if net.prefix != 0 {
                return false;
            }
            words.eq(["to", "any", "port", PORT_RANGE, "proto", "udp"])
        })
    }
}

fn user_comment() -> String {
    format!("{COMMENT} uid {}", rustix::process::getuid().as_raw())
}

struct RecordedRule {
    scope: Scope,
    // Earlier releases used the same comment for every user's rules.
    user_tagged: bool,
}

impl RecordedRule {
    fn comment(&self) -> String {
        if self.user_tagged {
            user_comment()
        } else {
            COMMENT.into()
        }
    }
}

const ADDED_COMMAND: [&str; 4] = [PKEXEC, UFW, "show", "added"];
const STATUS_COMMAND: [&str; 4] = [PKEXEC, UFW, "status", "verbose"];
/// The unrestricted rule earlier versions added (from anywhere, every interface).
const LEGACY_DELETE_COMMAND: [&str; 7] = [
    PKEXEC,
    UFW,
    "delete",
    "allow",
    LEGACY_PORTS,
    "comment",
    COMMENT,
];

fn record_path() -> PathBuf {
    let set = |name: &str| std::env::var_os(name).filter(|value| !value.is_empty());
    if let Some(path) = set("FOAMY_AUDIO_FIREWALL_STATE") {
        return PathBuf::from(path);
    }
    let base = set("XDG_STATE_HOME").map(PathBuf::from).unwrap_or_else(|| {
        PathBuf::from(set("HOME").unwrap_or_else(|| "/".into())).join(".local/state")
    });
    base.join("foamy-audio/firewall.json")
}

fn valid_scope(rule: &Value) -> Option<Scope> {
    let interface = rule.get("interface")?.as_str()?;
    let net = rule.get("network")?.as_str()?;
    (valid_interface(interface) && network(net, true).is_some()).then(|| Scope {
        interface: interface.into(),
        network: net.into(),
    })
}

fn read_rules(path: &Path) -> Result<Vec<RecordedRule>, String> {
    let bytes = match crate::read_owned_record(path, MAX_RECORD) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(format!("Cannot read {}: {error}", path.display())),
    };
    let invalid = || format!("Invalid firewall rule record: {}", path.display());
    let payload: Value = serde_json::from_slice(&bytes).map_err(|_| invalid())?;
    payload
        .get("rules")
        .and_then(Value::as_array)
        .ok_or_else(invalid)?
        .iter()
        .map(|rule| {
            Ok(RecordedRule {
                scope: valid_scope(rule).ok_or_else(invalid)?,
                user_tagged: match rule.get("userTagged") {
                    None => false,
                    Some(v) => v.as_bool().ok_or_else(invalid)?,
                },
            })
        })
        .collect()
}

fn lock_path(path: &Path) -> PathBuf {
    let mut lock = path.as_os_str().to_os_string();
    lock.push(".lock");
    PathBuf::from(lock)
}

fn ensure_parent(path: &Path) -> Result<(), String> {
    if let Some(parent) = path
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
    {
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(parent)
            .map_err(|error| format!("cannot create {}: {error}", parent.display()))?;
    }
    Ok(())
}

/// Serializes `firewall.json` read-modify-write operations across concurrent
/// helper processes. A blocked `flock` on its own thread wakes as soon as the
/// holder exits; if `timeout` runs out, that thread stays blocked until exit.
fn lock_record(path: &Path) -> Result<File, String> {
    lock_record_within(path, LOCK_WAIT)
}

fn lock_record_within(path: &Path, timeout: Duration) -> Result<File, String> {
    ensure_parent(path)?;
    let lock = lock_path(path);
    let (sender, receiver) = mpsc::channel();
    thread::Builder::new()
        .spawn(move || sender.send(lock_for_writer(&lock)))
        .map_err(|e| e.to_string())?;
    match receiver.recv_timeout(timeout) {
        Ok(locked) => locked.map_err(|error| error.to_string()),
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            Err("UFW lock worker exited without a result".into())
        }
        Err(mpsc::RecvTimeoutError::Timeout) => Err(format!(
            "another UFW command did not finish within {} seconds",
            timeout.as_secs()
        )),
    }
}

// Keep the existing flock inode for compatibility with older helpers. pkexec
// preserves fd 0 through exec. The empty file supplies EOF and keeps the
// lock alive after helper exit. Exclusive flock on NFS requires write access.
fn lock_for_writer(path: &Path) -> io::Result<File> {
    let flags = OFlags::RDWR
        | OFlags::CREATE
        | OFlags::NOFOLLOW
        | OFlags::NOCTTY
        | OFlags::NONBLOCK
        | OFlags::CLOEXEC;
    let file = File::from(rustix::fs::open(path, flags, Mode::from_raw_mode(0o600))?);
    let meta = file.metadata()?;
    if !meta.is_file()
        || meta.uid() != rustix::process::geteuid().as_raw()
        || meta.mode() & 0o022 != 0
        || meta.len() != 0
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!(
                "Expected an empty lock file owned and writable only by this user: {}",
                path.display()
            ),
        ));
    }
    file.lock()?;
    Ok(file)
}

fn write_rules(path: &Path, rules: &[RecordedRule]) -> Result<(), String> {
    ensure_parent(path)?;
    let payload = json!({"rules": rules.iter().map(|rule| {
        let mut entry = rule.scope.to_json();
        if rule.user_tagged {
            entry["userTagged"] = true.into();
        }
        entry
    }).collect::<Vec<_>>()});
    let bytes = serde_json::to_vec(&payload).map_err(|e| e.to_string())?;
    if bytes.len() as u64 > MAX_RECORD {
        return Err("Firewall rule record exceeds the size limit".into());
    }
    foamy_helper::fs::write_atomic(path, &bytes, 0o600).map_err(|error| error.to_string())
}

// ---- tools -----------------------------------------------------------------

fn run_local(runner: &mut dyn Runner, argv: &[&str]) -> Result<String, String> {
    let result = runner.run(argv)?;
    if result.code != 0 {
        let detail = py::strip(result.diagnostics());
        return Err(if detail.is_empty() {
            format!("{} failed", argv[0])
        } else {
            detail.to_string()
        });
    }
    Ok(result.stdout)
}

fn run_ufw(
    runner: &mut dyn UfwRunner,
    argv: &[&str],
    lock: Option<&File>,
) -> Result<String, String> {
    // Elevate only the system-owned UFW executable, never this helper.
    debug_assert!(argv[0] == PKEXEC && argv[1] == UFW);
    let result = runner.run_ufw(argv, lock)?;
    if result.code == 126 || result.code == 127 {
        return Err(CANCELLED.into());
    }
    if result.code != 0 {
        let detail = py::strip(result.diagnostics());
        return Err(if detail.is_empty() {
            "UFW failed.".into()
        } else {
            detail.to_string()
        });
    }
    Ok(result.stdout)
}

// UFW quotes comments and application names with single quotes. It rejects
// apostrophes in those values, so only an unquoted LF ends a configured rule.
fn configured_rules(listing: &str) -> Result<Vec<&str>, String> {
    const HEADER: &str = "Added user rules (see 'ufw status' for running firewall):";
    const ERROR: &str = "UFW returned an unrecognized rule listing.";
    let (header, body) = listing.split_once('\n').ok_or(ERROR)?;
    if header != HEADER {
        return Err(ERROR.into());
    }
    let body = body.trim_end_matches('\n');
    if body == "(None)" {
        return Ok(Vec::new());
    }
    let mut quoted = false;
    let mut rules = Vec::new();
    for rule in body.split(|c| {
        if c == '\'' {
            quoted = !quoted;
        }
        c == '\n' && !quoted
    }) {
        if !rule.starts_with("ufw ") {
            return Err(ERROR.into());
        }
        rules.push(rule);
    }
    if quoted {
        return Err(ERROR.into());
    }
    Ok(rules)
}

fn strings(argv: &[String]) -> Vec<&str> {
    argv.iter().map(String::as_str).collect()
}

fn parse_json(text: &str) -> Result<Value, String> {
    serde_json::from_str(text).map_err(|error| error.to_string())
}

/// The interface and network through which this computer reaches a speaker.
pub fn scope_for(peer: IpAddr, runner: &mut dyn Runner) -> Result<Scope, String> {
    let shown = peer.to_string();
    let routes = parse_json(&run_local(runner, &["ip", "-j", "route", "get", &shown])?)?;
    let empty = Map::new();
    let route = match &routes {
        routes if !py::truthy(routes) => &empty,
        Value::Array(routes) => routes[0]
            .as_object()
            .ok_or("ip returned an unexpected route")?,
        _ => return Err("ip returned an unexpected route".into()),
    };
    let dev = route.get("dev").and_then(Value::as_str).unwrap_or("");
    let interface = dev.split('@').next().unwrap_or("").to_string();
    if !valid_interface(&interface) {
        return Err(format!("No local interface reaches {shown}."));
    }
    // A routed speaker (not on the local subnet) gets a rule for its address only.
    let mut net = Net::host(peer);
    let on_link = match route.get("gateway") {
        None | Some(Value::Null) => true,
        Some(Value::String(gateway)) if gateway.is_empty() => true,
        Some(Value::String(gateway)) if address(gateway).is_some() => false,
        _ => return Err("ip returned an unexpected route".into()),
    };
    if on_link {
        let family = if peer.is_ipv6() { "-6" } else { "-4" };
        let links = parse_json(&run_local(
            runner,
            &["ip", "-j", family, "addr", "show", "dev", &interface],
        )?)?;
        let unexpected = || "ip returned an unexpected address list".to_string();
        for link in links.as_array().ok_or_else(unexpected)? {
            let link = link.as_object().ok_or_else(unexpected)?;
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
                let Some(local) = network(
                    &format!("{}/{}", py::str_of(local), py::str_of(prefix)),
                    false,
                ) else {
                    continue;
                };
                if local.contains(peer) {
                    net = local;
                }
            }
        }
    }
    Ok(Scope {
        interface,
        network: net.to_string(),
    })
}

// ---- status analysis -------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
struct Rule {
    action: String,
    ports: u8,
    interface: String,
    network: Option<Net>,
    v6: Option<bool>,
    plain_destination: bool,
    owned: bool,
    legacy: bool,
}

/// The ports of PORTS a rule destination covers, and its interface ("" = any).
fn covers_ports(destination: &str) -> (u8, String) {
    let (mut value, interface) = destination
        .split_once(" on ")
        .map_or((destination, String::new()), |(value, interface)| {
            (value, py::strip(interface).to_string())
        });
    // A destination address can precede the port; it still matters for denies.
    if let Some((_, last)) = value.rsplit_once(' ') {
        value = last;
    }
    if value.ends_with("/tcp") {
        return (0, interface);
    }
    let value = value.strip_suffix("/udp").unwrap_or(value);
    if value == "Anywhere" || network(value, false).is_some() {
        return (ALL_PORTS, interface);
    }
    let digits = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
    let number = |text: &str| text.parse::<u64>().unwrap_or(u64::MAX);
    let mut ports = 0;
    for part in value.split(',') {
        let (low, high) = match part.split_once(':') {
            Some((low, high)) if digits(low) && digits(high) => (number(low), number(high)),
            None if digits(part) => (number(part), number(part)),
            _ => continue,
        };
        for (bit, port) in PORTS.iter().enumerate() {
            if low <= u64::from(*port) && u64::from(*port) <= high {
                ports |= 1 << bit;
            }
        }
    }
    (ports, interface)
}

/// `(.+?)\s+(ALLOW|DENY|REJECT|LIMIT)\s+(IN|OUT|FWD)\s+(.+)`, the whole rule.
fn split_rule(rule: &str) -> Option<(&str, &str, &str, &str)> {
    fn spaces(text: &str) -> Option<&str> {
        let rest = text.trim_start_matches(py::is_space);
        (rest.len() < text.len()).then_some(rest)
    }
    fn word<'a>(text: &'a str, words: &[&'static str]) -> Option<(&'static str, &'a str)> {
        words
            .iter()
            .find(|word| text.starts_with(**word))
            .map(|word| (*word, &text[word.len()..]))
    }
    let tail = |rest: &str| -> Option<(&'static str, &'static str, usize)> {
        let rest = spaces(rest)?;
        let (action, rest) = word(rest, &["ALLOW", "DENY", "REJECT", "LIMIT"])?;
        let (direction, rest) = word(spaces(rest)?, &["IN", "OUT", "FWD"])?;
        let source = spaces(rest)?;
        (!source.is_empty()).then_some((action, direction, source.len()))
    };
    let mut previous_space = true;
    let mut parentheses = 0_usize;
    for (at, c) in rule.char_indices() {
        // Verbose status puts configurable application names in parentheses.
        match c {
            '(' => parentheses += 1,
            ')' => parentheses = parentheses.saturating_sub(1),
            _ => {}
        }
        let space = py::is_space(c);
        // The shortest destination ends where a whitespace run starts.
        if space
            && parentheses == 0
            && !previous_space
            && let Some((action, direction, source)) = tail(&rule[at..])
        {
            return Some((&rule[..at], action, direction, &rule[rule.len() - source..]));
        }
        previous_space = space;
    }
    None
}

/// `(?:Anywhere|[\d:,]+)(?:/udp)?(?: on \S+)?(?: \(v6\))?`, the whole text.
fn plain_destination(text: &str) -> bool {
    // An address-only destination covers both ports, but only on that address.
    let first = text.split_ascii_whitespace().next().unwrap_or("");
    if network(first.strip_suffix("/udp").unwrap_or(first), false).is_some() {
        return false;
    }
    let rest = if let Some(rest) = text.strip_prefix("Anywhere") {
        rest
    } else {
        let end = text
            .find(|c: char| !(c.is_ascii_digit() || c == ':' || c == ','))
            .unwrap_or(text.len());
        if end == 0 {
            return false;
        }
        &text[end..]
    };
    let rest = rest.strip_prefix("/udp").unwrap_or(rest);
    let rest = match rest.strip_prefix(" on ") {
        Some(name) => {
            let end = name.find(py::is_space).unwrap_or(name.len());
            if end == 0 {
                return false;
            }
            &name[end..]
        }
        None => rest,
    };
    let rest = rest.strip_prefix(" (v6)").unwrap_or(rest);
    rest.is_empty()
}

type StatusFields<'a> = (&'a str, &'a str, &'a str, &'a str);

fn legacy_shape((dest, action, direction, source): StatusFields<'_>) -> bool {
    action == "ALLOW"
        && direction == "IN"
        && match source {
            "Anywhere" => dest == LEGACY_PORTS,
            "Anywhere (v6)" => dest.strip_suffix(" (v6)") == Some(LEGACY_PORTS),
            _ => false,
        }
}

// UFW can print the same "(v6)" for a port's application name and its
// address family. An explicit address or an Anywhere endpoint settles it.
fn status_v6(destination: &str, source: &str) -> Option<bool> {
    for field in [source, destination] {
        let first = field.split_ascii_whitespace().next()?;
        let value = first.strip_suffix("/udp").unwrap_or(first);
        if let Some(net) = network(value, false) {
            return Some(net.addr.is_ipv6());
        }
        if value == "Anywhere" {
            return Some(field.contains(" (v6)"));
        }
    }
    if source.contains(" (v6))") || destination.contains(" (v6))") {
        return Some(true);
    }
    if source.contains(" (v6)") && destination.contains(" (v6)") {
        // When both endpoints use the same application profile, UFW pairs
        // each port with itself. Distinct ports can only be IPv6 markers.
        let source_port = source.split_ascii_whitespace().next()?;
        let destination_port = destination.split_ascii_whitespace().next()?;
        return (source_port != destination_port).then_some(true);
    }
    Some(false)
}

// A source port limits the traffic a rule can cover. For a deny this
// can block a speaker, but an allow cannot establish full reachability.
fn rule_source(source: &str, action: &str) -> Option<Option<Net>> {
    let endpoint = py::strip(source.split(" (").next()?);
    let endpoint = endpoint.strip_suffix("/udp").unwrap_or(endpoint);
    if endpoint == "Anywhere" {
        return Some(None);
    }
    if let Some(net) = network(endpoint, false) {
        return Some(Some(net));
    }
    let (address, ports) = endpoint.rsplit_once(' ').unwrap_or(("", endpoint));
    let valid_port = |value: &str| value.parse::<u16>().is_ok();
    if action == "ALLOW"
        || !ports.split(',').all(|part| match part.split_once(':') {
            Some((low, high)) => valid_port(low) && valid_port(high),
            None => valid_port(part),
        })
    {
        return None;
    }
    if address.is_empty() {
        Some(None)
    } else {
        network(address, false).map(Some)
    }
}

fn parse_rule(fields: StatusFields<'_>, comment: &str, tag: &str) -> Option<Rule> {
    let (destination, action, direction, source) = fields;
    if direction != "IN" {
        return None;
    }
    let v6 = status_v6(destination, source);
    let mut destination = destination.replace(" (v6)", "");
    // In verbose status UFW prints the numeric ports before the application
    // profile in parentheses, followed by the optional interface.
    if let Some(start) = destination.find(" (") {
        let end = start + destination[start..].find(')')?;
        destination.replace_range(start..=end, "");
    }
    let (ports, interface) = covers_ports(&destination);
    if ports == 0 {
        return None;
    }
    let network = rule_source(source, action)?;
    Some(Rule {
        action: action.into(),
        ports,
        interface,
        network,
        v6,
        // A destination address limits which local address is reachable.
        plain_destination: plain_destination(py::strip(&destination)),
        owned: comment == COMMENT || comment == tag,
        // Only the original unrestricted rule matches the legacy delete command.
        legacy: comment == COMMENT && legacy_shape(fields),
    })
}

// UFW app names can also be single-quoted. Only the final quoted argument
// preceded by the comment keyword carries a rule comment. Neither value can
// contain an apostrophe in UFW 0.36.2.
fn configured_comment(rule: &str) -> Option<(&str, &str)> {
    let (before, comment) = rule.strip_suffix('\'')?.rsplit_once('\'')?;
    Some((before.strip_suffix(" comment ")?, comment))
}

const DISAGREE: &str = "UFW status and configured rules do not agree. Run Verify again.";
const AMBIGUOUS: &str = "Cannot determine UFW rule boundaries from the configured comments.";

// Within each direction, UFW prints rules in the same order in both reports.
// "show added" folds identical commands across IP families and app ports.
// Group by fields both serializers expose, including the first comment line.
#[derive(PartialEq, Eq, Hash)]
struct RowKey<'a> {
    action: &'a str,
    direction: &'a str,
    source: Option<Net>,
    destination: Option<Net>,
    legacy: bool,
    first_line: Option<&'a str>,
}

fn configured_key<'a>(spec: &'a str, comment: Option<&'a str>) -> Result<RowKey<'a>, String> {
    let command = spec.strip_prefix("ufw ").ok_or(DISAGREE)?;
    let route = command.strip_prefix("route ");
    let (action, args) = route.unwrap_or(command).split_once(' ').ok_or(DISAGREE)?;
    let action = match action {
        "allow" => "ALLOW",
        "deny" => "DENY",
        "reject" => "REJECT",
        "limit" => "LIMIT",
        _ => return Err(DISAGREE.into()),
    };
    let direction = if route.is_some() {
        "FWD"
    } else if args.starts_with("out ") {
        "OUT"
    } else {
        "IN"
    };
    // Expansion changes the displayed ports, but cannot change either
    // network. A quoted application name may itself contain "from" or "to".
    let mut source = None;
    let mut destination = None;
    for unquoted in args.split('\'').step_by(2) {
        let mut words = unquoted.split_ascii_whitespace().peekable();
        while let Some(word) = words.next() {
            let endpoint = match word {
                "from" => &mut source,
                "to" => &mut destination,
                _ => continue,
            };
            if let Some(net) = words.peek().and_then(|value| network(value, false)) {
                *endpoint = Some(net);
            }
        }
    }
    Ok(RowKey {
        action,
        direction,
        source,
        destination,
        legacy: spec == "ufw allow 6001:6002/udp",
        first_line: comment.and_then(|s| s.split('\n').next()),
    })
}

fn status_row(line: &str) -> Option<(StatusFields<'_>, RowKey<'_>)> {
    let (row, first) = line
        .split_once(" # ")
        .map_or((line, None), |(r, c)| (r, Some(c)));
    let fields = split_rule(py::strip(row))?;
    let row_network = |field: &str| {
        let first = field.split_ascii_whitespace().next()?;
        // A portless address may include both a prefix and a protocol suffix.
        let address = first
            .rsplit_once('/')
            .filter(|(_, suffix)| suffix.starts_with(char::is_alphabetic))
            .map_or(first, |(address, _)| address);
        network(address, false)
    };
    Some((
        fields,
        RowKey {
            action: fields.1,
            direction: fields.2,
            source: row_network(fields.3),
            destination: row_network(fields.0),
            legacy: legacy_shape(fields),
            first_line: first,
        },
    ))
}

#[derive(Default)]
struct CommentGroup<'a> {
    ordered: Vec<&'a str>,
    seen: HashMap<&'a str, bool>,
    lengths: BTreeSet<usize>,
    possible: usize,
    consumed: usize,
    plain_rows: HashSet<(String, String, &'a str)>,
}

impl<'a> CommentGroup<'a> {
    fn add(&mut self, comment: &'a str) {
        self.ordered.push(comment);
        self.seen.insert(comment, false);
        self.lengths.insert(comment.len());
    }

    fn consume<'s>(
        &mut self,
        text: &'s str,
        budget: &mut usize,
    ) -> Result<(&'s str, &'s str), String> {
        // Every configured command has at least one real status row. If the
        // upper bound equals that count, each apparent start in this group is
        // real and the original configured order gives its complete comment.
        let length = if self.seen.len() == 1 {
            self.ordered[0].len()
        } else if self.possible == self.ordered.len() {
            let expected = self.ordered.get(self.consumed).ok_or(DISAGREE)?;
            if !text.starts_with(expected) {
                return Err(DISAGREE.into());
            }
            expected.len()
        } else {
            let mut matched = None;
            // Index distinct byte lengths for this first line, then look up the
            // complete value. Bound total comparison work across all lookups.
            for &len in self.lengths.range(..=text.len()) {
                *budget = budget.checked_sub(1).ok_or(AMBIGUOUS)?;
                let Some((value, rest)) = text.split_at_checked(len) else {
                    continue;
                };
                if !rest.is_empty() && !rest.starts_with('\n') {
                    continue;
                }
                *budget = budget.checked_sub(len + 1).ok_or(AMBIGUOUS)?;
                if !self.seen.contains_key(value) {
                    continue;
                }
                let next = rest
                    .strip_prefix('\n')
                    .unwrap_or(rest)
                    .split('\n')
                    .next()
                    .unwrap_or("");
                *budget = budget.checked_sub(next.len()).ok_or(AMBIGUOUS)?;
                if (next.is_empty() || status_row(next).is_some()) && matched.replace(len).is_some()
                {
                    return Err(AMBIGUOUS.into());
                }
            }
            matched.ok_or(DISAGREE)?
        };
        let (comment, rest) = text.split_at_checked(length).ok_or(DISAGREE)?;
        let next = if rest.is_empty() {
            rest
        } else {
            rest.strip_prefix('\n').ok_or(DISAGREE)?
        };
        *self.seen.get_mut(comment).ok_or(DISAGREE)? = true;
        self.consumed += 1;
        Ok((comment, next))
    }
}

fn status_rules(output: &str, configured: &[&str]) -> Result<Vec<Rule>, String> {
    let mut groups = HashMap::<_, CommentGroup>::new();
    for &rule in configured {
        let (spec, comment) = configured_comment(rule).map_or((rule, None), |(s, c)| (s, Some(c)));
        groups
            .entry(configured_key(spec, comment)?)
            .or_default()
            .add(comment.unwrap_or(""));
    }
    let confirm = output.contains(" # ");
    if confirm {
        // A physical line inside a comment can only increase this upper bound.
        for line in output.split('\n') {
            if let Some((_, key)) = status_row(line)
                && let Some(group) = groups.get_mut(&key)
            {
                group.possible += 1;
            }
        }
    }
    let tag = user_comment();
    let mut rules = Vec::new();
    let mut budget = 8 * (output.len() + 1);
    let mut rest = output;
    let mut in_table = false;
    while !rest.is_empty() {
        let (line, next) = rest.split_once('\n').unwrap_or((rest, ""));
        let Some((fields, key)) = status_row(line) else {
            if (in_table && !line.is_empty()) || line.contains(" # ") {
                return Err(DISAGREE.into());
            }
            rest = next;
            continue;
        };
        in_table = true;
        let mut comment = "";
        let current = rest;
        rest = next;
        if confirm {
            let group = groups.get_mut(&key).ok_or(DISAGREE)?;
            if let Some(first) = key.first_line {
                (comment, rest) =
                    group.consume(&current[line.len() - first.len()..], &mut budget)?;
            } else {
                group.consume("", &mut budget)?;
            }
            if group.possible > group.ordered.len() {
                // Families share one configured command. An app can expand to
                // several ports bearing its name in parentheses in verbose status.
                let v6 = status_v6(fields.0, fields.3);
                let normalize = |field: &str| {
                    // An explicit address already identifies the family.
                    // Any "(v6)" after its port is the application name.
                    let first = field.split_ascii_whitespace().next().unwrap_or("");
                    if v6 == Some(true) && network(first, false).is_none() {
                        field.replace(" (v6)", "")
                    } else {
                        field.to_owned()
                    }
                };
                let dest = normalize(fields.0);
                let source = normalize(fields.3);
                if !dest.contains('(') && !source.contains('(') {
                    group.plain_rows.insert((dest, source, comment));
                    if group.plain_rows.len() > group.ordered.len() {
                        return Err(DISAGREE.into());
                    }
                }
            }
        }
        if let Some(rule) = parse_rule(fields, comment, &tag) {
            rules.push(rule);
        }
    }
    if groups
        .values()
        .any(|g| g.consumed < g.ordered.len() || g.seen.values().any(|v| !v))
    {
        return Err(DISAGREE.into());
    }
    Ok(rules)
}

/// A speaker to check: its address and the interface that reaches it.
pub struct Peer {
    pub address: IpAddr,
    pub interface: String,
}

fn rule_applies(rule: &Rule, peer: &Peer) -> bool {
    if !rule.interface.is_empty() && rule.interface != peer.interface {
        return false;
    }
    match rule.network {
        None => rule.v6.is_none_or(|v6| v6 == peer.address.is_ipv6()),
        Some(net) => net.contains(peer.address),
    }
}

fn inspect_status(output: &str, peers: &[Peer], configured: &[&str]) -> Result<Value, String> {
    let details = py::strip(output);
    let header = output.lines().next();
    if header == Some("Status: inactive") {
        return Ok(
            json!({"state": "inactive", "message": "UFW is inactive.", "details": details, "legacy": false}),
        );
    }
    if header != Some("Status: active") {
        return Err("UFW returned an unrecognized status.".into());
    }
    let rules = status_rules(output, configured)?;
    let legacy = rules.iter().any(|rule| rule.legacy);
    let owned = rules
        .iter()
        .any(|rule| rule.owned && rule.network.is_some());
    let (mut state, mut message) = ("missing", "No rule lets the speakers reach UDP 6001–6002.");
    // An ALLOW from anywhere exposes the ports on every network the computer
    // joins, whatever scoped rules sit next to it, so it is always reported.
    let wide_exposure = rules
        .iter()
        .any(|rule| rule.action == "ALLOW" && rule.network.is_none() && rule.plain_destination);
    if peers.is_empty() {
        if rules.iter().any(|rule| rule.action != "ALLOW") {
            (state, message) = ("conflict", "A blocking UFW rule may affect AirPlay.");
        } else if wide_exposure {
            (state, message) = ("wide", "UDP 6001–6002 is open to every network.");
        } else if owned {
            (state, message) = (
                "present",
                "A Foamy Audio rule exists. Find speakers to check it.",
            );
        }
    } else {
        let (mut scoped_ok, mut wide_ok, mut blocked) = (true, true, false);
        for peer in peers {
            let (mut scoped, mut wide) = (0u8, 0u8);
            for rule in rules.iter().filter(|rule| rule_applies(rule, peer)) {
                if rule.action != "ALLOW" {
                    // Do not promise access when a deny/limit may precede an allow.
                    blocked = true;
                } else if rule.plain_destination {
                    if rule.network.is_none() {
                        wide |= rule.ports;
                    } else {
                        scoped |= rule.ports;
                    }
                }
            }
            scoped_ok = scoped_ok && scoped == ALL_PORTS;
            wide_ok = wide_ok && (scoped | wide) == ALL_PORTS;
        }
        if blocked {
            (state, message) = ("conflict", "A blocking UFW rule may affect AirPlay.");
        } else if wide_ok && wide_exposure {
            (state, message) = ("wide", "UDP 6001–6002 is open to every network.");
        } else if scoped_ok {
            (state, message) = ("open", "The speakers can reach UDP 6001–6002.");
        }
    }
    Ok(json!({"state": state, "message": message, "details": details, "legacy": legacy}))
}

// ---- actions ---------------------------------------------------------------

pub fn verify(
    peers: &[IpAddr],
    local: &mut dyn Runner,
    ufw: &mut dyn UfwRunner,
) -> Result<Value, String> {
    let mut checked = Vec::with_capacity(peers.len());
    for &address in peers {
        checked.push(Peer {
            address,
            interface: scope_for(address, local)?.interface,
        });
    }
    let output = run_ufw(ufw, &STATUS_COMMAND, None)?;
    let listing;
    let configured = if output.starts_with("Status: active\n") && output.contains(" # ") {
        listing = run_ufw(ufw, &ADDED_COMMAND, None)?;
        configured_rules(&listing)?
    } else {
        Vec::new()
    };
    inspect_status(&output, &checked, &configured)
}

pub fn apply(
    peers: &[IpAddr],
    local: &mut dyn Runner,
    ufw: &mut dyn UfwRunner,
    path: &Path,
) -> Result<Value, String> {
    if peers.is_empty() {
        return Ok(
            json!({"state": "nopeers", "message": "No AirPlay speakers found.", "details": ""}),
        );
    }
    let mut scopes: Vec<Scope> = Vec::new();
    for &address in peers {
        let scope = scope_for(address, local)?;
        if !scopes.contains(&scope) {
            scopes.push(scope);
        }
    }
    let lock = lock_record(path)?;
    let mut recorded = read_rules(path)?;
    let mut details = Vec::new();
    for scope in &scopes {
        let listing = run_ufw(ufw, &ADDED_COMMAND, None)?;
        let rules = configured_rules(&listing)?;
        let previous = recorded.iter_mut().find(|r| r.scope == *scope);
        if let Some(rule) = scope.configured_rule(&rules) {
            if let Some(known) = previous
                && rule.starts_with("ufw allow ")
                && rule.ends_with(&format!(" comment '{}'", known.comment()))
            {
                details.push("Skipping adding existing rule".into());
                continue;
            }
            return Err(format!(
                "An existing UFW rule on {} for {} must be reviewed before applying.",
                scope.interface, scope.network
            ));
        }
        // A timeout or process exit can lose an allow reply after UFW changed
        // the firewall. Remove can retry the exact tagged delete either way.
        // Only an existing legacy rule keeps the shared comment. Every new
        // allow uses this user's tag, including a recreated legacy scope.
        match previous {
            Some(known) if known.user_tagged => {}
            Some(known) => {
                known.user_tagged = true;
                write_rules(path, &recorded)?;
            }
            None => {
                recorded.push(RecordedRule {
                    scope: scope.clone(),
                    user_tagged: true,
                });
                write_rules(path, &recorded)?;
            }
        }
        details.push(
            py::strip(&run_ufw(
                ufw,
                &strings(&scope.allow_command(&user_comment())),
                Some(&lock),
            )?)
            .to_string(),
        );
    }
    Ok(
        json!({"state": "applied", "message": "Rules applied. Verify to check.", "details": details.join("\n"),
              "rules": scopes.iter().map(Scope::to_json).collect::<Vec<_>>()}),
    )
}

pub fn remove(legacy: bool, ufw: &mut dyn UfwRunner, path: &Path) -> Result<Value, String> {
    let lock = lock_record(path)?;
    let mut recorded = read_rules(path)?;
    if recorded.is_empty() && !legacy {
        return Ok(
            json!({"state": "none", "message": "No Foamy Audio rules to remove.", "details": ""}),
        );
    }
    let mut details = Vec::new();
    while let Some(rule) = recorded.first() {
        // With a comment UFW matches the owner too. An absent or relabeled
        // rule is already gone; never retry its delete without the comment.
        details.push(
            py::strip(&run_ufw(
                ufw,
                &strings(&rule.scope.delete_command(&rule.comment())),
                Some(&lock),
            )?)
            .to_string(),
        );
        recorded.remove(0);
        write_rules(path, &recorded)?;
    }
    if legacy {
        details.push(py::strip(&run_ufw(ufw, &LEGACY_DELETE_COMMAND, Some(&lock))?).to_string());
    }
    Ok(json!({"state": "removed", "message": "Rules removed.", "details": details.join("\n")}))
}

// ---- entry -----------------------------------------------------------------

fn error_message(action: &str) -> &'static str {
    match action {
        "open" => "Could not apply UFW rules.",
        "remove" => "Could not remove UFW rules.",
        _ => "Could not complete the UFW check.",
    }
}

pub fn main(args: Vec<OsString>) -> ExitCode {
    let action = args
        .iter()
        .find_map(|arg| {
            arg.to_str()
                .filter(|arg| ["verify", "open", "remove"].contains(arg))
        })
        .unwrap_or("")
        .to_string();
    let message = error_message(&action);
    // `-h`/`--help` counts only where an option can stand, never as the
    // value of `--peer` or after `--`.
    let parsed = py::parse(args, &["--peer"], &["--legacy"]);
    if parsed.as_ref().is_ok_and(|args| args.help) {
        println!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    json::run(
        move || match dispatch(parsed) {
            (reply, 0) => Ok(reply),
            (reply, code) => Err(Failure::coded(REPLY, reply.to_string()).with_exit_code(code)),
        },
        move |failure: &Failure| {
            if failure.code == REPLY
                && let Ok(reply) = serde_json::from_str(&failure.message)
            {
                return reply;
            }
            json!({"state": "error", "message": message, "details": failure.message})
        },
    )
}

fn dispatch(parsed: Result<py::Args, py::Usage>) -> (Value, u8) {
    let args = match parsed {
        Ok(args) => args,
        Err(py::Usage(detail)) => return usage(&detail),
    };
    let action = match args.positional.as_slice() {
        [action] if ["verify", "open", "remove"].contains(&action.as_str()) => action.as_str(),
        [] => return usage("the following arguments are required: action"),
        [action] => {
            return usage(&format!(
                "argument action: invalid choice: {}",
                repr(action)
            ));
        }
        [_, extra @ ..] => return usage(&format!("unrecognized arguments: {}", extra.join(" "))),
    };
    let fail = |detail: String| {
        (
            json!({"state": "error", "message": error_message(action), "details": detail}),
            1,
        )
    };
    let mut raw: Vec<String> = Vec::new();
    for peer in args.values("--peer") {
        if !raw.contains(&peer) {
            raw.push(peer);
        }
    }
    let mut peers = Vec::with_capacity(raw.len());
    for peer in &raw {
        match address(peer) {
            Some(addr) => peers.push(addr),
            None => {
                return fail(format!(
                    "{} does not appear to be an IPv4 or IPv6 address",
                    repr(peer)
                ));
            }
        }
    }
    let mut local = System {
        timeout: Duration::from_secs(10),
        c_locale: true,
    };
    let mut ufw = System {
        timeout: Duration::from_secs(120),
        c_locale: true,
    };
    let outcome = match action {
        "open" => apply(&peers, &mut local, &mut ufw, &record_path()),
        "remove" => remove(args.flag("--legacy"), &mut ufw, &record_path()),
        _ => verify(&peers, &mut local, &mut ufw),
    };
    match outcome {
        Ok(reply) => (reply, 0),
        Err(detail) => fail(detail),
    }
}

fn usage(detail: &str) -> (Value, u8) {
    (
        json!({"state": "error", "message": "Could not complete the UFW check.", "details": format!("{USAGE}: {detail}")}),
        2,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::run::tests::Script;

    fn ip(text: &str) -> IpAddr {
        text.parse().unwrap()
    }

    fn status(rules: &[&str]) -> String {
        format!(
            "Status: active\nTo                         Action      From\n--                         ------      ----\n{}",
            rules.join("\n")
        )
    }

    fn speaker() -> Peer {
        Peer {
            address: ip("192.0.2.39"),
            interface: "wlan0".into(),
        }
    }

    const SCOPED_RULE: &str = "ufw allow in on wlan0 from 192.0.2.0/24 to any port 6001:6002 proto udp comment 'Foamy Audio AirPlay'";
    const LEGACY_RULE: &str = "ufw allow 6001:6002/udp comment 'Foamy Audio AirPlay'";

    fn state(rules: &[&str], peers: &[Peer]) -> String {
        inspect_status(&status(rules), peers, &[]).unwrap()["state"]
            .as_str()
            .unwrap()
            .to_string()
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

    #[test]
    fn interface_names_that_could_add_ufw_arguments_are_refused() {
        assert!(
            valid_interface("wlan0")
                && valid_interface("br-1.2_x")
                && !valid_interface("wlan0 from any")
        );
        assert!(!valid_interface("") && !valid_interface("abcdefghijklmnop"));
    }

    #[test]
    fn allow_and_delete_commands_elevate_only_ufw_with_a_scoped_rule() {
        let lan = Scope {
            interface: "wlan0".into(),
            network: "192.0.2.0/24".into(),
        };
        let rule = [
            "in",
            "on",
            "wlan0",
            "proto",
            "udp",
            "from",
            "192.0.2.0/24",
            "to",
            "any",
            "port",
            "6001:6002",
        ];
        let mut allow = vec!["/usr/bin/pkexec", "/usr/bin/ufw", "allow"];
        allow.extend(rule);
        allow.extend(["comment", "Foamy Audio AirPlay"]);
        assert_eq!(lan.allow_command(COMMENT), allow);
        let mut delete = vec!["/usr/bin/pkexec", "/usr/bin/ufw", "delete", "allow"];
        delete.extend(rule);
        delete.extend(["comment", COMMENT]);
        assert_eq!(lan.delete_command(COMMENT), delete);
    }

    #[test]
    fn rules_split_like_the_regex() {
        assert_eq!(
            split_rule("6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24"),
            Some(("6001:6002/udp on wlan0", "ALLOW", "IN", "192.0.2.0/24"))
        );
        assert_eq!(
            split_rule("Anywhere (v6) DENY OUT Anywhere (v6)"),
            Some(("Anywhere (v6)", "DENY", "OUT", "Anywhere (v6)"))
        );
        assert_eq!(split_rule("a ALLOWIN b"), None);
        assert_eq!(split_rule("a ALLOW IN"), None);
        assert_eq!(split_rule("ALLOW IN b"), None);
        assert_eq!(
            split_rule("x ALLOW IN y LIMIT OUT z"),
            Some(("x", "ALLOW", "IN", "y LIMIT OUT z"))
        );
        let long = format!("a{}b", " ".repeat(1 << 20));
        assert_eq!(split_rule(&long), None);
    }

    #[test]
    fn destinations() {
        assert_eq!(
            covers_ports("6001:6002/udp on wlan0"),
            (ALL_PORTS, "wlan0".into())
        );
        assert_eq!(covers_ports("6002/udp"), (0b10, "".into()));
        assert_eq!(covers_ports("192.0.2.10 6001/udp"), (0b01, "".into()));
        assert_eq!(covers_ports("6001:6002/tcp"), (0, "".into()));
        assert_eq!(covers_ports("Anywhere"), (ALL_PORTS, "".into()));
        assert_eq!(
            covers_ports("1:99999999999999999999999"),
            (ALL_PORTS, "".into())
        );
        assert_eq!(covers_ports("6002:6001,x,6001:"), (0, "".into()));
        assert!(plain_destination("6001:6002/udp on wlan0 (v6)"));
        assert!(plain_destination("Anywhere"));
        assert!(!plain_destination("192.0.2.10 6001:6002/udp"));
        assert!(!plain_destination("6001/tcp"));
    }

    #[test]
    fn inspect_cases() {
        let one = || [speaker()];
        assert_eq!(
            inspect_status(&status(&[
                    "6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24               # Foamy Audio AirPlay"
                ]), &one(), &[SCOPED_RULE]).unwrap()["state"],
            "open"
        );
        assert_eq!(
            state(
                &[
                    "6001/udp                   ALLOW IN    192.0.2.39",
                    "6002/udp on wlan0          ALLOW IN    192.0.2.0/25"
                ],
                &one()
            ),
            "open"
        );
        let legacy = [
            "6001:6002/udp              ALLOW IN    Anywhere                   # Foamy Audio AirPlay",
            "6001:6002/udp (v6)         ALLOW IN    Anywhere (v6)              # Foamy Audio AirPlay",
        ];
        let result = inspect_status(&status(&legacy), &one(), &[LEGACY_RULE]).unwrap();
        assert_eq!(
            (result["state"].as_str(), result["legacy"].as_bool()),
            (Some("wide"), Some(true))
        );
        assert_eq!(
            inspect_status(&status(&legacy), &[], &[LEGACY_RULE]).unwrap()["state"],
            "wide"
        );
        for rule in [
            "6001:6002/udp on eth0       ALLOW IN    192.0.2.0/24",
            "6001:6002/udp              ALLOW IN    198.51.100.0/24",
            "6001:6002/udp (v6)         ALLOW IN    Anywhere (v6)",
            "192.0.2.10 6001:6002/udp   ALLOW IN    192.0.2.0/24",
        ] {
            assert_eq!(state(&[rule], &one()), "missing", "{rule}");
        }
        let other = Peer {
            address: ip("192.0.2.40"),
            interface: "wlan0".into(),
        };
        assert_eq!(
            state(
                &["6001:6002/udp on wlan0      ALLOW IN    192.0.2.39"],
                &[speaker(), other]
            ),
            "missing"
        );
        assert_eq!(
            state(
                &[
                    "6002/udp                   DENY IN     192.0.2.0/24",
                    "6001:6002/udp on wlan0     ALLOW IN    192.0.2.0/24"
                ],
                &one()
            ),
            "conflict"
        );
        assert_eq!(
            state(
                &[
                    "6002/udp                   DENY IN     198.51.100.0/24",
                    "6001:6002/udp on wlan0     ALLOW IN    192.0.2.0/24"
                ],
                &one()
            ),
            "open"
        );
        assert_eq!(
            state(
                &[
                    "6001:6002/tcp              ALLOW IN    192.0.2.0/24",
                    "6001:6002/udp              ALLOW OUT   192.0.2.0/24"
                ],
                &one()
            ),
            "missing"
        );
        assert_eq!(
            inspect_status(&status(&[
                    "6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24               # Foamy Audio AirPlay"
                ]), &[], &[SCOPED_RULE]).unwrap()["state"],
            "present"
        );
        assert_eq!(state(&[], &[]), "missing");
        assert_eq!(
            inspect_status("Status: inactive", &[], &[]).unwrap()["state"],
            "inactive"
        );
        assert_eq!(
            inspect_status("permission denied", &[], &[]).unwrap_err(),
            "UFW returned an unrecognized status."
        );
    }

    /// After Apply on an upgraded install the old rule from Anywhere stayed,
    /// and Verify said "open" because the scoped rule covered the speaker
    /// (fixed in a43a8c9).
    #[test]
    fn a_rule_from_anywhere_is_wide_even_next_to_a_scoped_rule() {
        let rules = [
            "6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24               # Foamy Audio AirPlay",
            "6001:6002/udp              ALLOW IN    Anywhere                   # Foamy Audio AirPlay",
            "6001:6002/udp (v6)         ALLOW IN    Anywhere (v6)              # Foamy Audio AirPlay",
        ];
        let result =
            inspect_status(&status(&rules), &[speaker()], &[SCOPED_RULE, LEGACY_RULE]).unwrap();
        assert_eq!(
            (result["state"].as_str(), result["legacy"].as_bool()),
            (Some("wide"), Some(true))
        );
        assert_eq!(
            inspect_status(&status(&rules), &[], &[SCOPED_RULE, LEGACY_RULE]).unwrap()["state"],
            "wide"
        );
        // Another program's rule from anywhere, on an interface the speaker
        // is not on, still exposes the ports there.
        let rules = [
            "6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24",
            "6001:6002/udp on eth0       ALLOW IN    Anywhere",
        ];
        let result = inspect_status(&status(&rules), &[speaker()], &[]).unwrap();
        assert_eq!(
            (result["state"].as_str(), result["legacy"].as_bool()),
            (Some("wide"), Some(false))
        );
    }

    #[test]
    fn scopes() {
        let mut run = Script::new()
            .ok(r#"[{"dst":"192.0.2.39","dev":"wlan0","prefsrc":"192.0.2.10"}]"#)
            .ok(r#"[{"ifname":"wlan0","addr_info":[{"family":"inet","local":"192.0.2.10","prefixlen":24}]}]"#);
        let scope = scope_for(ip("192.0.2.39"), &mut run).unwrap();
        assert_eq!(
            (scope.interface.as_str(), scope.network.as_str()),
            ("wlan0", "192.0.2.0/24")
        );
        assert_eq!(
            run.calls[1],
            ["ip", "-j", "-4", "addr", "show", "dev", "wlan0"]
        );
        let mut run =
            Script::new().ok(r#"[{"dst":"198.51.100.7","gateway":"192.0.2.1","dev":"wlan0"}]"#);
        assert_eq!(
            scope_for(ip("198.51.100.7"), &mut run).unwrap().network,
            "198.51.100.7/32"
        );
        let mut run = Script::new().ok(r#"[{"dst":"192.0.2.39","dev":"wlan0 from any"}]"#);
        assert_eq!(
            scope_for(ip("192.0.2.39"), &mut run).unwrap_err(),
            "No local interface reaches 192.0.2.39."
        );
        let mut run = Script::new().ok("[]");
        assert_eq!(
            scope_for(ip("192.0.2.39"), &mut run).unwrap_err(),
            "No local interface reaches 192.0.2.39."
        );
        let mut run = Script::new().fail(2, "RTNETLINK answers: Network is unreachable\n");
        assert_eq!(
            scope_for(ip("192.0.2.39"), &mut run).unwrap_err(),
            "RTNETLINK answers: Network is unreachable"
        );
    }

    #[test]
    fn ufw_failures() {
        for code in [126, 127] {
            let mut ufw = Script::new().fail(code, "");
            // AudioService.qml shows "Authorization cancelled or denied." only for this exact text.
            assert_eq!(
                run_ufw(&mut ufw, &STATUS_COMMAND, None).unwrap_err(),
                "Administrator authorization was cancelled or denied."
            );
        }
        let mut ufw = Script::new().fail(1, "");
        assert_eq!(
            run_ufw(&mut ufw, &STATUS_COMMAND, None).unwrap_err(),
            "UFW failed."
        );
        let mut ufw = Script::new().error("Command '[...]' timed out after 120 seconds");
        assert!(
            run_ufw(&mut ufw, &STATUS_COMMAND, None)
                .unwrap_err()
                .contains("timed out")
        );
        let mut nothing = Script::new();
        assert_eq!(
            apply(
                &[],
                &mut Script::new(),
                &mut nothing,
                Path::new("/nonexistent")
            )
            .unwrap()["state"],
            "nopeers"
        );
        assert!(nothing.calls.is_empty());
    }

    #[test]
    fn record_lock_refuses_symlinks_and_timeouts() {
        use std::os::unix::fs::symlink;
        let dir = crate::tests::Dir::new();
        let record = dir.0.join("foamy-audio/firewall.json");
        ensure_parent(&record).unwrap();
        let target = dir.0.join("target");
        std::fs::write(&target, b"").unwrap();
        let lock = lock_path(&record);
        symlink(&target, &lock).unwrap();
        let mut local =
            Script::new().ok(r#"[{"dst":"198.51.100.7","gateway":"192.0.2.1","dev":"wlan0"}]"#);
        let mut ufw = Script::new();
        assert!(apply(&[ip("198.51.100.7")], &mut local, &mut ufw, &record).is_err());
        assert!(remove(true, &mut ufw, &record).is_err());
        assert!(ufw.calls.is_empty() && !record.exists());
        std::fs::remove_file(&lock).unwrap();
        let held = foamy_helper::lock::FileLock::exclusive(&lock).unwrap();
        let err = lock_record_within(&record, Duration::from_millis(40)).unwrap_err();
        assert!(err.contains("did not finish"), "{err}");
        drop(held);
        let _ = lock_record_within(&record, Duration::from_secs(1)).unwrap();
    }
}
