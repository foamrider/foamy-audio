//! `airplay`: lifecycle-safe PipeWire AirPlay (RAOP) discovery and routing
//! (was `airplay_bridge.py`; the contract is in `main.rs`).

use std::collections::BTreeMap;
use std::ffi::OsString;
use std::io::{ErrorKind, Read};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::mpsc;
use std::thread;
use std::time::Duration;

use foamy_helper::lock::FileLock;
use foamy_helper::{Failure, json};
use serde_json::{Map, Value, json};

use crate::py;
use crate::run::{Runner, System, last_line};

const PULSE_MODULE: &str = "module-raop-discover";
const PIPEWIRE_MODULE: &str = "libpipewire-module-raop-discover";
const MODULE_PATH: &str = "/usr/lib/pipewire-0.3/libpipewire-module-raop-discover.so";
const TIMEOUT: Duration = Duration::from_secs(12);
/// How long a command waits for the one before it. A scan holds the lock
/// through avahi-browse (12 s at most); a command that takes longer than
/// this is hung, and the panel must not stay busy behind it.
const LOCK_WAIT: Duration = Duration::from_secs(30);
/// Reject oversized sessions before parsing or replacing the last usable record.
const MAX_STATE: u64 = 1 << 20;
const MAX_RECEIVERS: usize = 256;
const GROUP_PREFIX: &str = "foamy_airplay_group_";

type State = Map<String, Value>;
/// A reply and its exit code.
type Outcome = (Value, u8);

const USAGE: &str = "usage: foamy-audio-helper airplay {start,stop,status,select} …";
/// Marks a failure whose message is a whole reply (see `render`).
const REPLY: &str = "REPLY";

pub fn main(args: Vec<OsString>) -> ExitCode {
    // End owned children before the panel's 125 s wrapper expires.
    foamy_helper::process::set_run_budget(Duration::from_secs(120));
    let request = parse(args);
    if request.as_ref().is_ok_and(|(_, args)| args.help) {
        println!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    json::run(
        move || match request
            .map_or_else(|usage| usage, |(command, args)| dispatch(&command, &args))
        {
            (reply, 0) => Ok(reply),
            (reply, code) => Err(Failure::coded(REPLY, reply.to_string()).with_exit_code(code)),
        },
        render,
    )
}

/// The JSON for a failure: a whole reply carried through `Failure`, or an
/// unexpected one (a panic).
fn render(failure: &Failure) -> Value {
    if failure.code == REPLY
        && let Ok(reply) = serde_json::from_str(&failure.message)
    {
        return reply;
    }
    failed(&failure.message)
}

fn failed(detail: &str) -> Value {
    json!({"ok": false, "error": format!("AirPlay helper failed: {detail}")})
}

/// The command and its arguments, or the usage error reply. `-h`/`--help`
/// counts only where an option or the command can stand, never as the value
/// of an option or after `--`.
fn parse(args: Vec<OsString>) -> Result<(String, py::Args), Outcome> {
    let mut args = args.into_iter();
    let command = args
        .next()
        .and_then(|arg| arg.into_string().ok())
        .unwrap_or_default();
    let rest: Vec<OsString> = args.collect();
    let parsed = match command.as_str() {
        "-h" | "--help" => {
            let mut help = py::Args::default();
            help.help = true;
            Ok(help)
        }
        "start" => py::parse(rest, &["--restore-id", "--restore-name"], &[]),
        "stop" => py::parse(
            rest,
            &["--restore-id", "--restore-name"],
            &["--skip-restore", "--follow-default"],
        )
        .and_then(|args| {
            if args.flag("--follow-default")
                && (args.flag("--skip-restore")
                    || args.value("--restore-name").is_some()
                    || args.value("--restore-id").is_some())
            {
                Err(py::Usage(
                    "--follow-default takes no restore options".into(),
                ))
            } else {
                Ok(args)
            }
        }),
        "status" => py::parse(rest, &[], &[]),
        "select" => py::parse(rest, &["--local-name"], &["--follow-default"]),
        _ => Err(py::Usage("argument command: invalid choice".into())),
    };
    match parsed {
        Ok(args) if !args.help && command != "select" && !args.positional.is_empty() => Err(usage(
            &format!("unrecognized arguments: {}", args.positional.join(" ")),
        )),
        Ok(args)
            if args.flag("--follow-default")
                && (args.value("--local-name").is_some() || !args.positional.is_empty()) =>
        {
            Err(usage("--follow-default takes no output names"))
        }
        Ok(args) => Ok((command, args)),
        Err(py::Usage(message)) => Err(usage(&message)),
    }
}

fn dispatch(command: &str, args: &py::Args) -> Outcome {
    let mut runner = System {
        timeout: TIMEOUT,
        c_locale: false,
    };
    let path = state_path();
    // From the state a command reads to the state it saves and the groups it
    // removes, no other command may run beside it.
    let outcome = lock_session().and_then(|_lock| match command {
        "start" => start(
            args.value("--restore-id").unwrap_or(""),
            args.value("--restore-name").unwrap_or(""),
            &mut runner,
            &path,
            Path::new(MODULE_PATH),
        ),
        "stop" => stop(args, &mut runner, &path),
        "select" if args.flag("--follow-default") => follow_selection(&mut runner, &path),
        "select" => select(
            &args.positional,
            args.value("--local-name").unwrap_or(""),
            &mut runner,
            &path,
        ),
        _ => status(&mut runner, &path),
    });
    outcome.unwrap_or_else(|detail| (failed(&detail), 1))
}

fn usage(message: &str) -> Outcome {
    (
        json!({"ok": false, "error": format!("{USAGE}: {message}")}),
        2,
    )
}

fn runtime_dir() -> PathBuf {
    std::env::var_os("XDG_RUNTIME_DIR")
        .filter(|dir| !dir.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(format!("/run/user/{}", rustix::process::getuid().as_raw()))
        })
}

fn state_path() -> PathBuf {
    if let Some(path) =
        std::env::var_os("FOAMY_AUDIO_AIRPLAY_STATE").filter(|path| !path.is_empty())
    {
        return PathBuf::from(path);
    }
    runtime_dir().join("foamy-audio-airplay.json")
}

/// Holds the lock that lets one `airplay` command run at a time, also
/// across helpers of different shells (the stop a quitting shell started
/// can still run when the next shell selects). The wait is a blocked flock
/// on a thread of its own, so it ends the moment the lock is free; when
/// `LOCK_WAIT` runs out, that thread stays blocked until the process exits.
fn lock_session() -> Result<FileLock, String> {
    let path = runtime_dir().join("foamy-audio-airplay.lock");
    let (sender, receiver) = mpsc::channel();
    thread::spawn(move || sender.send(FileLock::exclusive(&path)));
    match receiver.recv_timeout(LOCK_WAIT) {
        Ok(lock) => lock.map_err(|error| error.to_string()),
        Err(_) => Err(format!(
            "another AirPlay command did not finish within {} seconds",
            LOCK_WAIT.as_secs()
        )),
    }
}

fn valid_peer(peer: &Value) -> bool {
    let Some(peer) = peer.as_object() else {
        return false;
    };
    ["name", "hostname", "vendor", "model"]
        .iter()
        .all(|key| peer.get(*key).is_some_and(Value::is_string))
        && peer
            .get("address")
            .and_then(Value::as_str)
            .is_some_and(|s| s.parse::<std::net::IpAddr>().is_ok())
        && peer
            .get("port")
            .and_then(Value::as_u64)
            .is_some_and(|p| (1..=65535).contains(&p))
}

fn local_output_name(name: &str) -> bool {
    !name.is_empty() && !name.starts_with("raop_sink.") && !name.starts_with(GROUP_PREFIX)
}

