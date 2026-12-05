"""Black-box harness: the tests run Foamy Audio's helpers as processes.

FOAMY_HELPER is the native helper's argv prefix as a JSON list; the tool
(`airplay`, `firewall-help`, `microphone-peak`) and its arguments follow it, e.g. the
aarch64 build through qemu binfmt:

  FOAMY_HELPER='["bin/aarch64/foamy-audio-helper"]' python3 -I -m unittest discover -s tests -p 'test_*.py'

The default is this machine's build, bin/<machine>/foamy-audio-helper.

Every external tool is a fake. `pactl`, `avahi-browse`, `ip` and `pw-record`
are scripts on a PATH that holds nothing else, so the real tools (and with
them the live PipeWire graph, the default output, loaded modules and the
microphone) are out of reach; PULSE_SERVER and PIPEWIRE_REMOTE point nowhere
for good measure. Each fake logs its argv (and LC_ALL) to calls.jsonl and
answers from a per-tool queue in queue.json.

The helper also uses an absolute path that no environment variable
overrides: the RAOP module file
`/usr/lib/pipewire-0.3/libpipewire-module-raop-discover.so`. Tests that can
reach it run the helper in a private user and mount namespace
(`unshare --user --map-root-user --mount`) in which a fake is bind-mounted
over exactly that path; the namespace script checks that each bind took
effect before it execs the helper. Without unprivileged user namespaces
those tests are skipped, never run against the real paths.

The helper must never run a command that elevates or that reads or changes
the firewall. `Fakes.trap_elevation()` puts a trap for each such tool
(ELEVATION) on PATH and, in the same kind of namespace, over the tool's
absolute paths; a trap only logs its call, so `Fakes.trapped()` lists
every attempt.
"""

import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1]
RAOP_DIR = "/usr/lib/pipewire-0.3"
RAOP_MODULE = "libpipewire-module-raop-discover.so"
# Tools that elevate, or that read or change the firewall.
ELEVATION = ("pkexec", "sudo", "su", "doas", "run0", "ufw", "nft", "iptables", "ip6tables", "firewall-cmd")


def _prefix():
    raw = os.environ.get("FOAMY_HELPER")
    prefix = json.loads(raw) if raw else [str(PLUGIN / "bin" / platform.machine() / "foamy-audio-helper")]
    program = prefix[0] if "/" in prefix[0] else shutil.which(prefix[0])
    if not program:
        raise RuntimeError(f"helper program not found: {prefix[0]}")
    # Absolute: the helper runs with a PATH of fakes only.
    return [str(Path(program).resolve()), *prefix[1:]]


PREFIX = _prefix()


def helper(tool):
    """The argv that runs `tool`."""
    return [*PREFIX, tool]


