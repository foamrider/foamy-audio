#!/usr/bin/env python3
"""Load Foamy Audio offscreen on the selected Omarchy shell
with the foamy-kit harness: isolated HOME/XDG/runtime dirs, no Wayland or
Hyprland, and no access to desktop audio. Checks tests/qml/Runtime.qml plus
the leader's IPC handler (`settings`, `close`, `status` through `qs ipc call`)
once the scene logged FOAMY READY.

The audio tools the plugin and the host shell run (pactl, avahi-browse,
pw-record, pw-link, wpctl and the omarchy-audio-* scripts) are logging fakes
that fail like an unreachable server. The harness isolates the rest: no
Omarchy bin directory or $APPDIR on PATH or LD_LIBRARY_PATH, every other
omarchy command a logging stub (the test fails if one ran), PULSE_SERVER and
PIPEWIRE_REMOTE at dead sockets. The live source availability case points
PIPEWIRE_REMOTE at a private daemon with two synthetic microphones.

FOAMY_KIT (default ~/GitHub/Personal/foamy-kit) provides the harness.
The kit selects the configured test shell or the installed Omarchy release."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

PLUGIN = Path(__file__).resolve().parents[1]
KIT = Path(os.environ.get("FOAMY_KIT", Path.home() / "GitHub/Personal/foamy-kit"))
if not (KIT / "preview/harness.py").exists():
    print(f"SKIP: foamy-kit harness not found at {KIT} (set FOAMY_KIT)")
    raise SystemExit(0)
sys.path.insert(0, str(KIT / "preview"))
# `python3 -I` leaves this script's directory off sys.path.
sys.path.insert(0, str(PLUGIN / "tests"))
import harness  # noqa: E402
import hostenv  # noqa: E402
from blackbox import ELEVATION


# Fails like pactl and friends without a server; the AirPlay helper reports
# the last stderr line, which Runtime.qml checks (FAKE_ERROR).
FAKE_ERROR = "fake audio tool: no server in tests"
# Each fake also notes its parent process (parents.log): the host scripts
# behind pactl must run under `timeout`, so a wedged pipewire-pulse cannot
# hold them forever.
NOTE_PARENT = 'read -r _ _ _ _ pgid _ < "/proc/$$/stat"; read -r parent < "/proc/$pgid/comm"; printf \'%s %s\\n\' "${0##*/}" "$parent" >> "$FOAMY_OUT/parents.log"'
FAKE = f"""#!/bin/sh
printf '%s\\n' "${{0##*/}} $*" >> "$FOAMY_OUT/calls.log"
{NOTE_PARENT}
echo "{FAKE_ERROR}" >&2
exit 1
"""
# Answers alsa_output.fake.<n> for its n-th run, after 2 s: Runtime.qml asks
# again while the first run is still going, so the first answer is stale.
OUTPUT_SINK = f"""#!/bin/sh
printf '%s\\n' "${{0##*/}} $*" >> "$FOAMY_OUT/calls.log"
{NOTE_PARENT}
n=$(grep -c '^omarchy-audio-output-sink' "$FOAMY_OUT/calls.log")
sleep 2
echo "alsa_output.fake.$n"
"""
DEADLINED = ("omarchy-audio-output-sink", "omarchy-audio-sink-availability")
FAKES = (
    "pactl",
    "avahi-browse",
    "pw-record",
    "pw-link",
    "wpctl",
    "omarchy-audio-output-sink",
    "omarchy-audio-sink-availability",
    "omarchy-audio-tuning",
    "omarchy-audio-output-set-default",
    "omarchy-audio-input-set-default",
)
# The plugin must never run a command that elevates or changes the firewall:
# each of these names is a fake that only logs its call, and a run fails if
# one was called (elevated()).
ELEVATION_FAKE = """#!/bin/sh
printf '%s\\n' "${0##*/} $*" >> "$FOAMY_OUT/elevation.log"
exit 1
"""
# Copy sends the text to wl-copy on standard input. The fake keeps each copy
# as one line of copies.log, so no test touches the real clipboard.
WL_COPY = """#!/bin/sh
if [ "$#" -ne 0 ]; then echo "arguments: $*" >> "$FOAMY_OUT/copies.log"; exit 1; fi
text=$(cat)
printf '%s\\n' "$text" >> "$FOAMY_OUT/copies.log"
"""


def fakebin(**more):
    """The fake commands of a run: the audio tools, the elevation traps and wl-copy."""
    return {name: FAKE for name in FAKES} | {name: ELEVATION_FAKE for name in ELEVATION} | {"wl-copy": WL_COPY} | more


def elevated(run, copies=()):
    """Failures for a run that called an elevation command, or copied anything but `copies`."""
    failures = []
    calls = lines(run.out / "elevation.log")
    if calls:
        failures.append(f"FOAMY FAIL an elevation or firewall command ran: {calls}")
    if lines(run.out / "copies.log") != list(copies):
        failures.append(f"FOAMY FAIL copies to the clipboard: {lines(run.out / 'copies.log')}, expected {list(copies)}")
    return failures


def ipc(run, call):
    """`qs ipc call foamy.audio <call>` on the run's one instance; its stdout, or None."""
    by_id = Path(run.env["XDG_RUNTIME_DIR"]) / "quickshell/by-id"
    ids = [p.name for p in by_id.iterdir()] if by_id.is_dir() else []
    if not ids:
        print("    no quickshell instance to call")
        return None
    result = subprocess.run(
        ["qs", "ipc", "-i", ids[0], "call", "foamy.audio", call],
        env=run.env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        print(f"    qs ipc {call} failed: " + result.stderr.strip()[-300:])
        return None
    return result.stdout.strip()


def ipc_status_until(run, **wanted):
    """The leader's `status` once it shows the wanted values (at most 10 s), or the last one seen."""
    seen = {}

    def matches():
        reply = ipc(run, "status")
        try:
            seen["status"] = json.loads(reply) if reply else None
        except ValueError:
            seen["status"] = None
        status = seen["status"]
        return status is not None and all(status.get(key) == value for key, value in wanted.items())

    harness.wait_for(matches, 10, interval=0.2)
    return seen.get("status")


def ipc_flow(r, failures):
    """Settings opens the popup from closed on the Settings page; close resets it."""
    opened = ipc(r, "settings") is not None and ipc_status_until(r, open=True, settings=True, leader=True)
    if not (opened and opened.get("open") and opened.get("settings") and opened.get("leader")):
        failures.append(f"FOAMY FAIL ipc settings: status from the leader {opened}")
    closed = ipc(r, "close") is not None and ipc_status_until(r, open=False, settings=False)
    if not (closed and closed.get("open") is False and closed.get("settings") is False):
        failures.append(f"FOAMY FAIL ipc close: status {closed}")


def lines(path):
    return path.read_text().splitlines() if path.exists() else []


def run(host, lang):
    shell = (PLUGIN / "tests/qml/Runtime.qml").read_text()
    # The prefix names the run's temp dir. qs's IPC socket is not under it: the
    # harness keeps the runtime dir and bus sockets in its own short directory
    # (Run.sockets), so a long TMPDIR can't push them past 107 bytes.
    fakes = fakebin(**{"omarchy-audio-output-sink": OUTPUT_SINK})
    r = harness.Run(host, shell, plugin=PLUGIN, language=lang, prefix=f"fa-rt-{lang}-", fakebin=fakes)
    # The harness drops Omarchy's bin dirs and $APPDIR, stubs every other
    # omarchy command and points PULSE_SERVER/PIPEWIRE_REMOTE at dead sockets.
    r.env.update(FOAMY_LANG=lang, FOAMY_FAKE_ERROR=FAKE_ERROR)
    failures = []
    r.start()
    try:
        ready = r.wait_for_log("FOAMY READY", 60)
        # The runs the scene saw: it logs the volume sink just before READY,
        # and the IPC calls below may start more.
        sink_runs = sum(line.startswith("omarchy-audio-output-sink") for line in lines(r.out / "calls.log"))
        if ready:
            ipc_flow(r, failures)
        else:
            failures.append("FOAMY FAIL no FOAMY READY before the IPC calls")
    finally:
        r.stop()
    log = r.log
    result = next(
        (line.split("FOAMY RESULT ", 1)[1] for line in log.splitlines() if "FOAMY RESULT" in line), "no result"
    )
    failures += r.failures() + elevated(r)
    calls = lines(r.out / "calls.log")
    # The AirPlay helper ran pactl, and it was the fake.
    if "pactl list modules short" not in calls:
        failures.append(f"FOAMY FAIL the fake pactl never ran: {calls}")
    # A resolve asked for during a run reruns the script; the last answer wins.
    sink = next(
        (line.split("FOAMY VOLUME SINK ", 1)[1] for line in log.splitlines() if "FOAMY VOLUME SINK" in line), ""
    )
    if sink_runs < 2 or sink != f"alsa_output.fake.{sink_runs}":
        failures.append(f"FOAMY FAIL volume sink {sink!r} after {sink_runs} runs of omarchy-audio-output-sink")
    parents = [line.split(" ", 1) for line in lines(r.out / "parents.log")]
    for name in DEADLINED:
        seen = [parent for tool, parent in parents if tool == name]
        if not seen or any(parent != "timeout" for parent in seen):
            failures.append(f"FOAMY FAIL {name} must run under timeout: parents {seen}")
    # Every host command the plugin runs has a fake; nothing reached a stub.
    if r.host_commands():
        failures.append(f"FOAMY FAIL host commands ran without a fake: {r.host_commands()}")
    ok = "FOAMY DONE" in log and not failures
    print(f"{'PASS' if ok else 'FAIL'} runtime {r.host_name} {lang}: {result}; ipc from the leader")
    if not ok:
        print("\n".join("    " + line for line in (failures or log.splitlines()[-40:])))
    else:
        r.cleanup()
    return ok


# The helper as a fake: `status` reports a session a crashed shell left
# active, `stop` succeeds; every call is logged.
LEFTOVER_HELPER = """#!/bin/sh
printf '%s\\n' "$*" >> "$FOAMY_OUT/helper.log"
case "$1 $2" in
  "airplay status") echo '{"ok":true,"active":true,"error":"","peers":[],"selectedNames":[]}' ;;
  "airplay stop") echo '{"ok":true,"error":""}' ;;
  *) echo '{"ok":false,"error":"fake helper: unexpected call"}'; exit 1 ;;
esac
"""


def run_leftover():
    """Discovery a crashed shell left running stops only under a local output."""
    r = harness.Run(
        harness.test_host(),
        (PLUGIN / "tests/qml/Leftover.qml").read_text(),
        plugin=None,
        prefix="fa-lo-",
        fakebin=fakebin(),
    )
    plugin = hostenv.fake_helper_plugin(PLUGIN, r.base / "plugin-copy", "foamy-audio-helper", LEFTOVER_HELPER)
    (r.root / "plugin").symlink_to(plugin, target_is_directory=True)
    r.env.update(FOAMY_FAKE_ERROR=FAKE_ERROR)
    r.run(60)
    calls_log = r.out / "helper.log"
    calls = calls_log.read_text().splitlines() if calls_log.exists() else []
    failures = r.failures() + elevated(r)
    if calls != [
        "airplay status",
        "airplay stop --skip-restore",
        "airplay stop --follow-default",
        "airplay status",
        "airplay stop --skip-restore",
    ]:
        failures.append(f"FOAMY FAIL helper calls: {calls}")
    if r.host_commands():
        failures.append(f"FOAMY FAIL host commands ran without a fake: {r.host_commands()}")
    result = next(
        (line.split("FOAMY RESULT ", 1)[1] for line in r.log.splitlines() if "FOAMY RESULT" in line), "no result"
    )
    ok = "FOAMY DONE" in r.log and not failures
    print(f"{'PASS' if ok else 'FAIL'} runtime leftover discovery: {result}")
    if not ok:
        print("\n".join("    " + line for line in (failures or r.log.splitlines()[-40:])))
    else:
        r.cleanup()
    return ok


# The fake helper's `hold <gate>` waits until tests/qml/Helper.qml writes the
# gate's name as a line of $FOAMY_OUT/release (release() there), so the scene
# sees the call still running however slow the machine is. A scene that never
# releases gets an error reply after 30 s instead of a fake that never ends.
HOLD = """hold() {
  i=0
  until grep -qx "$1" "$FOAMY_OUT/release" 2>/dev/null; do
    i=$((i + 1))
    if [ "$i" -gt 600 ]; then return 1; fi
    sleep 0.05
  done
}
held() { echo "{\\"ok\\":false,\\"error\\":\\"fake helper: $1 was never released\\"}"; exit 1; }"""


# tests/qml/Helper.qml picks the answers of the fakes below with lines
# "<name>:<kind>" in the same file (answer() there): `mode <name>` is the kind
# of the last such line, read when the fake starts.
MODE = """mode() { sed -n "s/^$1://p" "$FOAMY_OUT/release" 2>/dev/null | tail -n 1; }"""


# wl-copy for the helper scene, by `copy:<kind>`: "fail" exits 1, "hang"
# never ends, "hold" waits for the gate copy-go; else it keeps the text.
SCRIPTED_WL_COPY = """#!/bin/sh
if [ "$#" -ne 0 ]; then echo "arguments: $*" >> "$FOAMY_OUT/copies.log"; exit 1; fi
MODE
HOLD
text=$(cat)
case "$(mode copy)" in
  fail) exit 1 ;;
  hang) exec sleep 30 ;;
  hold) hold copy-go || exit 1 ;;
esac
printf '%s\\n' "$text" >> "$FOAMY_OUT/copies.log"
"""
# timeout for the helper scene: the real one, with the deadline of the
# firewall help (30s) and of a copy (5s) shortened for a fake that hangs.
# "copy:missing" runs the real timeout on a wl-copy that does not exist.
SCRIPTED_TIMEOUT = """#!/bin/sh
MODE
short() { shift 2; exec /usr/bin/timeout --kill-after=1s 0.3s "$@"; }
if [ "$2" = 30s ] && [ "$(mode help)" = hang ]; then short "$@"; fi
if [ "$2" = 5s ]; then
  case "$(mode copy)" in
    hang) short "$@" ;;
    missing) exec /usr/bin/timeout --kill-after=1s 5s /nonexistent/wl-copy ;;
  esac
fi
exec /usr/bin/timeout "$@"
"""


# The helper as a scripted fake for tests/qml/Helper.qml: each call is logged
# with its arguments joined by "|" (so empty ones show). The first start,
# the kitchen choice and the first firewall help wait for the scene (hold),
# so the scene can act while they run; the answers cover refusals, replies
# that are not JSON and a choice that failed after the output changed (its
# cause in details). `firewall-help` answers by `help:<kind>`: the command
# with recorded rules (the default), "plain" the command alone, "other" the
# command of another network, "garbage" no JSON, "nopeers", "invalid" an
# invalid record, "hang" never, "held" the plain answer after the gate help2,
# "gone" exit 127 (no helper for this CPU) after the gate help3, "crash" the
# plain answer with exit 3.
# `--forget` answers by `forget:<kind>`: "error", "changed", else forgotten.
HELPER = """#!/bin/sh
(IFS='|'; printf '%s\\n' "$*") >> "$FOAMY_OUT/helper.log"
HOLD
MODE
none='{"state":"none","path":"RECORD","details":"","revision":"","commands":[]}'
case "$1 $2" in
  "airplay status")
    case "$(mode status)" in
      failed) echo '{"ok":false,"active":false,"error":"fake audio server unavailable"}'; exit 1 ;;
      interrupted) echo '{"ok":true,"active":false,"error":""}'; exit 124 ;;
      *) echo '{"ok":true,"active":false,"error":""}' ;;
    esac ;;
  "airplay start")
    if [ ! -e "$FOAMY_OUT/started" ]; then : > "$FOAMY_OUT/started"; hold start || held start; fi
    echo '{"ok":true,"error":"","moduleId":7,"peers":[{"name":"Kitchen","address":"192.0.2.39"},{"name":"Hall","address":"192.0.2.40"}]}' ;;
  "airplay stop") echo '{"ok":true,"error":"","restoreName":""}' ;;
  "airplay select")
    # Speakers follow "--"; the local output follows --local-name.
    name=$3
    [ "$3" = -- ] && name=$4
    case "$name" in
      raop_sink.gone) echo '{"ok":false,"error":"An AirPlay speaker is no longer available. Reopen the panel."}'; exit 1 ;;
      raop_sink.garbage) echo oops ;;
      raop_sink.half) echo '{"ok":false,"error":"Output changed, but an earlier AirPlay group could not be removed.","details":"CHANGED_CAUSE","selectedNames":["raop_sink.half"],"target":"raop_sink.half"}'; exit 1 ;;
      --local-name) echo "{\\"ok\\":true,\\"error\\":\\"\\",\\"selectedNames\\":[],\\"target\\":\\"$4\\"}" ;;
      raop_sink.kitchen) hold select || held select; echo '{"ok":true,"error":"","selectedNames":["raop_sink.kitchen"],"target":"raop_sink.kitchen"}' ;;
      *) echo "{\\"ok\\":true,\\"error\\":\\"\\",\\"selectedNames\\":[\\"$name\\"],\\"target\\":\\"$name\\"}" ;;
    esac ;;
  "firewall-help --forget")
    case "$(mode forget)" in
      error) echo '{"state":"error","details":"fake helper: cannot remove the record"}'; exit 1 ;;
      changed) echo '{"state":"changed","details":""}' ;;
      *) echo '{"state":"forgotten","details":""}' ;;
    esac ;;
  "firewall-help --peer")
    kind=$(mode help)
    if [ ! -e "$FOAMY_OUT/helped" ]; then : > "$FOAMY_OUT/helped"; hold help || held help; fi
    case "$kind" in
      plain) echo '{"state":"ok","details":"","commands":[ALLOW],"record":'"$none"'}' ;;
      other) echo '{"state":"ok","details":"","commands":[OTHER],"record":'"$none"'}' ;;
      garbage) echo oops ;;
      nopeers) echo '{"state":"nopeers","details":"","commands":[],"record":'"$none"'}' ;;
      invalid) echo '{"state":"ok","details":"","commands":[ALLOW],"record":{"state":"invalid","path":"RECORD","details":"fake helper: not a record","revision":"","commands":[]}}'; exit 1 ;;
      hang) exec sleep 30 ;;
      held) hold help2 || held help2; echo '{"state":"ok","details":"","commands":[ALLOW],"record":'"$none"'}' ;;
      session-end)
        echo held > "$FOAMY_OUT/session-help"
        hold session-end || held session-end
        echo '{"state":"ok","details":"","commands":[ALLOW],"record":'"$none"'}' ;;
      gone) hold help3 || held help3; exit 127 ;;
      crash) echo '{"state":"ok","details":"","commands":[ALLOW],"record":'"$none"'}'; exit 3 ;;
      retained) echo '{"state":"ok","details":"","commands":[TAGGED],"record":{"state":"rules","path":"RECORD","recoveryPath":"/fake/state/.firewall-forget/saved","details":"","revision":"REVISION","commands":[DELETE]}}' ;;
      *) echo '{"state":"ok","details":"","commands":[TAGGED],"record":{"state":"rules","path":"RECORD","details":"","revision":"REVISION","commands":[DELETE]}}' ;;
    esac ;;
  "firewall-help ") echo '{"state":"nopeers","details":"","commands":[],"record":'"$none"'}' ;;
  *) echo '{"ok":false,"error":"fake helper: unexpected call"}'; exit 1 ;;
esac
"""
# The cause the service must log for that choice (Helper.qml shows only the
# fixed text).
CHANGED_CAUSE = "fake helper: the old group is busy"
# The commands the scene must show and copy, character for character
# (allowCommand, otherCommand and deleteCommand in Helper.qml).
LAN = "192.0.2.0/24"
HALL = "192.0.2.40/32"


def rule(network, comment):
    return f"allow in on wlan0 proto udp from {network} to any port 6001:6002 comment '{comment}'"


ALLOW = "sudo ufw " + rule(LAN, "Foamy Audio AirPlay")
# Next to the recorded rule (DELETE) the allow command has that rule's comment.
TAGGED = "sudo ufw " + rule(LAN, "Foamy Audio AirPlay uid 1000")
OTHER = "sudo ufw " + rule(HALL, "Foamy Audio AirPlay")
DELETE = "sudo ufw delete " + rule(LAN, "Foamy Audio AirPlay uid 1000")
REVISION = "2a-00ff"


def scope(network, command):
    """The command as one entry of the helper's reply, inside the fake's single quotes."""
    entry = json.dumps({"interface": "wlan0", "network": network, "command": command})
    return entry.replace("'", "'\\''")


HELPER = (
    HELPER.replace("HOLD", HOLD, 1)
    .replace("MODE", MODE, 1)
    .replace("ALLOW", scope(LAN, ALLOW))
    .replace("TAGGED", scope(LAN, TAGGED))
    .replace("OTHER", scope(HALL, OTHER))
    .replace("DELETE", scope(LAN, DELETE))
    .replace("REVISION", REVISION)
    .replace("RECORD", "/fake/state/foamy-audio/firewall.json")
    .replace("CHANGED_CAUSE", CHANGED_CAUSE)
)
SCRIPTED_WL_COPY = SCRIPTED_WL_COPY.replace("HOLD", HOLD, 1).replace("MODE", MODE, 1)
SCRIPTED_TIMEOUT = SCRIPTED_TIMEOUT.replace("MODE", MODE, 1)
START = "airplay|start|--restore-id||--restore-name|"
STOP = "airplay|stop|--skip-restore"
PEERS = "--peer|192.0.2.39|--peer|192.0.2.40"
HELP = "firewall-help|" + PEERS
FORGET = "firewall-help|--forget|--revision|" + REVISION
# A second select sent while one runs
# must not show up, and the firewall help runs only for an opened entry. The last stop is the one the service
# sends when the scene removes its only panel.
HELPER_CALLS = [
    "airplay|status",
    START,
    STOP,
    START,
    "airplay|select|--|raop_sink.kitchen",
    # The first lookup; one for the speaker that was left; all speakers again.
    HELP,
    "firewall-help|--peer|192.0.2.40",
    HELP,
    # Reopened after Esc on a Copy, and after Esc on Forget.
    HELP,
    HELP,
    # Forget fails, the entry is reopened, the record changed, Forget works:
    # each Forget is followed by a lookup of what the record holds then.
    FORGET,
    HELP,
    HELP,
    FORGET,
    HELP,
    # Not JSON after rules showed, then the rules again.
    HELP,
    HELP,
    # Forget fails and the lookup after it finds no list; the rules again.
    FORGET,
    HELP,
    HELP,
    FORGET,
    HELP,
    # Not JSON, reopened after Esc, Retry, recovery, an invalid record,
    # a lookup that never answers, and a helper that crashed.
    HELP,
    HELP,
    HELP,
    HELP,
    HELP,
    HELP,
    HELP,
    # A lookup that ends with exit 127 after the speakers changed: the one
    # for the speaker that was left runs, then one for all speakers.
    HELP,
    "firewall-help|--peer|192.0.2.39",
    HELP,
    # The held lookup: the one waiting behind it never starts once the entry
    # is closed. Then the entry opened a last time.
    HELP,
    HELP,
    # Failed and interrupted AirPlay status checks preserve the open help.
    "airplay|status",
    "airplay|status",
    # Confirmed inactivity invalidates a held lookup, then reads without peers.
    HELP,
    "airplay|status",
    "firewall-help",
    START,
    "airplay|select|--|raop_sink.gone",
    "airplay|select|--local-name|alsa_output.usb",
    "airplay|select|--|raop_sink.garbage",
    "airplay|select|--|raop_sink.half",
    STOP,
    START,
    # The entry open in the panel that goes away.
    HELP,
    STOP,
]


# What the scene's Copy presses put on the fake clipboard: the command; then
# of three overlapping requests the first (it ran already) and the last.
# The copies that fail leave nothing.
HELPER_COPIES = [TAGGED, TAGGED, DELETE]


DIM_RED = KIT / "tests/fixtures/themes/dim-red.toml"


# A bright accent and a red that ends its stepping inside the limit: there
# the icon's colour depends on the surface it is measured on.
BRIGHT_ACCENT = PLUGIN / "tests/themes/bright-accent.toml"


def run_muted_mic(theme):
    """tests/qml/MutedMic.qml: the muted microphone's icon reads on the hero band."""
    r = harness.Run(
        harness.test_host(),
        (PLUGIN / "tests/qml/MutedMic.qml").read_text(),
        plugin=PLUGIN,
        theme=theme,
        prefix=f"fa-mm-{theme.stem}-",
        fakebin=fakebin(),
    )
    r.run(60)
    failures = r.failures() + elevated(r)
    if r.host_commands():
        failures.append(f"FOAMY FAIL host commands ran without a fake: {r.host_commands()}")
    result = next(
        (line.split("FOAMY RESULT ", 1)[1] for line in r.log.splitlines() if "FOAMY RESULT" in line), "no result"
    )
    ok = "FOAMY DONE" in r.log and not failures
    print(f"{'PASS' if ok else 'FAIL'} runtime muted microphone ({theme.stem}): {result}")
    if not ok:
        print("\n".join("    " + line for line in (failures or r.log.splitlines()[-40:])))
    else:
        r.cleanup()
    return ok


def run_helper(mode):
    """tests/qml/Helper.qml: the helper protocol, or (nohelper) no helper for this CPU."""
    r = harness.Run(
        harness.test_host(),
        (PLUGIN / "tests/qml/Helper.qml").read_text(),
        plugin=None,
        # The error texts are checked in a dark theme with a dim red (2.70:1
        # on the popup), where they must lighten to read.
        theme=DIM_RED,
        language="no",
        prefix=f"fa-hp-{mode}-",
        fakebin=fakebin(**{"wl-copy": SCRIPTED_WL_COPY, "timeout": SCRIPTED_TIMEOUT}),
    )
    plugin = hostenv.fake_helper_plugin(PLUGIN, r.base / "plugin-copy", "foamy-audio-helper", HELPER)
    if mode == "nohelper":
        shutil.rmtree(plugin / "bin")
    (r.root / "plugin").symlink_to(plugin, target_is_directory=True)
    r.env.update(FOAMY_MODE=mode, FOAMY_FAKE_ERROR=FAKE_ERROR)
    (r.out / "session-help").touch()
    r.run(60)
    failures = r.failures() + elevated(r, HELPER_COPIES if mode == "helper" else [])
    log = r.out / "helper.log"
    expected = HELPER_CALLS if mode == "helper" else []
    # The stop after the panel is gone runs detached: it can land after qs quit.
    harness.wait_for(lambda: lines(log) == expected, 5)
    calls = lines(log)
    if calls != expected:
        failures.append(f"FOAMY FAIL helper calls: {calls}")
    if mode == "helper" and f"Foamy Audio AirPlay: {CHANGED_CAUSE}" not in r.log:
        failures.append("FOAMY FAIL the cause of a choice that failed after the output changed is not in the log")
    if r.host_commands():
        failures.append(f"FOAMY FAIL host commands ran without a fake: {r.host_commands()}")
    result = next(
        (line.split("FOAMY RESULT ", 1)[1] for line in r.log.splitlines() if "FOAMY RESULT" in line), "no result"
    )
    ok = "FOAMY DONE" in r.log and not failures
    print(f"{'PASS' if ok else 'FAIL'} runtime helper {mode}: {result}")
    if not ok:
        print("\n".join("    " + line for line in (failures or r.log.splitlines()[-40:])))
    else:
        r.cleanup()
    return ok


def run_discovery_failure(mode):
    helper = """#!/bin/sh
if [ "$FOAMY_MODE" = interrupted ] || [ "$FOAMY_MODE" = interrupted-close ]; then
  case "$2" in
    status)
      if [ -e "$FOAMY_OUT/session" ]; then
        echo status >> "$FOAMY_OUT/attempts"
        if [ "$FOAMY_MODE" = interrupted-close ]; then
          while [ ! -s "$FOAMY_OUT/release" ]; do sleep 0.02; done
        fi
        echo '{"ok":true,"active":true}'
      else
        echo '{"ok":true,"active":false}'
      fi ;;
    start) echo start >> "$FOAMY_OUT/attempts"; touch "$FOAMY_OUT/session"; exit 1 ;;
    stop) echo stop >> "$FOAMY_OUT/attempts"; rm "$FOAMY_OUT/session"; echo '{"ok":true}' ;;
  esac
  exit 0
fi
if [ "$FOAMY_MODE" = timeout ] && [ "$2" != status ]; then exec /usr/bin/sleep 30; fi
case "$2" in
  status) echo '{"ok":true,"active":false}' ;;
  start)
    if [ -e "$FOAMY_OUT/started" ]; then
      echo '{"ok":false,"active":true,"error":"scan failed"}'
    else
      : > "$FOAMY_OUT/started"
      echo '{"ok":true}'
    fi
    exit 1 ;;
  stop)
    echo '{"ok":true}'
    if [ ! -e "$FOAMY_OUT/stopped" ]; then : > "$FOAMY_OUT/stopped"; exit 1; fi ;;
esac
"""
    # A valid unavailable sink followed by excess data must never be
    # published as a complete availability snapshot.
    fakes = fakebin()
    fakes["omarchy-audio-sink-availability"] = "#!/bin/sh\nprintf 'speaker\\t0\\n%131072s' ''\n"
    if mode == "timeout":
        # Shorten only the discovery deadline; use the real timeout process.
        fakes["timeout"] = (
            '#!/bin/sh\nif [ "$2" = 125s ]; then shift 2; exec /usr/bin/timeout -k 1s 0.1s "$@"; fi\nexec /usr/bin/timeout "$@"\n'
        )
    r = harness.Run(
        harness.test_host(), (PLUGIN / "tests/qml/DiscoveryFailure.qml").read_text(), fakebin=fakes, plugin=None
    )
    plugin = hostenv.fake_helper_plugin(PLUGIN, r.base / "plugin-copy", "foamy-audio-helper", helper)
    (r.root / "plugin").symlink_to(plugin, target_is_directory=True)
    r.env["FOAMY_MODE"] = mode
    if mode == "missing":
        stub = r.base / "without-timeout"
        stub.mkdir()
        for name in ("bash", "qs"):
            (stub / name).symlink_to(shutil.which(name))
        r.env["PATH"] = f"{stub}:{r.base / 'host-bin'}"
    r.run(20)
    errors = r.failures() + r.host_commands() + elevated(r)
    if mode.startswith("interrupted") and (
        lines(r.out / "attempts") != ["start", "status", "stop"] or (r.out / "session").exists()
    ):
        errors.append("interrupted scan was repeated or its session survived closing the popup")
    if mode == "nonzero" and r.log.count("availability reply exceeded 65536 bytes") < 2:
        errors.append("sink or source availability overflow went unreported")
    ok = r.ok and not errors
    if not ok:
        print(r.log, errors)
    print(f"{'PASS' if ok else 'FAIL'} runtime discovery {mode}")
    r.cleanup()
    return ok


# The helper as a gated fake for tests/qml/SessionOrder.qml: each call is
# logged with its arguments joined by "|". A status answers whether the
# session existed when it began; the first and third status and the first
# stop wait for the scene's gates (status1, status3, stop1).
SESSION_HELPER = """#!/bin/sh
(IFS='|'; printf '%s\\n' "$*") >> "$FOAMY_OUT/helper.log"
HOLD
case "$1 $2" in
  "airplay status")
    active=false
    [ -e "$FOAMY_OUT/session" ] && active=true
    case $(grep -c '^airplay|status$' "$FOAMY_OUT/helper.log") in
      1) hold status1 || held status1 ;;
      2) if [ -n "$FOAMY_RECHECK_ORDER" ]; then hold status2 || held status2; fi ;;
      3) hold status3 || held status3 ;;
    esac
    echo "{\\"ok\\":true,\\"active\\":$active,\\"error\\":\\"\\",\\"peers\\":[],\\"selectedNames\\":[]}" ;;
  "airplay select")
    case "$FOAMY_RECHECK_ORDER" in
      local-during-follow|empty-during-follow) hold follow || held follow ;;
      failure-during-follow|external-during-follow|failure-before-expiry)
        hold follow || held follow
        echo '{"ok":false,"error":"Stream no longer exists"}'
        exit 1 ;;
    esac
    if [ "$FOAMY_RECHECK_ORDER" = local-during-select ]; then
      hold select || held select
      echo '{"ok":true,"selectedNames":["raop_sink.kitchen"]}'
      exit 0
    fi
    if [ "$FOAMY_RECHECK_ORDER" = select-failure ] || [ "$FOAMY_RECHECK_ORDER" = switch-during-select ]; then
      hold select || held select
      echo '{"ok":false,"error":"Output unavailable"}'
      exit 1
    fi
    echo '{"ok":true,"selectedNames":[]}' ;;
  "airplay start")
    : > "$FOAMY_OUT/session"
    if [ "$FOAMY_RECHECK_ORDER" = failure-during-follow ] || [ "$FOAMY_RECHECK_ORDER" = switch-during-select ]; then
      echo '{"ok":true,"error":"","peers":[],"selectedNames":["raop_sink.kitchen"]}'
    else
      echo '{"ok":true,"error":"","peers":[]}'
    fi ;;
  "airplay stop")
    if [ "$(grep -c '^airplay|stop' "$FOAMY_OUT/helper.log")" = 1 ]; then
      hold stop1 || held stop1
      case "$FOAMY_RECHECK_ORDER" in
        still-playing|local-during-stop|reopen-during-stop)
          echo '{"ok":true,"active":true,"error":"","restoreName":""}'
          exit 0 ;;
      esac
    fi
    rm -f "$FOAMY_OUT/session"
    echo '{"ok":true,"error":"","restoreName":""}' ;;
  *) echo '{"ok":false,"error":"fake helper: unexpected call"}'; exit 1 ;;
esac
""".replace("HOLD", HOLD, 1)
# Status and start in order, the stop the first close began, the scan of the
# popup that opened during it, and the stop teardown sends (detached).
SESSION_CALLS = [
    "airplay|status",
    START,
    "airplay|status",
    STOP,
    START,
    "airplay|status",
    STOP,
]


def run_session_order(order=""):
    """tests/qml/SessionOrder.qml: session calls in order, stale replies and deadlines ignored."""
    r = harness.Run(
        harness.test_host(),
        (PLUGIN / "tests/qml/SessionOrder.qml").read_text(),
        plugin=None,
        prefix="fa-so-",
        fakebin=fakebin(),
    )
    plugin = hostenv.fake_helper_plugin(PLUGIN, r.base / "plugin-copy", "foamy-audio-helper", SESSION_HELPER)
    (r.root / "plugin").symlink_to(plugin, target_is_directory=True)
    r.env.update(FOAMY_FAKE_ERROR=FAKE_ERROR, FOAMY_RECHECK_ORDER=order)
    r.run(60)
    expected = SESSION_CALLS
    if order:
        expected = ["airplay|status", START, "airplay|status"]
        failed_follow = order in ("failure-during-follow", "external-during-follow", "failure-before-expiry")
        if failed_follow or order in ("disconnect", "local-during-follow", "empty-during-follow"):
            expected = ["airplay|status", START]
        if order in ("still-playing", "local-during-stop", "reopen-during-stop"):
            expected = ["airplay|status", START, STOP]
        if order in ("select-failure", "local-during-select"):
            expected = ["airplay|status", START, "airplay|select|--|raop_sink.kitchen"]
        if order == "switch-during-select":
            expected = ["airplay|status", START, "airplay|select|--|raop_sink.kitchen|raop_sink.office"]
        if failed_follow or order in ("local-first", "local-second", "reopen-during-stop", "empty-during-follow"):
            expected.append("airplay|select|--follow-default")
        if order == "local-during-follow":
            expected.extend(["airplay|select|--follow-default"] * 2)
        follow = failed_follow or order in ("local-during-stop", "local-during-select", "switch-during-select")
        expected.append("airplay|stop|--follow-default" if follow else STOP)
    log = r.out / "helper.log"
    # The teardown's stop runs detached: it can land after qs quit.
    harness.wait_for(lambda: lines(log) == expected and not (r.out / "session").exists(), 5)
    failures = r.failures() + elevated(r)
    if lines(log) != expected:
        failures.append(f"FOAMY FAIL helper calls: {lines(log)}")
    if (r.out / "session").exists():
        failures.append("FOAMY FAIL a session survived the scene")
    if r.host_commands():
        failures.append(f"FOAMY FAIL host commands ran without a fake: {r.host_commands()}")
    result = next(
        (line.split("FOAMY RESULT ", 1)[1] for line in r.log.splitlines() if "FOAMY RESULT" in line), "no result"
    )
    ok = "FOAMY DONE" in r.log and not failures
    print(f"{'PASS' if ok else 'FAIL'} runtime session order {order or 'lifecycle'}: {result}")
    if not ok:
        print("\n".join("    " + line for line in (failures or r.log.splitlines()[-40:])))
    else:
        r.cleanup()
    return ok


# `omarchy-audio-sink-availability sources` for tests/qml/SourceAvailability.qml,
# by its run: the headset unplugged, an empty listing, both unplugged,
# plugged in. The sink listing is empty.
SOURCE_AVAILABILITY = f"""#!/bin/sh
printf '%s\\n' "${{0##*/}} $*" >> "$FOAMY_OUT/calls.log"
{NOTE_PARENT}
[ "$1" = sources ] || exit 0
case $(grep -c '^omarchy-audio-sink-availability sources' "$FOAMY_OUT/calls.log") in
  1) printf 'alsa_input.headset\\t0\\nalsa_input.usb\\t1\\n' ;;
  2) ;;
  3) printf 'alsa_input.headset\\t0\\nalsa_input.usb\\t0\\n' ;;
  *) printf 'alsa_input.headset\\t1\\nalsa_input.usb\\t1\\n' ;;
esac
"""


# Only null nodes and default-source metadata. No hardware monitors or session manager.
MICROPHONES = """context.properties = { core.daemon = true core.name = pipewire-0 }
context.spa-libs = { support.* = support/libspa-support }
context.modules = [
 { name = libpipewire-module-protocol-native }
 { name = libpipewire-module-spa-node-factory }
 { name = libpipewire-module-metadata }
 { name = libpipewire-module-access args = { access.socket = { pipewire-0 = unrestricted } } }
]
context.objects = [
 { factory = spa-node-factory args = { factory.name = support.null-audio-sink media.class = Audio/Source node.name = alsa_input.headset } }
 { factory = spa-node-factory args = { factory.name = support.null-audio-sink media.class = Audio/Source node.name = alsa_input.usb } }
 { factory = metadata args = { metadata.name = default metadata.values = [
    { key = default.audio.source type = "Spa:String:JSON" value = { "name": "alsa_input.usb" } }
 ] } }
]
"""


def run_source_availability(mode="cache"):
    """Exercise the service's live and cached microphone lists across port changes."""
    r = harness.Run(
        harness.test_host(),
        (PLUGIN / "tests/qml/SourceAvailability.qml").read_text(),
        plugin=PLUGIN,
        prefix="fa-sa-",
        fakebin=fakebin(**{"omarchy-audio-sink-availability": SOURCE_AVAILABILITY}),
    )
    r.env["FOAMY_SOURCE_MODE"] = mode
    if mode == "live":
        config = r.base / "microphones.conf"
        config.write_text(MICROPHONES)
        socket = Path(r.env["XDG_RUNTIME_DIR"]) / "pipewire-0"
        r.env["PIPEWIRE_REMOTE"] = str(socket)
        # The daemon reads only this config and uses the harness's private socket directory.
        daemon_env = {key: r.env[key] for key in ("HOME", "XDG_RUNTIME_DIR", "PIPEWIRE_RUNTIME_DIR")}
        daemon_env["PIPEWIRE_CONFIG_DIR"] = str(r.base)
        with hostenv.ProcessGroup(["/usr/bin/pipewire", "-c", config.name], env=daemon_env) as server:
            if not harness.wait_for(socket.is_socket, 5, stop=lambda: server.exit_status() is not None):
                r.cleanup()
                print("FAIL private PipeWire did not start")
                return False
            r.run(60)
    else:
        r.run(60)
    failures = r.failures() + elevated(r)
    if r.host_commands():
        failures.append(f"FOAMY FAIL host commands ran without a fake: {r.host_commands()}")
    result = next(
        (line.split("FOAMY RESULT ", 1)[1] for line in r.log.splitlines() if "FOAMY RESULT" in line), "no result"
    )
    ok = "FOAMY DONE" in r.log and not failures
    print(f"{'PASS' if ok else 'FAIL'} runtime source availability ({mode}): {result}")
    if not ok:
        print("\n".join("    " + line for line in (failures or r.log.splitlines()[-40:])))
    else:
        r.cleanup()
    return ok


MIC_METER_PIPEWIRE = """context.properties = { core.daemon = true core.name = pipewire-0 }
context.spa-libs = { support.* = support/libspa-support audio.convert.* = audioconvert/libspa-audioconvert }
context.modules = [
 { name = libpipewire-module-protocol-native }
 { name = libpipewire-module-spa-node-factory }
 { name = libpipewire-module-adapter }
 { name = libpipewire-module-metadata }
 { name = libpipewire-module-access args = { access.socket = { pipewire-0 = unrestricted } } }
]
context.objects = [
 { factory = adapter args = { factory.name = support.null-audio-sink media.class = Audio/Source node.name = alsa_input.stereo audio.channels = 2 audio.position = [ FL FR ] adapter.auto-port-config = { mode = dsp monitor = true position = preserve } } }
 { factory = adapter args = { factory.name = support.null-audio-sink media.class = Audio/Source node.name = bluez_input.no_map audio.channels = 1 adapter.auto-port-config = { mode = dsp monitor = true position = preserve } } }
 { factory = adapter args = { factory.name = support.null-audio-sink media.class = Audio/Source node.name = bluez_input.stall audio.channels = 1 audio.position = [ MONO ] adapter.auto-port-config = { mode = dsp monitor = true position = preserve } } }
 { factory = adapter args = { factory.name = support.null-audio-sink media.class = Audio/Source node.name = alsa_input.mono audio.channels = 1 audio.position = [ MONO ] adapter.auto-port-config = { mode = dsp monitor = true position = preserve } } }
 { factory = adapter args = { factory.name = support.null-audio-sink media.class = Audio/Source node.name = alsa_input.nocpu audio.channels = 1 audio.position = [ MONO ] adapter.auto-port-config = { mode = dsp monitor = true position = preserve } } }
 { factory = metadata args = { metadata.name = default metadata.values = [
    { key = default.audio.source type = "Spa:String:JSON" value = { "name": "alsa_input.stereo" } }
 ] } }
]
"""

MIC_METER_HELPER = """#!/bin/sh
HOLD
if [ "$1" = airplay ]; then
  echo '{"ok":true,"active":false,"error":"","peers":[],"selectedNames":[]}'
  exit 0
fi
[ "$1" = microphone-peak ] || exit 1
shift
[ "$1" = --passive ] && shift
[ "$1" = -- ] && shift
target=$1
case "$target" in
  bluez_input.stall)
    printf 'started\\n' > "$FOAMY_OUT/stall-started"
    hold fail-stall || exit 1
    echo "Microphone level unavailable: microphone capture timed out" >&2
    exit 1 ;;
  alsa_input.mono)
    printf '0.420000\\n'
    hold drop-mono || exit 1
    echo "Microphone level unavailable: microphone capture ended" >&2
    exit 1 ;;
  alsa_input.nocpu)
    exit 127 ;;
  *)
    exit 1 ;;
esac
""".replace("HOLD", HOLD, 1)


def run_mic_meter():
    """tests/qml/MicMeter.qml: hide unavailable mic meter bar and Input section error."""
    r = harness.Run(
        harness.test_host(),
        (PLUGIN / "tests/qml/MicMeter.qml").read_text(),
        plugin=None,
        prefix="fa-mm-meter-",
        fakebin=fakebin(),
    )
    plugin = hostenv.fake_helper_plugin(PLUGIN, r.base / "plugin-copy", "foamy-audio-helper", MIC_METER_HELPER)
    (r.root / "plugin").symlink_to(plugin, target_is_directory=True)
    config = r.base / "mic-meter.conf"
    config.write_text(MIC_METER_PIPEWIRE)
    socket = Path(r.env["XDG_RUNTIME_DIR"]) / "pipewire-0"
    r.env["PIPEWIRE_REMOTE"] = str(socket)
    daemon_env = {key: r.env[key] for key in ("HOME", "XDG_RUNTIME_DIR", "PIPEWIRE_RUNTIME_DIR")}
    daemon_env["PIPEWIRE_CONFIG_DIR"] = str(r.base)
    with hostenv.ProcessGroup(["/usr/bin/pipewire", "-c", config.name], env=daemon_env) as server:
        if not harness.wait_for(socket.is_socket, 5, stop=lambda: server.exit_status() is not None):
            r.cleanup()
            print("FAIL private PipeWire did not start for mic meter test")
            return False
        r.run(60)
    failures = r.failures() + elevated(r)
    if r.host_commands():
        failures.append(f"FOAMY FAIL host commands ran without a fake: {r.host_commands()}")
    result = next(
        (line.split("FOAMY RESULT ", 1)[1] for line in r.log.splitlines() if "FOAMY RESULT" in line), "no result"
    )
    ok = "FOAMY DONE" in r.log and not failures
    print(f"{'PASS' if ok else 'FAIL'} runtime mic meter: {result}")
    if not ok:
        print("\n".join("    " + line for line in (failures or r.log.splitlines()[-40:])))
    else:
        r.cleanup()
    return ok


if __name__ == "__main__":
    host = harness.test_host()
    cases = [(host, "en"), (host, "no"), (host, "ar")]
    results = [run(host, lang) for host, lang in cases] + [
        run_leftover(),
        run_source_availability("cache"),
        run_source_availability("live"),
        run_mic_meter(),
        run_discovery_failure("interrupted"),
        run_discovery_failure("interrupted-close"),
        run_discovery_failure("nonzero"),
        run_discovery_failure("missing"),
        run_discovery_failure("timeout"),
        *(
            run_session_order(order)
            for order in (
                "",
                "local-first",
                "local-second",
                "close-first",
                "close-second",
                "disconnect",
                "still-playing",
                "local-during-stop",
                "reopen-during-stop",
                "local-during-select",
                "switch-during-select",
                "local-during-follow",
                "empty-during-follow",
                "failure-during-follow",
                "external-during-follow",
                "failure-before-expiry",
                "select-failure",
            )
        ),
        run_muted_mic(DIM_RED),
        run_muted_mic(BRIGHT_ACCENT),
        run_helper("helper"),
        run_helper("nohelper"),
    ]
    raise SystemExit(0 if all(results) else 1)