fn valid_state(state: &State) -> bool {
    let id = |value: &Value| value.as_u64().is_some_and(|v| u32::try_from(v).is_ok());
    let text = |value: &Value| value.as_str().is_some_and(|s| !s.contains('\0'));
    // A pending load has a tag before pactl returns its module number.
    // Select can also write a routing record before discovery starts.
    let tagged = state.contains_key("moduleTag");
    let discovery = state.contains_key("moduleId") || tagged;
    let restore = state.contains_key("restoreName");
    let group = state.contains_key("groupName");
    if (state.contains_key("owned") && (!discovery || tagged))
        || state.contains_key("peers") != discovery
        || (discovery && !restore)
        || (restore
            && !state["restoreName"]
                .as_str()
                .is_some_and(|name| (discovery && name.is_empty()) || local_output_name(name)))
        || state.contains_key("restoreId") != restore
        || state.contains_key("groupModuleId") != group
    {
        return false;
    }
    // A newly started discovery session can precede the first selection.
    // Both session writers publish group identity and selected speakers together.
    if !state.contains_key("selectedNames") && (!discovery || group) {
        return false;
    }
    state.iter().all(|(key, value)| match key.as_str() {
        "moduleId" | "groupModuleId" => id(value),
        "moduleTag" => value.as_str().is_some_and(|tag| {
            tag.len() == 32
                && tag
                    .bytes()
                    .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
        }),
        "owned" => value.is_boolean(),
        "groupName" => value.as_str().is_some_and(valid_group_name),
        "selectedNames" => value.as_array().is_some_and(|names| {
            let mut distinct = std::collections::HashSet::new();
            group == (names.len() > 1)
                && (!names.is_empty()
                    || state
                        .get("restoreName")
                        .and_then(Value::as_str)
                        .is_some_and(|s| !s.is_empty()))
                && names.iter().all(|v| {
                    text(v)
                        && v.as_str().is_some_and(|s| {
                            s.starts_with("raop_sink.")
                                && (!group || group_member_name_ok(s))
                                && distinct.insert(s)
                        })
                })
        }),
        "restoreName" | "restoreId" => text(value),
        "peers" => value
            .as_array()
            .is_some_and(|peers| peers.len() <= MAX_RECEIVERS && peers.iter().all(valid_peer)),
        _ => false,
    })
}

fn read_state(path: &Path) -> Result<State, String> {
    let bytes = match crate::read_owned_record(path, MAX_STATE) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(State::new()),
        Err(error) => return Err(format!("Cannot read {}: {error}", path.display())),
    };
    let invalid = || format!("Invalid AirPlay session record: {}", path.display());
    let mut state: State = serde_json::from_slice(&bytes).map_err(|_| invalid())?;
    // Older records can carry extra metadata. Only session fields may enter
    // a helper reply; in particular, a record cannot override ok or active.
    state.retain(|key, _| {
        matches!(
            key.as_str(),
            "moduleId"
                | "moduleTag"
                | "owned"
                | "restoreId"
                | "restoreName"
                | "peers"
                | "groupModuleId"
                | "groupName"
                | "selectedNames"
        )
    });
    if !valid_state(&state) {
        return Err(invalid());
    }
    // A legacy ownership flag cannot distinguish a reused module number.
    state.remove("owned");
    Ok(state)
}

fn write_state(path: &Path, state: &State) -> Result<(), String> {
    if state.is_empty() {
        // Rolling back an operation started without a session restores absence.
        return remove_state(path).map_err(|error| error.to_string());
    }
    if !valid_state(state) {
        return Err("Invalid AirPlay session data".into());
    }
    // Serde writes directly into a bounded slice. Escaping peer metadata can
    // expand the JSON beyond the browse command's byte count.
    let mut data = vec![0; MAX_STATE as usize];
    let mut remaining = data.as_mut_slice();
    serde_json::to_writer(&mut remaining, state).map_err(|e| match e.io_error_kind() {
        Some(ErrorKind::WriteZero) => "AirPlay session exceeds the size limit".into(),
        _ => e.to_string(),
    })?;
    let used = MAX_STATE as usize - remaining.len();
    write_record(path, &data[..used])
}

fn write_record(path: &Path, data: &[u8]) -> Result<(), String> {
    if let Some(parent) = path
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
    {
        std::fs::create_dir_all(parent)
            .map_err(|error| format!("cannot create {}: {error}", parent.display()))?;
    }
    foamy_helper::fs::write_atomic(path, data, 0o600).map_err(|error| error.to_string())
}

fn remove_state(path: &Path) -> std::io::Result<()> {
    match std::fs::remove_file(path) {
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(()),
        other => other,
    }
}

/// Runs a pactl step that must succeed: its stripped stdout, or its last
/// diagnostic line as the error.
fn checked(runner: &mut dyn Runner, argv: &[&str]) -> Result<String, String> {
    let result = runner.run(argv)?;
    if result.code != 0 {
        return Err(last_line(&result, &format!("{} failed", argv[0])));
    }
    Ok(py::strip(&result.stdout).to_string())
}

fn parse_json(text: &str, what: &str) -> Result<Value, String> {
    serde_json::from_str(text).map_err(|error| format!("{what}: {error}"))
}

// ---- parsing ---------------------------------------------------------------

#[derive(Default)]
struct DiscoveryModules {
    first: Option<u32>,
    current: Option<u32>,
}

fn parse_modules(output: &str, state: &State) -> DiscoveryModules {
    let remembered = state.get("moduleId").and_then(Value::as_u64);
    let tag = state
        .get("moduleTag")
        .and_then(Value::as_str)
        .map(|tag| format!("foamy.session={tag}"));
    let mut modules = DiscoveryModules::default();
    for line in output.lines() {
        let mut fields = line.split_ascii_whitespace();
        let Some(id) = fields.next().and_then(|s| s.parse::<u32>().ok()) else {
            continue;
        };
        let Some(name @ (PULSE_MODULE | PIPEWIRE_MODULE)) = fields.next() else {
            continue;
        };
        modules.first.get_or_insert(id);
        // pipewire-pulse reuses freed numbers, even for another discovery
        // module. Only our exact load argument also identifies a pending load.
        let matches = match tag.as_deref() {
            Some(arg) => {
                name == PULSE_MODULE
                    && remembered.is_none_or(|n| n == u64::from(id))
                    && fields.next() == Some(arg)
                    && fields.next().is_none()
            }
            None => remembered == Some(u64::from(id)),
        };
        if matches {
            modules.current = Some(id);
            break;
        }
    }
    modules
}

/// Avahi's `\ddd` byte escapes, then UTF-8 with invalid bytes replaced.
pub fn decode_avahi(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut at = 0;
    while at < bytes.len() {
        if bytes[at] == b'\\'
            && at + 4 <= bytes.len()
            && bytes[at + 1..at + 4].iter().all(u8::is_ascii_digit)
        {
            let value = (bytes[at + 1] - b'0') as u32 * 100
                + (bytes[at + 2] - b'0') as u32 * 10
                + (bytes[at + 3] - b'0') as u32;
            if value <= 255 {
                decoded.push(value as u8);
            } else {
                decoded.extend_from_slice(&bytes[at..at + 4]);
            }
            at += 4;
        } else {
            decoded.push(bytes[at]);
            at += 1;
        }
    }
    String::from_utf8_lossy(&decoded).into_owned()
}

