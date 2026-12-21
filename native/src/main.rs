//! `foamy-audio-helper`: Foamy Audio's native helper, one binary with three
//! tools. `airplay` and `microphone-peak` replace `airplay_bridge.py` and
//! `microphone_peak.py` with the same contracts:
//!
//! ```text
//! foamy-audio-helper airplay start [--restore-id ID] [--restore-name NAME]
//! foamy-audio-helper airplay stop [--restore-id ID] [--restore-name NAME] [--skip-restore]
//! foamy-audio-helper airplay stop --follow-default
//! foamy-audio-helper airplay status
//! foamy-audio-helper airplay select [NAME…] [--local-name NAME]
//! foamy-audio-helper airplay select --follow-default
//! foamy-audio-helper firewall-help [--peer ADDRESS]… | --forget --revision REVISION
//! foamy-audio-helper microphone-peak TARGET CHANNELS [--passive]
//! ```
//!
//! Options take `--name value` or `--name=value`, may repeat (the last
//! wins; `--peer` collects), `--` ends them and `-h`/`--help` in an option's
//! place (or the command's, for `airplay`) prints usage (exit 0); in an
//! option's place only when the other arguments parse, else it is the usage
//! error below. As an option's value or after `--` it is a value like any
//! other. Anything else
//! that starts with `-`, a missing or extra argument
//! or a non-UTF-8 argument is a usage error, exit 2: `airplay` and
//! `firewall-help` then still print their JSON error reply (see below), `microphone-peak` prints
//! usage on stderr. (Python's argparse printed usage on stderr and nothing on
//! stdout, and accepted abbreviated option names.) An unknown tool prints
//! usage on stderr, exit 2.
//!
//! Every child runs with a deadline (`child::Bounded`: its own process
//! group, killed with it on the deadline, `PR_SET_PDEATHSIG`, standard input
//! `/dev/null`, at most 4 MiB per output stream) and the same argv as the
//! Python helpers; PATH lookup for every tool.
//!
//! # `airplay`: PipeWire AirPlay (RAOP) discovery and routing
//!
//! One compact JSON line on stdout for every outcome. Children: `pactl` and
//! `avahi-browse`, 12 s each, with the caller's environment.
//!
//! Commands run one at a time, also across helpers of different shells:
//! each holds an exclusive `flock` on
//! `${XDG_RUNTIME_DIR:-/run/user/<uid>}/foamy-audio-airplay.lock` (created
//! with mode 0600; a symlink, a non-regular file or another user's file is
//! an error) from before it reads the state until it is done. The next one
//! waits for it at most 30 s, then fails with `"AirPlay helper failed:
//! another AirPlay command did not finish within 30 seconds"` exit 1.
//!
//! - `start`: `pactl list modules short`; a line whose second field is
//!   `module-raop-discover` or `libpipewire-module-raop-discover` and whose
//!   first is an integer is a discovery module. The remembered `moduleId` if
//!   listed, else the first listed, else, when
//!   `/usr/lib/pipewire-0.3/libpipewire-module-raop-discover.so` is a file,
//!   `pactl load-module module-raop-discover foamy.session=<tag>` (its
//!   stdout is the id). Before loading, save a random 128-bit `moduleTag`
//!   in the session so an interrupted load can be found by its argument.
//!   Once known, the id must also match. Replies omit the tag.
//!   Save the session with no peers before the scan so a later `stop` can
//!   clean up after a failed or interrupted scan. A scan failure replies
//!   `{"ok":false,"active":true,"error":…}` exit 1, so the
//!   panel can end the session when its popup closes. Then
//!   `avahi-browse -rtp _raop._tcp` (a nonzero exit is no peers). The state
//!   becomes `{moduleId, restoreId, restoreName,
//!   peers}` plus the remembered `groupModuleId`, `groupName` and
//!   `selectedNames`; the reply is `{"ok":true,"error":"",…state}`.
//!   `restoreId`/`restoreName`: the argument, else the remembered value,
//!   else `""`.
//!   Errors: module listing failed → `{"ok":false,"error":<last line of
//!   stderr, else stdout, else "Could not inspect PipeWire modules">}` exit
//!   1; module file missing → `"AirPlay support is not installed
//!   (pipewire-zeroconf)"` exit 2; load failed → its last output line (else
//!   `"Could not start AirPlay discovery"`), exit = pactl's status (1 if
//!   that is 0, 126 or 127 or a signal); a non-integer id → `"PipeWire
//!   returned an invalid AirPlay module id"` exit 1.
//! - Peers from `avahi-browse -p` lines `=;if;proto;name;type;domain;host;
//!   address;port;txt` (split at the first nine `;`): `\ddd` escapes decoded
//!   as bytes, then UTF-8 (invalid bytes replaced); port 1–65535 (Python
//!   `int()` syntax) or the record is skipped; `name` after the first `@`;
//!   `vendor` `"Sonos"` for a `sonos-` host; `model` the TXT `am`. One peer
//!   per lowercased service name, the IPv4 record preferred, first-seen order:
//!   `{name, hostname, address, port, vendor, model}`.
//! - `stop`: route to `--restore-name` or the remembered `restoreName`
//!   (see routing). With `--skip-restore` leave routing alone. With
//!   `--follow-default` move apps to the current local output without
//!   setting the default. Both modes recheck the output under the lock.
//!   If the default is AirPlay or unknown, keep the session and include
//!   `"active":true` in the success reply. Otherwise remove our group, then
//!   the pending groups (both below). Unload only a freshly listed discovery
//!   module matching our tag and any recorded id, then clear the state.
//!   A legacy `owned` flag cannot prove ownership and is dropped.
//!   Reply `{"ok", "error", "restoreName"}`, exit 0 on success.
//! - `status`: `{"ok":true,"active":<session module is listed>,
//!   "error":"",…state}`; a remembered session that is not active is
//!   removed (state file deleted). Listing failed: `{"ok":false,
//!   "active":false,"error":…}` exit 1.
//! - `select --follow-default` follows an external switch while the panel
//!   is open. Like `stop --follow-default`, it moves app streams to
//!   `@DEFAULT_SINK@` and checks the default again after the moves. It
//!   remembers a confirmed local output and releases the old group, keeping
//!   discovery. If AirPlay is selected or the output is unknown, it returns
//!   the saved selection without changing the session or the system default.
//! - `select NAME…` routes to one `raop_sink.*` speaker, or to a new
//!   `pactl load-module module-combine-sink sink_name=foamy_airplay_group_<random decimal>
//!   sinks=<a,b,…> latency_compensate=true
//!   sink_properties=device.description="AirPlay group"` for several;
//!   `select --local-name NAME` routes to a local sink (not `raop_sink.*`
//!   or `foamy_airplay_group_*`) and remembers it as `restoreName`/`restoreId`;
//!   no names and no local name routes to the remembered `restoreName`.
//!   Names are deduplicated in order. Checks against `pactl -f json list
//!   sinks` before anything changes: both kinds → "Choose a local output or
//!   AirPlay speakers, not both."; local missing → "The local output is no
//!   longer available."; a speaker missing → "An AirPlay speaker is no
//!   longer available. Reopen the panel."; no target → "No local output is
//!   available" (all exit 1, state untouched). Then `pactl get-default-sink`
//!   (the previous output), route; on failure route back to the previous
//!   output, remove the new group and report the failure (as in Python, a
//!   failing rollback's error, then a failing cleanup's, replaces it; any
//!   failure rolls back, where Python skipped it for malformed pactl JSON);
//!   on success save `groupModuleId`/`groupName` (or drop them) and
//!   `selectedNames`, then remove the previous group (without a new group,
//!   remove it first, so the state records it until it is unloaded), then
//!   the pending groups (below). Reply
//!   `{"ok":true,"error":"","selectedNames","target"}`.
//!   Once its id is read, a new group is not left behind: when reading the
//!   previous output, saving the state or removing the previous group fails,
//!   it is removed again the same way (routing back first once routing
//!   began; this cleanup can fail too, then the group stays loaded in the
//!   ownership record until the next select or stop). When removing the previous
//!   group fails, or a failed save still replaced the file (only syncing its
//!   directory failed), the previous state is written back so that group
//!   stays recorded (a failing write's error then replaces the reply's).
//!   Without a new group, a failed save or removal leaves the new route in
//!   place, and so does a failed removal of the pending groups after any
//!   switch: `{"ok":false,"error":"Output changed, but the AirPlay session
//!   could not be saved."` (the save) or `"Output changed, but an earlier
//!   AirPlay group could not be removed."` (a removal), `"details":<the
//!   failure>,"selectedNames","target"}` (the switch that stays) exit 1.
//! - Routing to a sink: `pactl set-default-sink <sink>`, then up to 20 times
//!   `pactl get-default-sink` 100 ms apart until it answers the sink (else
//!   "The selected output did not become the default"), then `pactl -f
//!   json list sink-inputs` and `pactl move-sink-input <index> <sink>` for
//!   each stream with a truthy `application.name` other than `EasyEffects`.
//! - Removing a group: only when `groupModuleId` is an integer and `pactl
//!   list modules short` shows it as `module-combine-sink` with
//!   `sink_name=<groupName>` in its arguments: `pactl unload-module <id>`.
//! - Before loading a combine sink, the helper records its random 128-bit
//!   name in the session's sibling `.groups` file (and the previous group
//!   from an older session). When it gets the module id, it records that too.
//!   Cleanup lists current combine modules and unloads only exact recorded
//!   names with matching ids when known. An interrupted load can therefore
//!   be recovered even if pactl never returned its id.
//! - Any other failure (a tool missing, a timeout, a pactl error inside a
//!   step, malformed pactl JSON, a state write): `{"ok":false,"error":
//!   "AirPlay helper failed: <detail>"}` exit 1. A pactl failure's detail is
//!   its last stderr (else stdout) line, else `"pactl failed"`.
//!
//! State: `$FOAMY_AUDIO_AIRPLAY_STATE` (test override; empty = unset), else
//! `${XDG_RUNTIME_DIR:-/run/user/<uid>}/foamy-audio-airplay.json`, a JSON
//! object. Only a missing record starts empty. An unreadable, unsafe, invalid
//! or oversized record fails the action before any audio command. Writes also
//! enforce the 1 MiB limit. A scan accepts up to 256 distinct receivers.
//! Written atomically (`fs::write_atomic`, mode 0600), missing parents
//! created.
//!
//! # `firewall-help`: the UFW commands for UDP 6001–6002, as text
//!
//! Computes text only. It never runs `ufw`, `sudo` or `pkexec`, never reads
//! the firewall and needs no privileges. Its one child is `ip` (PATH lookup,
//! `LC_ALL=C`, 10 s each, 25 s for the whole run; the caller wraps the tool
//! in `timeout 30s`). One compact JSON line on stdout for every outcome.
//!
//! - `firewall-help [--peer ADDRESS]…`: `--peer` values are deduplicated,
//!   then each must be an IP address (no zone ID) and is used in its
//!   canonical form; at most 256. Reply `{"state","details","commands",
//!   "record"}`. `commands` holds one `{"interface","network","command"}`
//!   per distinct scope of the peers (below), in first-seen order, with
//!   `command` the text `sudo ufw allow in on <if> proto udp from <net> to
//!   any port 6001:6002 comment '<comment>'`. `state` is `ok`, `nopeers` (no
//!   `--peer`; no commands) or `error` (no commands; `details` says why, in
//!   English, for the log). `record` is `{"state","path","details",
//!   "revision","commands"}` for the rules earlier versions added (the
//!   record below): `rules` with one `{"interface","network","command"}` per
//!   recorded rule, `command` the text `sudo ufw delete allow in on <if>
//!   proto udp from <net> to any port 6001:6002 comment '<comment>'`;
//!   `none` (no record, or one without rules); `invalid` (unreadable,
//!   unsafe, oversized, more than 256 rules or not a record; `details` says
//!   why). `revision` names the content of a record that was read (length
//!   and FNV-1a hash of its bytes, `[0-9a-f-]{1,40}`), else it is `""`. Exit
//!   1 when `state` is `error` or the record is `invalid`, else 0; both
//!   parts are always present, so one failing does not hide the other, and
//!   an invalid record changes no command of the speakers.
//! - `firewall-help --forget --revision REVISION`: deletes the record after
//!   the user removed the recorded rules, and only the record the user was
//!   shown. It takes the lock the earlier versions wrote the record under
//!   (an exclusive `flock` on `<record>.lock`, an empty regular file of this
//!   user, created when missing and never removed), waiting at most 10 s.
//!   It captures the directory entry in a private directory with a
//!   no-replace rename. A Linux read lease excludes existing writers while
//!   the helper checks the captured inode and exact bytes and removes it:
//!   `{"state":"forgotten","details":""}`. A different revision or inode:
//!   `"changed"`. No public or retained entry: `"none"`. All three exit 0.
//!   Lock timeout: `{"state":"busy","details":…}`, exit 1. Read, capture,
//!   lease or removal failure: `{"state":"error","details":…}`, exit 1.
//!   Restoration never overwrites a new public entry. If restoration fails,
//!   details names the retained entry under `.firewall-forget/`.
//!   A later Forget preserves this entry. If there is no public record, help
//!   reports the retained path as `invalid` for manual recovery. A new
//!   valid list still shows its commands, with the retained path in
//!   `record.details`. `--peer` with `--forget`, `--forget` without exactly one
//!   well-formed `--revision`, and `--revision` without `--forget` are usage
//!   errors.
//! - Scope of a peer: `ip -j route get <peer>`; the whole `dev` must match
//!   `[A-Za-z0-9_.-]{1,15}` and be no word of UFW's rule grammar (`in`,
//!   `out`, `proto`, `from`, `to`, `port`, `app`, `comment`, `log`,
//!   `log-all`), else "No local interface reaches <peer>."; a name with an
//!   `@` is not cut. With a `gateway` or a `via` (a next hop of the other
//!   address family), the peer's own /32 or /128. Without, `ip -j -4|-6 addr
//!   show dev <if>`, of it the entries whose `ifname` is that interface, and
//!   the most specific local network (longest prefix) that contains the
//!   peer. A point-to-point address (it has the other end as `address`) is
//!   no local network, and a /0 is never used; without a network the
//!   peer's own /32 or /128. A failing `ip`: its stderr (else stdout)
//!   stripped, at most 2000 characters, else "ip failed".
//! - The interface, the network and the comment are the only variable
//!   parts of a command. A user pastes the command into a shell, so the
//!   interface is the validated name and the network is the canonical form
//!   of a parsed network (hex digits, `.`, `:`, `/`); nothing else from `ip`
//!   or the record reaches the text. The comment is `Foamy Audio AirPlay`,
//!   or `Foamy Audio AirPlay uid <uid>` with this process's numeric user id.
//!   A delete command has the comment of its recorded rule (below). An
//!   allow command has `Foamy Audio AirPlay`, except for a scope that a
//!   recorded rule covers (same interface and network): then it has that
//!   rule's comment (of the first such rule). UFW changes the comment of an
//!   existing rule when an `allow` differs only there, and the recorded
//!   delete command would no longer match.
//! - A `--peer` that is no address, or more than 256 of them:
//!   `{"state":"error","details":…}` exit 1. A usage error: the same reply
//!   with the usage text in `details`, exit 2.
//!
//! Record: `${XDG_STATE_HOME:-$HOME/.local/state}/foamy-audio/firewall.json`
//! (an empty `XDG_STATE_HOME` counts as unset),
//! `{"rules":[{"interface","network","userTagged":true}]}`, written by the
//! earlier versions that added UFW rules themselves; this version only reads
//! or deletes it. A rule with `userTagged` has the comment `Foamy Audio AirPlay
//! uid <uid>`, one without has `Foamy Audio AirPlay`. The file must be a
//! regular file (never a symlink) owned by this user, writable by nobody
//! else and at most 1 MiB, with at most 256 rules and a valid interface and
//! a network without host bits in every rule. A key that the earlier
//! versions never wrote (next to `rules`, or in a rule), or a key that is
//! there twice, makes the record invalid: Forget would delete content that
//! was never shown. For more than 256 rules `details` is "The record has
//! more than 256 rules, too many to show. Open the file to see them:
//! <path>".
//!
//! # `microphone-peak`: levels only, samples stay in memory
//!
//! `CHANNELS` is 1–64 comma-separated positions (`MONO FL FR FC LFE RL RR SL
//! SR RC FLC FRC TC TFL TFC TFR TRL TRC TRR AUX0`…`AUX63`), else stderr
//! "Microphone level unavailable: unsupported microphone channel map" (exit
//! 1). Runs `pw-record --raw --format f32 --rate <16000, or 8000 above 8
//! channels> --channels <n> --channel-map "[ <positions> ]" --target <TARGET>
//! --properties "media.category=Monitor stream.monitor=true[ node.passive=true]"
//! -` (stdin `/dev/null`, stderr passed through, `PR_SET_PDEATHSIG`) and
//! prints the peak of every 50 ms block (`rate/20 × channels` float32
//! samples) as `%.6f` lines: `min(1, cbrt(max(|sample|)))`. Samples are only
//! ever held in memory. Waits 250 ms at a time: an exited capture ends the
//! meter ("microphone capture exited"); `--passive` prints `0.000000` and
//! drops a partial block on every idle wait; otherwise 5 s without samples
//! ends it ("microphone capture timed out"). End of stream: "microphone
//! capture ended"; a NaN or infinite sample: "invalid microphone sample".
//! Failures print "Microphone level unavailable: <detail>" on stderr (exit
//! 1). SIGTERM or SIGINT ends it with exit 0. In every case the capture gets
//! SIGTERM, 1 s, then SIGKILL, and is reaped.
//!
//! A helper bug exits 101 (with the tool's JSON error reply for `airplay`
//! and `firewall-help`), never 126 or 127.