def _namespaces_work():
    try:
        result = subprocess.run(
            ["/usr/bin/unshare", "--user", "--map-root-user", "--mount", "--", "/bin/true"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


NAMESPACES = _namespaces_work()


def needs_namespace(*paths):
    """Skip (never fall back to the real paths) without user namespaces or targets."""
    missing = [path for path in paths if not os.path.exists(path)]
    if not NAMESPACES:
        return unittest.skip("unprivileged user namespaces are unavailable")
    if missing:
        return unittest.skip("bind target missing: " + ", ".join(missing))
    return lambda test: test


# One script for every queued fake: log the call, answer with the tool's next
# queued response ({"stdout", "stderr", "code", "sleep"}, or "stop_helper"),
# after its "hold" gate opened (Fakes.release).
QUEUED = """#!{python} -I
import fcntl, json, os, signal, sys, time
here = {here!r}
name = os.path.basename(sys.argv[0])
with open(os.path.join(here, "lock"), "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    with open(os.path.join(here, "calls.jsonl"), "a") as log:
        log.write(json.dumps({{"argv": [name, *sys.argv[1:]], "path": sys.argv[0],
                               "lc_all": os.environ.get("LC_ALL")}}) + "\\n")
    with open(os.path.join(here, "queue.json")) as source:
        queue = json.load(source)
    pending = queue.get(name, [])
    response = pending.pop(0) if pending else None
    with open(os.path.join(here, "queue.json"), "w") as sink:
        json.dump(queue, sink)
    default = os.path.join(here, "default-sink")
    if name == "pactl" and sys.argv[1:2] == ["set-default-sink"]:
        with open(default, "w") as sink:
            sink.write(sys.argv[2])
    group = os.path.join(here, "group-sink")
    if name == "pactl" and sys.argv[1:3] == ["load-module", "module-combine-sink"]:
        with open(group, "w") as sink:
            sink.write(sys.argv[3])
if response is None:
    print("fake " + name + ": no response queued", file=sys.stderr)
    sys.exit(99)
if "hold" in response:
    # Answers once the test opens this gate, so that another helper can run
    # meanwhile; a gate that never opens ends the call after 30 s.
    gate = os.path.join(here, "release-" + response["hold"])
    for _ in range(600):
        if os.path.exists(gate):
            break
        time.sleep(0.05)
    else:
        print("fake " + name + ": " + response["hold"] + " was never released", file=sys.stderr)
        sys.exit(98)
if response.get("stop_helper"):
    # Like a shell that quits or reloads while the helper waits for this
    # call: the helper ends at once, before it can act on any answer.
    os.kill(os.getppid(), signal.SIGKILL)
    sys.exit(0)
if response.get("echo_default"):
    # Like WirePlumber once it applied the change: the sink set last.
    response["stdout"] = open(default).read() + "\\n"
if "group_listing" in response:
    # `pactl list modules short` with the combine sink a helper loaded, once
    # one did (empty before).
    loaded = os.path.exists(group)
    response["stdout"] = "%d\\tmodule-combine-sink\\t%s sinks=raop_sink.a\\n" % (response["group_listing"], open(group).read()) if loaded else ""
sys.stdout.write(response.get("stdout", ""))
sys.stderr.write(response.get("stderr", ""))
sys.stdout.flush()
time.sleep(response.get("sleep", 0))
sys.exit(response.get("code", 0))
"""

# `ip -j route get <peer>` answers from routes.json (a missing peer is
# unreachable; a route {"fail": text} fails with that text on stderr),
# `ip -j -4|-6 addr show dev <if>` with addresses.json.
IP = """#!{python} -I
import json, os, sys
here = {here!r}
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    log.write(json.dumps({{"argv": ["ip", *sys.argv[1:]], "path": sys.argv[0],
                           "lc_all": os.environ.get("LC_ALL")}}) + "\\n")
args = sys.argv[1:]
if args[:3] == ["-j", "route", "get"]:
    routes = json.load(open(os.path.join(here, "routes.json")))
    if args[-1] not in routes:
        print("RTNETLINK answers: Network is unreachable", file=sys.stderr)
        sys.exit(2)
    if "fail" in routes[args[-1]]:
        print(routes[args[-1]]["fail"], file=sys.stderr)
        sys.exit(2)
    print(json.dumps([routes[args[-1]]]))
else:
    print(open(os.path.join(here, "addresses.json")).read())
"""

# Stands in for a tool of ELEVATION: any call is a bug, and is only logged.
TRAP = """#!{python} -I
import json, os, sys
with open(os.path.join({here!r}, "calls.jsonl"), "a") as log:
    log.write(json.dumps({{"argv": ["trap:" + os.path.basename(sys.argv[0]), *sys.argv[1:]],
                           "path": sys.argv[0], "lc_all": None}}) + "\\n")
sys.exit(98)
"""

WLAN = [{"ifname": "wlan0", "addr_info": [{"family": "inet", "local": "192.0.2.10", "prefixlen": 24}]}]


class Fakes:
    """A temporary world: fake tools, queues, HOME and XDG directories."""

    def __init__(self, tools=("pactl", "avahi-browse")):
        self._temp = tempfile.TemporaryDirectory(prefix="foamy-audio-test-")
        self.root = Path(self._temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.fake = self.root / "fake"
        self.fake.mkdir()
        self.home = self.root / "home"
        self.runtime = self.root / "runtime"
        self.state = self.root / "state"
        for directory in (self.home, self.runtime, self.state):
            directory.mkdir(mode=0o700)
        (self.fake / "queue.json").write_text("{}")
        (self.fake / "calls.jsonl").write_text("")
        (self.fake / "routes.json").write_text("{}")
        (self.fake / "addresses.json").write_text(json.dumps(WLAN))
        for tool in tools:
            self.script(self.bin / tool, QUEUED)
        self.script(self.bin / "ip", IP)
        self.binds = []
        self.env = {
            "PATH": str(self.bin),
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "XDG_STATE_HOME": str(self.state),
            "LANG": "C.UTF-8",
            "PULSE_SERVER": "unix:" + str(self.root / "no-pulse"),
            "PIPEWIRE_REMOTE": str(self.root / "no-pipewire"),
        }

    def script(self, path, template):
        path.write_text(template.format(python=sys.executable, here=str(self.fake)))
        path.chmod(0o755)
        return path

    def close(self):
        self._temp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def queue(self, tool, *responses):
        queue = json.loads((self.fake / "queue.json").read_text())
        queue.setdefault(tool, []).extend(
            response if isinstance(response, dict) else {"stdout": response} for response in responses
        )
        (self.fake / "queue.json").write_text(json.dumps(queue))

    def leftover(self, tool):
        return json.loads((self.fake / "queue.json").read_text()).get(tool, [])

    def routes(self, routes, addresses=None):
        (self.fake / "routes.json").write_text(json.dumps(routes))
        if addresses is not None:
            (self.fake / "addresses.json").write_text(json.dumps(addresses))

    def calls(self, tool=None):
        rows = [json.loads(line) for line in (self.fake / "calls.jsonl").read_text().splitlines() if line]
        return [row for row in rows if tool is None or row["argv"][0] == tool]

    def argvs(self, tool=None):
        return [row["argv"] for row in self.calls(tool)]

    def trap_elevation(self):
        """Every tool of ELEVATION becomes a trap, on PATH and at its absolute paths."""
        targets = set()
        for name in ELEVATION:
            self.script(self.bin / name, TRAP)
            for directory in ("/usr/bin", "/usr/sbin", "/bin", "/sbin", "/usr/local/bin"):
                if os.path.exists(f"{directory}/{name}"):
                    targets.add(os.path.realpath(f"{directory}/{name}"))
        # One trap file per target: its name in the log is the tool's.
        for target in sorted(targets):
            trap = self.fake / "traps" / target.strip("/").replace("/", "-") / os.path.basename(target)
            trap.parent.mkdir(parents=True)
            self.binds.append((self.script(trap, TRAP), target))

    def trapped(self):
        """The calls that reached a trap."""
        return [argv for argv in self.argvs() if argv[0].startswith("trap:")]

    def bind_raop(self, installed):
        """The RAOP module directory: a fake module file, or none at all."""
        directory = self.root / "pipewire-0.3"
        directory.mkdir(exist_ok=True)
        if installed:
            (directory / RAOP_MODULE).write_bytes(b"\x7fELF fake module")
        self.binds.append((directory, RAOP_DIR))

    def _argv(self, tool, *args):
        return self._in_world(helper(tool) + list(args))

    def _in_world(self, argv):
        """`argv` as the helper is started: in the namespace with the binds, if any."""
        if self.binds:
            steps = [
                f"/usr/bin/mount --bind {shlex.quote(str(source))} {shlex.quote(target)}"
                for source, target in self.binds
            ]
            # Refuse to start the helper unless every bind is in place.
            steps += [
                f'[ "$(/usr/bin/stat -Lc %d:%i {shlex.quote(str(source))})" = '
                f'"$(/usr/bin/stat -Lc %d:%i {shlex.quote(target)})" ]'
                for source, target in self.binds
            ]
            argv = [
                "/usr/bin/unshare",
                "--user",
                "--map-root-user",
                "--mount",
                "--",
                "/bin/sh",
                "-c",
                " && ".join(steps) + ' && exec "$@"',
                "sh",
                *argv,
            ]
        return argv

    def spawn(self, tool, *args, env=None):
        """Starts `tool` like run() and does not wait for it."""
        return subprocess.Popen(
            self._argv(tool, *args),
            env={**self.env, **(env or {})},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=self.root,
        )

    def run_command(self, *argv, timeout=60):
        """Runs any command the way run() starts the helper (same PATH and binds)."""
        return subprocess.run(
            self._in_world(list(argv)), env=self.env, capture_output=True, text=True, timeout=timeout, cwd=self.root
        )

    def release(self, gate):
        """Lets the fake call that holds `gate` answer."""
        (self.fake / ("release-" + gate)).write_text("")

    def run(self, tool, *args, env=None, timeout=60):
        return subprocess.run(
            self._argv(tool, *args),
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=self.root,
        )


def reply(result):
    """The helper's one JSON line on stdout."""
    lines = result.stdout.splitlines()
    if len(lines) != 1:
        raise AssertionError(f"expected one JSON line, got {result.stdout!r} (stderr {result.stderr!r})")
    return json.loads(lines[0])