/// `TXT_FIELD.findall`: `"key=value"` pairs, the value with `\x` escapes
/// kept as written; later keys win.
pub fn txt_fields(text: &str) -> Map<String, Value> {
    let chars: Vec<char> = text.chars().collect();
    let mut fields = Map::new();
    let mut at = 0;
    while at < chars.len() {
        if chars[at] != '"' {
            at += 1;
            continue;
        }
        let key_start = at + 1;
        let mut cursor = key_start;
        while cursor < chars.len() && chars[cursor] != '"' && chars[cursor] != '=' {
            cursor += 1;
        }
        if cursor == key_start || cursor >= chars.len() || chars[cursor] != '=' {
            at += 1;
            continue;
        }
        let key: String = chars[key_start..cursor].iter().collect();
        let value_start = cursor + 1;
        cursor = value_start;
        let end = loop {
            match chars.get(cursor) {
                Some('"') => break Some(cursor),
                Some('\\') => match chars.get(cursor + 1) {
                    Some(next) if *next != '\n' => cursor += 2,
                    _ => break None,
                },
                Some(_) => cursor += 1,
                None => break None,
            }
        };
        match end {
            Some(end) => {
                let value: String = chars[value_start..end].iter().collect();
                fields.insert(key, Value::String(decode_avahi(&value)));
                at = end + 1;
            }
            None => at += 1,
        }
    }
    fields
}

fn parse_record(fields: &[&str]) -> Option<(String, Map<String, Value>)> {
    let port = py::int(fields[8])?;
    if !(1..65536).contains(&port) || fields[7].parse::<std::net::IpAddr>().is_err() {
        return None;
    }
    let service = decode_avahi(fields[3]);
    let hostname = decode_avahi(fields[6]);
    let txt = txt_fields(fields[9]);
    let name = match service.split_once('@') {
        Some((_, after)) => after.to_string(),
        None => service.clone(),
    };
    let vendor = if hostname.to_lowercase().starts_with("sonos-") {
        "Sonos"
    } else {
        ""
    };
    let mut receiver = Map::new();
    receiver.insert("name".into(), name.into());
    receiver.insert("hostname".into(), hostname.into());
    receiver.insert("address".into(), fields[7].into());
    receiver.insert("port".into(), (port as i64).into());
    receiver.insert("vendor".into(), vendor.into());
    receiver.insert(
        "model".into(),
        txt.get("am").cloned().unwrap_or_else(|| "".into()),
    );
    Some((service.to_lowercase(), receiver))
}

pub fn parse_avahi_receivers(output: &str) -> Result<Vec<Value>, String> {
    let mut receivers: Vec<(String, Map<String, Value>)> = Vec::new();
    for line in output.lines() {
        // One DNS response fits in 64 KiB. Bound decoded fields and TXT parsing
        // before copying strings from a malformed browse result.
        if line.len() > 65535 {
            return Err("AirPlay receiver record exceeds the size limit".into());
        }
        let fields: Vec<&str> = line.splitn(10, ';').collect();
        if fields.len() < 10 || fields[0] != "=" {
            continue;
        }
        // One malformed record must not hide every other speaker.
        let Some((key, receiver)) = parse_record(&fields) else {
            continue;
        };
        let address = |receiver: &Map<String, Value>| {
            receiver["address"].as_str().unwrap_or("").contains(':')
        };
        let full = receivers.len() == MAX_RECEIVERS;
        match receivers.iter_mut().find(|(known, _)| *known == key) {
            // Prefer the IPv4 record: PipeWire puts that address in the RAOP node name.
            Some((_, current)) => {
                if address(current) && !address(&receiver) {
                    *current = receiver;
                }
            }
            None if full => {
                return Err("Too many AirPlay receivers".into());
            }
            None => receivers.push((key, receiver)),
        }
    }
    Ok(receivers
        .into_iter()
        .map(|(_, receiver)| Value::Object(receiver))
        .collect())
}

// ---- steps -----------------------------------------------------------------

fn discover(runner: &mut dyn Runner) -> Result<Vec<Value>, String> {
    let result = runner.run(&["avahi-browse", "-rtp", "_raop._tcp"])?;
    if result.code == 0 {
        parse_avahi_receivers(&result.stdout)
    } else {
        Ok(Vec::new())
    }
}

fn discovery_modules(
    runner: &mut dyn Runner,
    state: &State,
) -> Result<Result<DiscoveryModules, String>, String> {
    let result = runner.run(&["pactl", "list", "modules", "short"])?;
    Ok(if result.code != 0 {
        Err(last_line(&result, "Could not inspect PipeWire modules"))
    } else {
        Ok(parse_modules(&result.stdout, state))
    })
}

fn remove_discovery(state: &State, runner: &mut dyn Runner) -> Result<(), String> {
    if state.contains_key("moduleTag")
        && let Some(id) = discovery_modules(runner, state)??.current
    {
        checked(runner, &["pactl", "unload-module", &id.to_string()])?;
    }
    Ok(())
}

fn route(name: &str, runner: &mut dyn Runner) -> Result<(), String> {
    checked(runner, &["pactl", "set-default-sink", name])?;
    // WirePlumber applies default metadata asynchronously after pactl returns.
    let mut applied = false;
    for _ in 0..20 {
        if checked(runner, &["pactl", "get-default-sink"])? == name {
            applied = true;
            break;
        }
        thread::sleep(Duration::from_millis(100));
    }
    if !applied {
        return Err("The selected output did not become the default".into());
    }
    move_streams(name, runner)
}

fn move_streams(name: &str, runner: &mut dyn Runner) -> Result<(), String> {
    let streams = parse_json(
        &checked(runner, &["pactl", "-f", "json", "list", "sink-inputs"])?,
        "invalid sink-input list",
    )?;
    let streams = streams
        .as_array()
        .ok_or("invalid sink-input list: not a list")?;
    for stream in streams {
        let stream = stream
            .as_object()
            .ok_or("invalid sink-input list: not an object")?;
        let app = match stream.get("properties") {
            None => None,
            Some(Value::Object(properties)) => properties.get("application.name"),
            Some(_) => return Err("invalid sink-input list: properties is not an object".into()),
        };
        // Processing and combine streams must stay on their physical targets.
        if let Some(app) = app
            && py::truthy(app)
            && *app != "EasyEffects"
        {
            let index = stream
                .get("index")
                .ok_or("invalid sink-input list: a stream has no index")?;
            checked(
                runner,
                &["pactl", "move-sink-input", &py::str_of(index), name],
            )?;
        }
    }
    Ok(())
}

fn remove_group(state: &State, runner: &mut dyn Runner) -> Result<(), String> {
    let Some(module_id) =
        py::integer(state.get("groupModuleId")).and_then(|id| u32::try_from(id).ok())
    else {
        return Ok(());
    };
    let Some(name) = state
        .get("groupName")
        .and_then(Value::as_str)
        .filter(|name| valid_group_name(name))
    else {
        return Ok(());
    };
    let id = module_id.to_string();
    let sink = format!("sink_name={name}");
    let modules = checked(runner, &["pactl", "list", "modules", "short"])?;
    // IDs can be reused after a server restart; verify our unique sink name too.
    for line in py::splitlines(&modules) {
        let fields: Vec<&str> = line.split('\t').collect();
        if fields.len() >= 3
            && fields[0] == id
            && fields[1] == "module-combine-sink"
            && py::split_whitespace(fields[2]).any(|argument| argument == sink)
        {
            checked(runner, &["pactl", "unload-module", &id])?;
        }
    }
    Ok(())
}

// The routing state can be rolled back or replaced before cleanup. Keep a
// separate list of owned groups across those writes, under the same lock.
type Groups = BTreeMap<String, Option<u32>>;

fn random_id() -> Result<u128, String> {
    let mut nonce = [0; 16];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut nonce))
        .map_err(|error| error.to_string())?;
    Ok(u128::from_ne_bytes(nonce))
}