mod airplay;
mod firewall;
mod mic;
mod py;
mod run;

use std::ffi::OsString;
use std::process::ExitCode;

const USAGE: &str = "usage: foamy-audio-helper airplay|firewall-help|microphone-peak …";

// These files authorize cleanup of external resources. Check the descriptor
// that supplies the bytes, so a path swap cannot bypass the ownership check.
fn open_owned_record(path: &std::path::Path) -> std::io::Result<std::fs::File> {
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};

    let file = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_NOCTTY)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file()
        || meta.uid() != rustix::process::geteuid().as_raw()
        || meta.mode() & 0o022 != 0
    {
        return Err(std::io::Error::new(
            std::io::ErrorKind::PermissionDenied,
            "expected a regular file owned by this user and writable only by its owner",
        ));
    }
    Ok(file)
}

fn read_owned_record(path: &std::path::Path, limit: u64) -> std::io::Result<Vec<u8>> {
    foamy_helper::io::read_limited(open_owned_record(path)?, limit)
}

fn main() -> ExitCode {
    foamy_helper::process::exit_on_panic(101);
    let mut args: Vec<OsString> = std::env::args_os().skip(1).collect();
    let tool = if args.is_empty() {
        None
    } else {
        Some(args.remove(0))
    };
    match tool.as_ref().and_then(|tool| tool.to_str()) {
        Some("airplay") => airplay::main(args),
        Some("firewall-help") => firewall::main(args),
        Some("microphone-peak") => mic::main(args),
        _ => {
            eprintln!("{USAGE}");
            ExitCode::from(2)
        }
    }
}

#[cfg(test)]
mod tests {
    use std::io;
    use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU32, Ordering};

    pub struct Dir(pub PathBuf);

    impl Dir {
        fn create(path: PathBuf) -> io::Result<Self> {
            std::fs::DirBuilder::new().mode(0o700).create(&path)?;
            Ok(Self(path))
        }

        pub fn new() -> Self {
            static COUNT: AtomicU32 = AtomicU32::new(0);
            let path = std::env::temp_dir().join(format!(
                "foamy-audio-test-{}-{}",
                std::process::id(),
                COUNT.fetch_add(1, Ordering::Relaxed)
            ));
            Self::create(path).unwrap()
        }
    }

    impl Drop for Dir {
        fn drop(&mut self) {
            // A state-write test may have made the directory read-only.
            let _ = std::fs::set_permissions(&self.0, std::fs::Permissions::from_mode(0o700));
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn a_colliding_fixture_preserves_existing_files() {
        let dir = Dir::new();
        let marker = dir.0.join("existing");
        std::fs::write(&marker, "keep").unwrap();
        assert!(Dir::create(dir.0.clone()).is_err());
        assert!(marker.exists());
    }
}