fn valid_group_name(name: &str) -> bool {
    name.strip_prefix(GROUP_PREFIX).is_some_and(|tail| {
        !tail.is_empty() && tail.len() <= 39 && tail.bytes().all(|b| b.is_ascii_digit())
    })
}

fn remember_group(state: &State, groups: &mut Groups) {
    if let (Some(name), Some(id)) = (
        state
            .get("groupName")
            .and_then(Value::as_str)
            .filter(|name| valid_group_name(name)),
        py::integer(state.get("groupModuleId")).and_then(|id| u32::try_from(id).ok()),
    ) {
        groups.insert(name.to_string(), Some(id));
    }
}

fn read_groups(path: &Path) -> Result<Groups, String> {
    let journal = path.with_added_extension("groups");
    let bytes = match crate::read_owned_record(&journal, MAX_STATE) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(Groups::new()),
        Err(error) => return Err(format!("Cannot read {}: {error}", journal.display())),
    };
    let groups: Groups = serde_json::from_slice(&bytes).map_err(|error| error.to_string())?;
    if groups.keys().any(|name| !valid_group_name(name)) {
        return Err("Invalid AirPlay group ownership record".into());
    }
    Ok(groups)
}

fn write_groups(path: &Path, groups: &Groups) -> Result<(), String> {
    let journal = path.with_added_extension("groups");
    let bytes = serde_json::to_vec(groups).map_err(|error| error.to_string())?;
    if bytes.len() as u64 > MAX_STATE {
        return Err("Too many outstanding AirPlay groups; stop discovery and retry".into());
    }
    write_record(&journal, &bytes)
}

/// A missing load reply leaves a recorded random name but no id. Once pactl
/// supplies an id, both it and the exact sink name must still match.
fn clean_groups(state: &State, path: &Path, runner: &mut dyn Runner) -> Result<(), String> {
    let groups = read_groups(path)?;
    if groups.is_empty() {
        return Ok(());
    }
    let modules = checked(runner, &["pactl", "list", "modules", "short"])?;
    for line in modules.lines() {
        let mut fields = line.split('\t');
        let Some(id) = fields.next().and_then(|field| field.parse::<u32>().ok()) else {
            continue;
        };
        if fields.next() != Some("module-combine-sink") {
            continue;
        }
        let Some(name) = fields.next().and_then(|args| {
            args.split_ascii_whitespace()
                .find_map(|arg| arg.strip_prefix("sink_name="))
        }) else {
            continue;
        };
        let Some(known_id) = groups.get(name) else {
            continue;
        };
        if known_id.is_some_and(|expected| expected != id)
            || (state.get("groupName").and_then(Value::as_str) == Some(name)
                && py::integer(state.get("groupModuleId")) == Some(i64::from(id)))
        {
            continue;
        }
        checked(runner, &["pactl", "unload-module", &id.to_string()])?;
    }
    // The current group, if any, is already in the committed session state.
    remove_state(&path.with_added_extension("groups")).map_err(|error| error.to_string())
}

fn list_sinks(runner: &mut dyn Runner) -> Result<Vec<Value>, String> {
    match parse_json(
        &checked(runner, &["pactl", "-f", "json", "list", "sinks"])?,
        "invalid sink list",
    )? {
        Value::Array(sinks) => Ok(sinks),
        _ => Err("invalid sink list: not a list".into()),
    }
}

fn sink_name(sink: &Value) -> Result<&str, String> {
    sink.get("name")
        .and_then(Value::as_str)
        .ok_or_else(|| "invalid sink list: a sink has no name".to_string())
}

fn sink_index(sink: &Value) -> Result<u32, String> {
    sink.get("index")
        .and_then(Value::as_u64)
        .and_then(|v| u32::try_from(v).ok())
        .ok_or_else(|| "invalid sink list: invalid sink index".into())
}

// Match Model.isAirplaySink even when a PipeWire rule renamed the speaker.
// A default missing from the listing may still be binding.
fn local_default(runner: &mut dyn Runner) -> Result<Option<(String, u32)>, String> {
    let output = checked(runner, &["pactl", "get-default-sink"])?;
    let name = output.to_ascii_lowercase();
    if name.is_empty()
        || name.starts_with(GROUP_PREFIX)
        || name.contains("raop_sink")
        || name.contains("raop-sink")
    {
        return Ok(None);
    }
    for sink in list_sinks(runner)? {
        if sink_name(&sink)? != output {
            continue;
        }
        let Some(props) = sink.get("properties").and_then(Value::as_object) else {
            return Ok(None);
        };
        if ["device.api", "node.driver"].iter().any(|key| {
            props
                .get(*key)
                .and_then(Value::as_str)
                .is_some_and(|v| v.eq_ignore_ascii_case("raop"))
        }) || ["raop.ip", "raop.name"]
            .iter()
            .any(|key| props.get(*key).is_some_and(py::truthy))
        {
            return Ok(None);
        }
        return Ok(Some((output, sink_index(&sink)?)));
    }
    Ok(None)
}

fn follow_default(runner: &mut dyn Runner) -> Result<Option<(String, u32)>, String> {
    if local_default(runner)?.is_none() {
        return Ok(None);
    }
    // PipeWire resolves this per stream and clears the fixed target. A
    // switch during the move must not pin apps to the previous default.
    move_streams("@DEFAULT_SINK@", runner)?;
    local_default(runner)
}

/// Whether `name` can go into `sinks=` unchanged. pactl joins the module
/// arguments with spaces and pipewire-pulse splits them again: whitespace ends
/// an unquoted value, a backslash escapes the next character, a leading quote
/// opens a quoted value, and module-combine-sink splits `sinks` on commas.
/// PipeWire names a discovered speaker `raop_sink.<host>.<ip>.<port>` with the
/// host in Avahi's escaped form, so a space or non-ASCII letter in a speaker's
/// host name arrives as `\032`-style escapes; a stream rule in the user's
/// PipeWire config can set any node.name.
fn group_member_name_ok(name: &str) -> bool {
    !name
        .chars()
        .any(|c| c.is_whitespace() || c.is_control() || matches!(c, ',' | '"' | '\'' | '\\'))
}

/// Undoes a select that failed after it began: routes back to `previous`
/// when routing began, then removes the new `group` (none when empty). Apps
/// go back first so they never target a dead sink. A failing route back's
/// error, then a failing removal's, replaces `error`.
fn roll_back(
    mut error: String,
    previous: Option<&str>,
    group: &State,
    runner: &mut dyn Runner,
) -> String {
    if let Some(previous) = previous
        && let Err(rollback) = route(previous, runner)
    {
        error = rollback;
    }
    if let Err(cleanup) = remove_group(group, runner) {
        error = cleanup;
    }
    error
}

fn refuse(message: &str) -> Result<Outcome, String> {
    Ok((json!({"ok": false, "error": message}), 1))
}

/// The reply when a step after routing failed and the new output stays:
/// once the previous group is gone, routing back could fail as well. The
/// text says that the output changed, `details` the cause, and
/// `selectedNames` and `target` the switch that stays, for the panel to
/// take as after a select that succeeded.
fn failed_after_routing(
    message: &str,
    details: String,
    names: &[String],
    target: &str,
) -> Result<Outcome, String> {
    Ok((
        json!({"ok": false, "error": message, "details": details, "selectedNames": names, "target": target}),
        1,
    ))
}

fn follow_selection(runner: &mut dyn Runner, path: &Path) -> Result<Outcome, String> {
    let mut state = read_state(path)?;
    if state.is_empty() {
        return refuse("AirPlay discovery failed");
    }
    let Some((name, index)) = follow_default(runner)? else {
        let names = state.get("selectedNames").and_then(Value::as_array);
        return Ok((
            json!({"ok": true, "error": "", "selectedNames": names.cloned().unwrap_or_default()}),
            0,
        ));
    };
    state.insert("restoreName".into(), name.as_str().into());
    state.insert("restoreId".into(), index.to_string().into());
    save_selection(state, &[], &name, State::new(), None, runner, path)
}

pub fn select(
    names: &[String],
    local_name: &str,
    runner: &mut dyn Runner,
    path: &Path,
) -> Result<Outcome, String> {
    let mut state = read_state(path)?;
    let mut unique: Vec<String> = Vec::new();
    for name in names {
        if !unique.contains(name) {
            unique.push(name.clone());
        }
    }
    let names = unique;
    if !local_name.is_empty() && !names.is_empty() {
        return refuse("Choose a local output or AirPlay speakers, not both.");
    }
    let sinks = list_sinks(runner)?;
    let mut sink_names = Vec::with_capacity(sinks.len());
    for sink in &sinks {
        sink_names.push(sink_name(sink)?);
    }
    if !local_name.is_empty() {
        let Some(position) = sink_names.iter().position(|name| *name == local_name) else {
            return refuse("The local output is no longer available.");
        };
        if !local_output_name(local_name) {
            return refuse("The local output is no longer available.");
        }
        let index = sink_index(&sinks[position])?;
        state.insert("restoreName".into(), local_name.into());
        state.insert("restoreId".into(), index.to_string().into());
    }
    if names.iter().any(|name| {
        !sink_names
            .iter()
            .any(|sink| sink.starts_with("raop_sink.") && sink == name)
    }) {
        return refuse("An AirPlay speaker is no longer available. Reopen the panel.");
    }
    let mut target = match names.first() {
        Some(name) => name.clone(),
        None if !local_name.is_empty() => local_name.to_string(),
        None => py::or_value(state.get("restoreName"))
            .map(py::str_of)
            .unwrap_or_default(),
    };
    if target.is_empty() {
        return refuse("No local output is available");
    }
    if names.len() > 1 && !names.iter().all(|name| group_member_name_ok(name)) {
        return refuse("An AirPlay speaker's name can't be used in a group.");
    }
    let mut group = State::new();
    if names.len() > 1 {
        let group_name = format!("{GROUP_PREFIX}{}", random_id()?);
        let mut groups = read_groups(path)?;
        // Save the request before pactl can create a group. Legacy sessions
        // record only their current group, which also needs to survive a swap.
        remember_group(&state, &mut groups);
        groups.insert(group_name.clone(), None);
        write_groups(path, &groups)?;
        let sink_name = format!("sink_name={group_name}");
        let sinks = format!("sinks={}", names.join(","));
        let id = checked(
            runner,
            &[
                "pactl",
                "load-module",
                "module-combine-sink",
                &sink_name,
                &sinks,
                "latency_compensate=true",
                "sink_properties=device.description=\"AirPlay group\"",
            ],
        )?;
        let module_id = py::int(&id)
            .and_then(|id| u32::try_from(id).ok())
            .ok_or_else(|| format!("invalid literal for int() with base 10: '{id}'"))?;
        group.insert("groupModuleId".into(), module_id.into());
        group.insert("groupName".into(), group_name.clone().into());
        groups.insert(group_name.clone(), Some(module_id));
        if let Err(error) = write_groups(path, &groups) {
            return Err(roll_back(error, None, &group, runner));
        }
        target = group_name;
    }
    let previous = match checked(runner, &["pactl", "get-default-sink"]) {
        Ok(previous) => previous,
        // Nothing was routed yet: only the new group goes.
        Err(error) => return Err(roll_back(error, None, &group, runner)),
    };
    if let Err(error) = route(&target, runner) {
        return Err(roll_back(error, Some(&previous), &group, runner));
    }
    save_selection(state, &names, &target, group, Some(&previous), runner, path)
}

fn save_selection(
    mut state: State,
    names: &[String],
    target: &str,
    group: State,
    previous: Option<&str>,
    runner: &mut dyn Runner,
    path: &Path,
) -> Result<Outcome, String> {
    let recorded = state.clone();
    // Without a new group there is nothing to roll back, so the previous
    // group goes first: the file records it until it is unloaded, also when
    // the helper is stopped meanwhile. With a new group, the new state is
    // saved first: a failed save then still finds the previous group loaded,
    // so routing back to it works.
    if group.is_empty()
        && let Err(error) = remove_group(&recorded, runner)
    {
        return failed_after_routing(
            "Output changed, but an earlier AirPlay group could not be removed.",
            error,
            names,
            target,
        );
    }
    state.remove("groupModuleId");
    state.remove("groupName");
    state.extend(group.clone());
    state.insert("selectedNames".into(), json!(names));
    if let Err(error) = write_state(path, &state) {
        if group.is_empty() {
            return failed_after_routing(
                "Output changed, but the AirPlay session could not be saved.",
                error,
                names,
                target,
            );
        }
        // Nothing records the new group, so the select is undone: apps go
        // back to the previous output and the new group goes.
        let error = roll_back(error, previous, &group, runner);
        // The save fails after the file was replaced when only syncing its
        // directory fails. The file then no longer records the previous
        // group, which is still loaded: record the previous state again.
        if read_state(path)? == state
            && let Err(rewrite) = write_state(path, &recorded)
        {
            return Err(rewrite);
        }
        return Err(error);
    }
    if !group.is_empty()
        && let Err(error) = remove_group(&recorded, runner)
    {
        let error = roll_back(error, previous, &group, runner);
        // Apps went back to the previous output, and the previous group may
        // still be loaded: the state records it again.
        return Err(match write_state(path, &recorded) {
            Ok(()) => error,
            Err(rewrite) => rewrite,
        });
    }
    // Last: the state records this select's group by now, and the output is
    // none of the groups that earlier selects left behind.
    if let Err(error) = clean_groups(&state, path, runner) {
        return failed_after_routing(
            "Output changed, but an earlier AirPlay group could not be removed.",
            error,
            names,
            target,
        );
    }
    Ok((
        json!({"ok": true, "error": "", "selectedNames": names, "target": target}),
        0,
    ))
}

pub fn start(
    restore_id: &str,
    restore_name: &str,
    runner: &mut dyn Runner,
    path: &Path,
    module_path: &Path,
) -> Result<Outcome, String> {
    if !restore_name.is_empty() && !local_output_name(restore_name) {
        return Err("A local restore output is required.".into());
    }
    let current = read_state(path)?;
    let existing = match discovery_modules(runner, &current)? {
        Ok(modules) => modules,
        Err(error) => return Ok((json!({"ok": false, "error": error}), 1)),
    };
    let mut payload = current.clone();
    for (key, value) in [("restoreId", restore_id), ("restoreName", restore_name)] {
        if !value.is_empty() || !payload.contains_key(key) {
            payload.insert(key.into(), value.into());
        }
    }
    payload.insert("peers".into(), Value::Array(Vec::new()));
    if existing.current.is_none() {
        // Another client's module can be borrowed, never claimed.
        payload.remove("moduleId");
        payload.remove("moduleTag");
    }
    let module_id = if let Some(id) = existing.current.or(existing.first) {
        id
    } else {
        if !std::fs::metadata(module_path).is_ok_and(|meta| meta.is_file()) {
            return Ok((
                json!({"ok": false, "error": "AirPlay support is not installed (pipewire-zeroconf)"}),
                2,
            ));
        }
        // Save the tag before loading so a stopped helper cannot lose the
        // only way to identify its module while waiting for pactl's reply.
        let tag = format!("{:032x}", random_id()?);
        let argument = format!("foamy.session={tag}");
        payload.insert("moduleTag".into(), tag.into());
        write_state(path, &payload)?;
        // A timeout or pactl diagnostic can echo the load arguments.
        let hide_tag = |message: String| message.replace(&argument, "[session]");
        let result = runner
            .run(&["pactl", "load-module", PULSE_MODULE, &argument])
            .map_err(hide_tag)?;
        match (result.code, result.stdout.trim().parse::<u32>()) {
            (0, Ok(id)) => id,
            (code, _) => {
                remove_discovery(&payload, runner)?;
                write_state(path, &current)?;
                if code == 0 {
                    return refuse("PipeWire returned an invalid AirPlay module id");
                }
                let error = hide_tag(last_line(&result, "Could not start AirPlay discovery"));
                let code = u8::try_from(code).unwrap_or(1);
                return Ok((json!({"ok": false, "error": error}), code));
            }
        }
    };
    payload.insert("moduleId".into(), module_id.into());
    // A failed or interrupted scan still leaves a session for stop.
    write_state(path, &payload)?;
    let scan = discover(runner).and_then(|peers| {
        payload.insert("peers".into(), Value::Array(peers));
        write_state(path, &payload)
    });
    if let Err(error) = scan {
        // The session saved above is active: the panel ends it.
        let mut reply = failed(&error);
        reply["active"] = true.into();
        return Ok((reply, 1));
    }
    let mut reply = State::new();
    reply.insert("ok".into(), true.into());
    reply.insert("error".into(), "".into());
    payload.remove("moduleTag");
    reply.extend(payload);
    Ok((Value::Object(reply), 0))
}

fn stop(args: &py::Args, runner: &mut dyn Runner, path: &Path) -> Result<Outcome, String> {
    let restore_name = args.value("--restore-name").unwrap_or("");
    if !restore_name.is_empty() && !local_output_name(restore_name) {
        return Err("A local restore output is required.".into());
    }
    let current = read_state(path)?;
    let target = if !restore_name.is_empty() {
        restore_name.to_string()
    } else {
        py::or_value(current.get("restoreName"))
            .map(py::str_of)
            .unwrap_or_default()
    };
    if !args.flag("--follow-default") && !args.flag("--skip-restore") && !target.is_empty() {
        route(&target, runner)?;
    } else if !current.is_empty() {
        // A stop can wait behind a selection. Protect the return route even
        // when the session borrows discovery and owns no modules.
        let local = if args.flag("--follow-default") {
            follow_default(runner)?
        } else {
            local_default(runner)?
        };
        if local.is_none() {
            return Ok((
                json!({"ok": true, "active": true, "error": "", "restoreName": target}),
                0,
            ));
        }
    }
    remove_group(&current, runner)?;
    clean_groups(&current, path, runner)?;
    remove_discovery(&current, runner)?;
    if let Err(error) = remove_state(path) {
        return Ok((
            json!({"ok": false, "error": format!("Could not clear AirPlay session state: {error}"), "restoreName": target}),
            1,
        ));
    }
    Ok((json!({"ok": true, "error": "", "restoreName": target}), 0))
}

pub fn status(runner: &mut dyn Runner, path: &Path) -> Result<Outcome, String> {
    let mut current = read_state(path)?;
    let existing = match discovery_modules(runner, &current)? {
        Ok(modules) => modules,
        Err(error) => return Ok((json!({"ok": false, "active": false, "error": error}), 1)),
    };
    if let Some(id) = existing.current {
        if !current.contains_key("moduleId") {
            current.insert("moduleId".into(), id.into());
            write_state(path, &current)?;
        }
    } else if !current.is_empty() {
        // Losing discovery does not prove the recorded combine sink disappeared.
        if current.contains_key("groupName") {
            let mut groups = read_groups(path)?;
            remember_group(&current, &mut groups);
            if !groups.is_empty() {
                write_groups(path, &groups)?;
            }
        }
        remove_state(path).map_err(|error| error.to_string())?;
        current = State::new();
    }
    let mut reply = State::new();
    reply.insert("ok".into(), true.into());
    reply.insert("active".into(), existing.current.is_some().into());
    reply.insert("error".into(), "".into());
    current.remove("moduleTag");
    reply.extend(current);
    Ok((Value::Object(reply), 0))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::run::tests::Script;
    use crate::tests::Dir;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn avahi_escapes() {
        assert_eq!(decode_avahi(r"Kj\195\184kken"), "Kjøkken");
        assert_eq!(decode_avahi(r"a\064b"), "a@b");
        assert_eq!(decode_avahi(r"x\999y\12"), r"x\999y\12");
        assert_eq!(decode_avahi(r"\255"), "\u{fffd}");
        assert_eq!(decode_avahi(r"end\046"), "end.");
    }

    /// TXT text comes from any device on the network and is read by a
    /// hand-written scanner: whatever it holds, the speaker stays listed.
    #[test]
    fn a_garbled_txt_record_does_not_hide_the_speaker() {
        for txt in [
            r#""cn=0,1" "am=Beam" "q=a\"b" "=x" "am=One" junk "k=v"#,
            r#""bad "am=X""#,
            r#""am=One" "abc"#,
            r#""k=v\"#,
            "",
        ] {
            let line = format!(
                "=;eth0;IPv4;Stue;AirTunes Remote Audio;local;stue.local;192.0.2.17;7000;{txt}\n"
            );
            // A panic in the scanner does not name the input: say it first.
            eprintln!("TXT record: {txt}");
            let receivers = parse_avahi_receivers(&line).unwrap();
            assert_eq!(receivers.len(), 1, "{txt}");
            assert_eq!(receivers[0]["name"], "Stue", "{txt}");
        }
    }

    #[test]
    fn missing_pipewire_support_is_actionable() {
        let dir = Dir::new();
        let mut runner = Script::new().ok("");
        let (reply, code) = start(
            "",
            "",
            &mut runner,
            &dir.0.join("state.json"),
            &dir.0.join("missing.so"),
        )
        .unwrap();
        assert_eq!(code, 2);
        assert_eq!(
            reply["error"],
            "AirPlay support is not installed (pipewire-zeroconf)"
        );
    }

    #[test]
    fn status_drops_a_session_when_another_scan_reuses_its_number() {
        let dir = Dir::new();
        let module = dir.0.join("libpipewire-module-raop-discover.so");
        std::fs::write(&module, b"").unwrap();
        let state = dir.0.join("state.json");
        let mut runner = Script::new().ok("").ok("536870916\n").ok("").ok(
            "536870916\tmodule-raop-discover\tfoamy.session=0123456789abcdef0123456789abcdef\n",
        );
        let (reply, code) =
            start("62", "alsa_output.creative", &mut runner, &state, &module).unwrap();
        assert_eq!(code, 0);
        assert_eq!(reply["moduleId"], 536870916);
        assert!(!reply.as_object().unwrap().contains_key("moduleTag"));
        assert_eq!(
            read_state(&state).unwrap()["restoreName"],
            "alsa_output.creative"
        );
        let (reply, code) = status(&mut runner, &state).unwrap();
        assert_eq!(code, 0);
        assert_eq!(reply["active"], false);
        assert!(!state.exists());
    }

    #[test]
    fn load_errors_do_not_expose_the_discovery_tag() {
        use crate::run::Completed;

        struct EchoLoad {
            timeout: bool,
        }
        impl Runner for EchoLoad {
            fn run(&mut self, argv: &[&str]) -> Result<Completed, String> {
                match argv {
                    ["pactl", "list", "modules", "short"] => Ok(Completed::default()),
                    ["pactl", "load-module", PULSE_MODULE, argument] if self.timeout => {
                        Err(format!("timeout: {argument}"))
                    }
                    ["pactl", "load-module", PULSE_MODULE, argument] => Ok(Completed {
                        code: 1,
                        stderr: format!("rejected: {argument}"),
                        ..Completed::default()
                    }),
                    _ => panic!("unexpected command"),
                }
            }
        }

        let dir = Dir::new();
        let module = dir.0.join("module.so");
        std::fs::write(&module, b"").unwrap();
        let state = dir.0.join("state.json");
        let mut runner = EchoLoad { timeout: false };
        let (reply, code) = start("", "", &mut runner, &state, &module).unwrap();
        assert_eq!(code, 1);
        assert!(
            reply["error"] == "rejected: [session]",
            "pactl leaked the tag"
        );
        runner.timeout = true;
        let error = start("", "", &mut runner, &state, &module).unwrap_err();
        assert!(error == "timeout: [session]", "timeout leaked the tag");
    }

    /// The load can fail, or print something that is not an id: the reply
    /// says why, the exit status is pactl's (1 for a signal) and no session
    /// is remembered.
    #[test]
    fn a_failed_module_load_is_reported_and_leaves_no_session() {
        let dir = Dir::new();
        let module = dir.0.join("libpipewire-module-raop-discover.so");
        std::fs::write(&module, b"").unwrap();
        let state = dir.0.join("state.json");
        for (status, expected) in [(3, 3), (-9, 1)] {
            let mut runner = Script::new().ok("").fail(status, "Failure: nope\n").ok("");
            let (reply, code) = start("", "", &mut runner, &state, &module).unwrap();
            assert_eq!(
                (reply["error"].as_str(), code),
                (Some("Failure: nope"), expected)
            );
            assert!(
                !state.exists(),
                "pactl status {status}: a failed load left a session"
            );
        }
        let mut runner = Script::new().ok("").ok("not a number\n").ok("");
        let (reply, code) = start("", "", &mut runner, &state, &module).unwrap();
        assert_eq!(
            (reply["error"].as_str(), code),
            (Some("PipeWire returned an invalid AirPlay module id"), 1)
        );
        assert!(!state.exists());
    }

    #[test]
    fn rollback_reports_the_last_failure_and_removes_the_new_group() {
        let dir = Dir::new();
        let sinks =
            json!([{"index": 1, "name": "raop_sink.a"}, {"index": 2, "name": "raop_sink.b"}]);
        let mut runner = Script::new()
            .ok(&sinks.to_string())
            .ok("77")
            .ok("local")
            .fail(1, "first\n")
            .fail(1, "second\n")
            .error("third");
        let error = select(
            &["raop_sink.a".into(), "raop_sink.b".into()],
            "",
            &mut runner,
            &dir.0.join("s.json"),
        )
        .unwrap_err();
        assert_eq!(error, "third");
        assert_eq!(runner.calls[5], ["pactl", "list", "modules", "short"]);
    }

    /// A failure after the group module loaded unloads it again: once the
    /// select returns, nothing else knows its id.
    #[test]
    fn every_failure_after_the_group_loads_removes_the_group() {
        let group = "<new-group>";
        let sinks =
            json!([{"index": 1, "name": "raop_sink.a"}, {"index": 2, "name": "raop_sink.b"}]);
        // Loads the group, answers `after` in order, then lists the group for
        // its removal: the error and the calls.
        let select_with = |after: Script, path: &Path| {
            let mut runner = Script::new().ok(&sinks.to_string()).ok("77\n");
            runner.answers.extend(after.answers);
            let mut runner = runner
                .ok(&format!(
                    "77\tmodule-combine-sink\tsink_name={group} sinks=raop_sink.a\n"
                ))
                .ok("");
            let error = select(
                &["raop_sink.a".into(), "raop_sink.b".into()],
                "",
                &mut runner,
                path,
            )
            .unwrap_err();
            assert!(runner.answers.is_empty(), "unused answers");
            (error, runner.calls)
        };
        let routed = |after: Script| after.ok("local").ok("").ok(group).ok("[]");
        let back = |after: Script| after.ok("").ok("local").ok("[]");
        let set_local = ["pactl", "set-default-sink", "local"];
        let unloaded = [
            vec!["pactl", "list", "modules", "short"],
            vec!["pactl", "unload-module", "77"],
        ];

        // The previous output can't be read: nothing was routed yet.
        let dir = Dir::new();
        let path = dir.0.join("s.json");
        let (error, calls) = select_with(Script::new().fail(1, "no server\n"), &path);
        assert_eq!(error, "no server");
        assert_eq!(
            calls[2..],
            [
                vec!["pactl", "get-default-sink"],
                unloaded[0].clone(),
                unloaded[1].clone()
            ]
        );
        assert!(!path.exists());

        // The previous group can't be removed: apps go back, and the previous
        // group stays recorded.
        let dir = Dir::new();
        let path = dir.0.join("s.json");
        let old = json!({"groupModuleId": 40, "groupName": "foamy_airplay_group_7", "selectedNames": ["raop_sink.c", "raop_sink.d"]});
        std::fs::write(&path, old.to_string()).unwrap();
        let (error, calls) = select_with(back(routed(Script::new()).fail(1, "busy\n")), &path);
        assert_eq!(error, "busy");
        assert_eq!(calls[6], ["pactl", "list", "modules", "short"]);
        assert_eq!(calls[7], set_local);
        assert_eq!(calls[calls.len() - 2..], unloaded);
        assert_eq!(Value::Object(read_state(&path).unwrap()), old);

        // A read-only state directory prevents recording the intent. Refuse
        // before loading a module or moving any playing apps.
        let dir = Dir::new();
        let path = dir.0.join("s.json");
        std::fs::write(&path, old.to_string()).unwrap();
        std::fs::set_permissions(&dir.0, std::fs::Permissions::from_mode(0o500)).unwrap();
        let mut runner = Script::new().ok(&sinks.to_string());
        let error = select(
            &["raop_sink.a".into(), "raop_sink.b".into()],
            "",
            &mut runner,
            &path,
        )
        .unwrap_err();
        assert!(error.contains("Permission denied"), "{error}");
        assert_eq!(runner.calls.len(), 1);
        assert_eq!(Value::Object(read_state(&path).unwrap()), old);
    }

    /// Answers like `Script`. At the stream listing that ends routing (the
    /// last call before the save) it writes `replaced` into the state file
    /// and makes the directory read-only, and the next call makes it
    /// writable again: the save then fails with the file already replaced.
    struct ReplacedBeforeSave<'a> {
        script: Script,
        path: &'a Path,
        replaced: Option<Value>,
        reopen: bool,
    }

    impl Runner for ReplacedBeforeSave<'_> {
        fn run(&mut self, argv: &[&str]) -> Result<crate::run::Completed, String> {
            let dir = self.path.parent().unwrap();
            if std::mem::take(&mut self.reopen) {
                std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700)).unwrap();
            }
            if argv == ["pactl", "-f", "json", "list", "sink-inputs"]
                && let Some(replaced) = self.replaced.take()
            {
                std::fs::write(self.path, self.script.expand_group(&replaced.to_string())).unwrap();
                std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o500)).unwrap();
                self.reopen = true;
            }
            self.script.run(argv)
        }
    }

    /// When only syncing the directory fails, the save has already replaced
    /// the state file: it names the new group, which the rollback unloads,
    /// and no longer the previous one, which is still loaded. The kit makes
    /// that sync with raw system calls, so `ReplacedBeforeSave` leaves the
    /// same state another way.
    #[test]
    fn a_save_that_replaced_the_file_and_failed_keeps_the_previous_group_recorded() {
        let group = "<new-group>";
        let sinks =
            json!([{"index": 1, "name": "raop_sink.a"}, {"index": 2, "name": "raop_sink.b"}]);
        let old = json!({"groupModuleId": 40, "groupName": "foamy_airplay_group_7", "selectedNames": ["raop_sink.c", "raop_sink.d"]});
        let dir = Dir::new();
        let path = dir.0.join("s.json");
        std::fs::write(&path, old.to_string()).unwrap();
        let previous = "foamy_airplay_group_7";
        let script = Script::new()
            .ok(&sinks.to_string())
            .ok("77\n")
            .ok(previous)
            .ok("")
            .ok(group)
            .ok("[]")
            .ok("")
            .ok(previous)
            .ok("[]")
            .ok(&format!(
                "77\tmodule-combine-sink\tsink_name={group} sinks=raop_sink.a\n"
            ))
            .ok("");
        let mut runner = ReplacedBeforeSave {
            script,
            path: &path,
            replaced: Some(json!({
                "groupModuleId": 77,
                "groupName": group,
                "selectedNames": ["raop_sink.a", "raop_sink.b"],
            })),
            reopen: false,
        };
        let error = select(
            &["raop_sink.a".into(), "raop_sink.b".into()],
            "",
            &mut runner,
            &path,
        )
        .unwrap_err();
        assert!(error.contains("Permission denied"), "{error}");
        assert!(runner.script.answers.is_empty(), "unused answers");
        assert_eq!(
            runner.script.calls[6],
            ["pactl", "set-default-sink", previous]
        );
        assert_eq!(
            runner.script.calls.last().unwrap(),
            &["pactl", "unload-module", "77"]
        );
        assert_eq!(
            Value::Object(read_state(&path).unwrap()),
            old,
            "the file no longer records the previous group, which is still loaded"
        );
    }

    /// Answers like `Script` and keeps the state file as it was when the
    /// first module listing ran: the one that starts a group's removal.
    struct Watch<'a> {
        script: Script,
        path: &'a Path,
        at_listing: Option<State>,
    }

    impl Runner for Watch<'_> {
        fn run(&mut self, argv: &[&str]) -> Result<crate::run::Completed, String> {
            if argv == ["pactl", "list", "modules", "short"] && self.at_listing.is_none() {
                self.at_listing = Some(read_state(self.path).unwrap());
            }
            self.script.run(argv)
        }
    }

    /// The helper can be stopped while it removes the previous group (the
    /// shell exits or reloads). Until that group is unloaded, the state file
    /// still records it, with the speakers it plays to.
    #[test]
    fn the_previous_group_stays_recorded_until_it_is_removed() {
        let sinks = json!([{"index": 1, "name": "raop_sink.a"}, {"index": 3, "name": "local"}]);
        let old = json!({
            "groupModuleId": 40,
            "groupName": "foamy_airplay_group_7",
            "selectedNames": ["raop_sink.a", "raop_sink.b"],
        });
        for (names, local, target) in [
            (vec!["raop_sink.a".to_string()], "", "raop_sink.a"),
            (vec![], "local", "local"),
        ] {
            let dir = Dir::new();
            let path = dir.0.join("s.json");
            std::fs::write(&path, old.to_string()).unwrap();
            let script = Script::new()
                .ok(&sinks.to_string())
                .ok("foamy_airplay_group_7")
                .ok("")
                .ok(target)
                .ok("[]")
                .ok("40\tmodule-combine-sink\tsink_name=foamy_airplay_group_7 sinks=raop_sink.a\n")
                .ok("");
            let mut runner = Watch {
                script,
                path: &path,
                at_listing: None,
            };
            let (reply, code) = select(&names, local, &mut runner, &path).unwrap();
            assert_eq!((code, reply["target"].as_str()), (0, Some(target)));
            assert!(runner.script.answers.is_empty(), "{target}: unused answers");
            assert_eq!(runner.script.calls[6], ["pactl", "unload-module", "40"]);
            assert_eq!(
                runner.at_listing.map(Value::Object),
                Some(old.clone()),
                "{target}: the previous group was not recorded during its removal"
            );
            let saved = read_state(&path).unwrap();
            assert_eq!(saved.get("groupModuleId"), None, "{target}");
            assert_eq!(saved["selectedNames"], json!(names), "{target}");
        }
    }

    /// The module listing is pactl's output and its ids go into pactl's
    /// argv: only a combine sink of ours with a module index pactl can
    /// print is unloaded, and never the recorded group.
    #[test]
    fn cleanup_unloads_only_recorded_inactive_groups_with_matching_ids() {
        let state = json!({"groupModuleId": 40, "groupName": "foamy_airplay_group_7", "selectedNames": ["raop_sink.c", "raop_sink.d"]})
            .as_object()
            .cloned()
            .unwrap();
        let listing = [
            "40\tmodule-combine-sink\tsink_name=foamy_airplay_group_7 sinks=raop_sink.a",
            "41\tmodule-combine-sink\tsink_name=foamy_airplay_group_9 sinks=raop_sink.b",
            "42\tmodule-combine-sink\tsink_name=someone_else sinks=raop_sink.c",
            "43\tmodule-null-sink\tsink_name=foamy_airplay_group_3",
            "44\tmodule-raop-discover\t",
            "-5\tmodule-combine-sink\tsink_name=foamy_airplay_group_4",
            "4294967296\tmodule-combine-sink\tsink_name=foamy_airplay_group_5",
            "x\tmodule-combine-sink\tsink_name=foamy_airplay_group_6",
            "4294967295\tmodule-combine-sink\tsink_name=foamy_airplay_group_8",
        ]
        .join("\n");
        let mut runner = Script::new().ok(&listing).ok("").ok("");
        let dir = Dir::new();
        let path = dir.0.join("state");
        write_groups(
            &path,
            &Groups::from([
                ("foamy_airplay_group_7".into(), Some(40)),
                ("foamy_airplay_group_9".into(), Some(41)),
                ("foamy_airplay_group_8".into(), Some(u32::MAX)),
            ]),
        )
        .unwrap();
        clean_groups(&state, &path, &mut runner).unwrap();
        assert_eq!(
            runner.calls[1..],
            [
                ["pactl", "unload-module", "41"],
                ["pactl", "unload-module", "4294967295"]
            ]
        );
    }

    #[test]
    fn group_members_with_argument_separators_are_refused_before_loading() {
        // A speaker host name with a space or a non-ASCII letter (Avahi escapes
        // them as \032 and \195\184), and names a config rule could set.
        for odd in [
            "raop_sink.Living\\032Room.local.192.0.2.7.7000",
            "raop_sink.Stue-h\\195\\184yttaler.local.192.0.2.8.7000",
            "raop_sink.a b",
            "raop_sink.a,raop_sink.c",
            "raop_sink.a\"",
            "raop_sink.a'",
            "raop_sink.a\tb",
        ] {
            let dir = Dir::new();
            let sinks = json!([{"index": 1, "name": "raop_sink.a"}, {"index": 2, "name": odd}]);
            let mut runner = Script::new().ok(&sinks.to_string());
            let (reply, code) = select(
                &["raop_sink.a".into(), odd.into()],
                "",
                &mut runner,
                &dir.0.join("s.json"),
            )
            .unwrap();
            assert_eq!(code, 1, "{odd}");
            assert_eq!(
                reply["error"], "An AirPlay speaker's name can't be used in a group.",
                "{odd}"
            );
            // Only the sink listing ran: no module was loaded, nothing rerouted.
            assert_eq!(runner.calls.len(), 1, "{odd}");
            assert!(!dir.0.join("s.json").exists(), "{odd}");
        }
        // Discovered names as PipeWire builds them, IPv6 and link-local too.
        for name in [
            "raop_sink.Kitchen.local.192.0.2.9.7000",
            "raop_sink.Bedroom-2.local.fe80::1%3.7000",
        ] {
            assert!(group_member_name_ok(name), "{name}");
        }
    }
}
