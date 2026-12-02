"""Black-box tests of the UFW check (see blackbox.py). Every test runs the
helper in a private mount namespace in which /usr/bin/pkexec and
/usr/bin/ufw are fakes, with a fake `ip`; nothing reaches the real firewall
or Polkit."""

import fcntl
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from blackbox import CANCELLED, PKEXEC, UFW, Fakes, needs_namespace, reply  # noqa: E402
from test_airplay_bridge import wait_until, waits_for_lock  # noqa: E402

LAN = {"interface": "wlan0", "network": "192.0.2.0/24"}
RULE = ["in", "on", "wlan0", "proto", "udp", "from", "192.0.2.0/24", "to", "any", "port", "6001:6002"]
# In the test's private user namespace the helper runs as uid 0.
TAG = "Foamy Audio AirPlay uid 0"
ALLOW = [PKEXEC, UFW, "allow", *RULE, "comment", TAG]
ADDED = [PKEXEC, UFW, "show", "added"]
HEADER = "Added user rules (see 'ufw status' for running firewall):"
LEGACY_LISTING = HEADER + "\nufw allow 6001:6002/udp comment 'Foamy Audio AirPlay'\n"
SCOPED = "ufw allow in on wlan0 from 192.0.2.0/24 to any port 6001:6002 proto udp comment 'Foamy Audio AirPlay'"
EMPTY = HEADER + "\n(None)\n"
TAGGED_LAN = {**LAN, "userTagged": True}
DELETE = [PKEXEC, UFW, "delete", "allow", *RULE, "comment", "Foamy Audio AirPlay"]
LEGACY_DELETE = [PKEXEC, UFW, "delete", "allow", "6001:6002/udp", "comment", "Foamy Audio AirPlay"]
STATUS = [PKEXEC, UFW, "status", "verbose"]
ON_LINK = {
    "192.0.2.39": {"dst": "192.0.2.39", "dev": "wlan0", "prefsrc": "192.0.2.10"},
    "192.0.2.40": {"dst": "192.0.2.40", "dev": "wlan0"},
}


# The namespace's fake pkexec execs the fake UFW. Its first write runs in
# an owned child to model a writer that remains live across launcher exit.
# All effects are tag strings under the fixture directory.
PENDING_UFW = """#!{python} -I
import json, os, sys, time
from pathlib import Path
base = Path({here!r})
tag = base / "rule-tag"
args = sys.argv[1:]
with (base / "commands").open("a") as log:
    print(json.dumps(args), file=log)
if args == ["show", "added"]:
    print("Added user rules (see 'ufw status' for running firewall):")
    if tag.exists():
        print("ufw allow in on wlan0 from 192.0.2.0/24 to any port 6001:6002 proto udp comment '%s'" % tag.read_text())
    else:
        print("(None)")
    sys.exit(0)
if (base / "hold-first").exists():
    (base / "hold-first").unlink()
    worker = os.fork()
    if worker:
        _, status = os.waitpid(worker, 0)
        sys.exit(os.waitstatus_to_exitcode(status))
    (base / "writer-ready").touch()
    deadline = time.monotonic() + 30
    while not (base / "release-writer").exists():
        if time.monotonic() >= deadline:
            sys.exit(98)
        time.sleep(0.01)
if args[0] == "allow":
    tag.write_text(args[-1])
elif args[:2] == ["delete", "allow"]:
    if tag.exists() and tag.read_text() == args[-1]:
        tag.unlink()
else:
    sys.exit(99)
"""


def status(*rules):
    return (
        "Status: active\nLogging: on (low)\nDefault: deny (incoming), allow (outgoing), disabled (routed)\n"
        "New profiles: skip\n\nTo                         Action      From\n"
        "--                         ------      ----\n" + "\n".join(rules) + "\n\n"
    )


@needs_namespace(PKEXEC, UFW)
class UfwTest(unittest.TestCase):
    def setUp(self):
        self.fakes = Fakes(tools=())
        self.addCleanup(self.fakes.close)
        self.fakes.bind_ufw()
        self.fakes.routes(ON_LINK)
        self.record = self.fakes.state / "foamy-audio/firewall.json"

    def ufw(self, *args, env=None):
        return self.fakes.run("ufw", *args, env=env)

    def spawn_ufw(self, *args):
        process = self.fakes.spawn("ufw", *args)

        def end():
            if process.poll() is None:
                process.kill()
            if process.stdout and not process.stdout.closed:
                process.communicate()

        self.addCleanup(end)
        return process

    def pkexec_calls(self):
        calls = self.fakes.calls("pkexec")
        for call in calls:
            # Elevation always goes through the absolute pkexec path, in the C locale.
            self.assertEqual(call["path"], PKEXEC)
            self.assertEqual(call["lc_all"], "C")
        self.assertEqual(self.fakes.calls("ufw-direct"), [])
        return [[PKEXEC, *call["argv"][1:]] for call in calls]

    def verify(self, text, *peers, listing=None):
        self.fakes.queue("pkexec", text)
        if listing is not None:
            self.fakes.queue("pkexec", listing)
        args = []
        for peer in peers:
            args += ["--peer", peer]
        result = self.ufw("verify", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = reply(result)
        self.assertEqual(payload["details"], text.strip())
        return payload

    # ---- scope -------------------------------------------------------------

    def test_on_link_speaker_is_scoped_to_its_subnet_and_interface(self):
        self.fakes.queue("pkexec", EMPTY, "Rule added\nRule added (v6)\n")
        result = self.ufw("open", "--peer", "192.0.2.39")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            reply(result),
            {
                "state": "applied",
                "message": "Rules applied. Verify to check.",
                "details": "Rule added\nRule added (v6)",
                "rules": [LAN],
            },
        )
        ip = self.fakes.calls("ip")
        self.assertEqual(
            [call["argv"] for call in ip],
            [["ip", "-j", "route", "get", "192.0.2.39"], ["ip", "-j", "-4", "addr", "show", "dev", "wlan0"]],
        )
        self.assertEqual({call["lc_all"] for call in ip}, {"C"})
        self.assertEqual(self.pkexec_calls(), [ADDED, ALLOW])

    def test_routed_speaker_gets_a_single_address_rule(self):
        self.fakes.routes({"198.51.100.7": {"dst": "198.51.100.7", "gateway": "192.0.2.1", "dev": "wlan0"}})
        self.fakes.queue("pkexec", EMPTY, "")
        result = self.ufw("open", "--peer", "198.51.100.7")
        self.assertEqual(reply(result)["rules"], [{"interface": "wlan0", "network": "198.51.100.7/32"}])
        self.assertEqual(self.fakes.argvs("ip"), [["ip", "-j", "route", "get", "198.51.100.7"]])
        self.assertEqual(self.pkexec_calls()[-1][9], "198.51.100.7/32")

    def test_ipv6_speakers_use_the_v6_family_and_canonical_addresses(self):
        self.fakes.routes(
            {"2001:db8::7": {"dst": "2001:db8::7", "dev": "eth0@if3"}},
            [
                {
                    "ifname": "eth0",
                    "addr_info": [
                        {"family": "inet6", "local": "2001:db8::1", "prefixlen": 64},
                        {"family": "inet6", "local": "fe80::1", "prefixlen": 64},
                        {"family": "inet6", "prefixlen": 64},
                    ],
                }
            ],
        )
        self.fakes.queue("pkexec", EMPTY, "")
        result = self.ufw("open", "--peer", "2001:DB8:0:0::7")
        self.assertEqual(reply(result)["rules"], [{"interface": "eth0", "network": "2001:db8::/64"}])
        self.assertEqual(
            self.fakes.argvs("ip"),
            [["ip", "-j", "route", "get", "2001:db8::7"], ["ip", "-j", "-6", "addr", "show", "dev", "eth0"]],
        )

    def test_bad_addresses_and_interfaces_are_refused(self):
        result = self.ufw("open", "--peer", "192.0.2.39; rm -rf /")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result)["state"], "error")
        self.assertEqual(self.fakes.calls(), [])
        self.fakes.routes({"192.0.2.39": {"dst": "192.0.2.39", "dev": "wlan0 from any"}})
        result = self.ufw("open", "--peer", "192.0.2.39")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            reply(result),
            {
                "state": "error",
                "message": "Could not apply UFW rules.",
                "details": "No local interface reaches 192.0.2.39.",
            },
        )
        self.assertEqual(self.pkexec_calls(), [])

    def test_unreachable_speaker_reports_the_ip_error(self):
        result = self.ufw("verify", "--peer", "203.0.113.5")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            reply(result),
            {
                "state": "error",
                "message": "Could not complete the UFW check.",
                "details": "RTNETLINK answers: Network is unreachable",
            },
        )
        self.assertEqual(self.pkexec_calls(), [])

    def test_cli_refuses_non_address_peers(self):
        for peer in ("0.0.0.0/0", "192.0.2.039", "", "192.0.2.39 "):
            result = self.ufw("open", "--peer=" + peer)
            self.assertEqual(result.returncode, 1, peer)
            payload = reply(result)
            self.assertEqual(payload["state"], "error")
            self.assertEqual(payload["message"], "Could not apply UFW rules.")
            self.assertEqual(payload["details"], f"'{peer}' does not appear to be an IPv4 or IPv6 address")
        result = self.ufw("remove", "--peer", "nope")
        self.assertEqual(reply(result)["message"], "Could not remove UFW rules.")
        # The help option's spelling as a value is a value, not a request for the usage.
        for peer in ("-h", "--help"):
            result = self.ufw("verify", "--peer", peer)
            self.assertEqual(result.returncode, 1, peer)
            self.assertEqual(
                reply(result),
                {
                    "state": "error",
                    "message": "Could not complete the UFW check.",
                    "details": f"'{peer}' does not appear to be an IPv4 or IPv6 address",
                },
            )
        self.assertEqual(self.fakes.calls(), [])

    def test_help_prints_the_usage_only_in_an_option_position(self):
        for args in (("-h",), ("--help",), ("verify", "--help"), ("open", "--peer", "192.0.2.39", "-h")):
            result = self.ufw(*args)
            self.assertEqual(result.returncode, 0, args)
            self.assertEqual(
                result.stdout, "usage: foamy-audio-helper ufw {verify,open,remove} [--peer PEER] [--legacy]\n", args
            )
        self.assertEqual(self.fakes.calls(), [])

    # ---- open and remove ---------------------------------------------------

    def test_apply_adds_one_rule_per_network_and_records_it(self):
        self.fakes.queue("pkexec", EMPTY, "Rule added\n")
        result = self.ufw("open", "--peer", "192.0.2.39", "--peer", "192.0.2.40", "--peer", "192.0.2.39")
        self.assertEqual(reply(result)["state"], "applied")
        self.assertEqual(self.pkexec_calls(), [ADDED, ALLOW])
        self.assertEqual(json.loads(self.record.read_text()), {"rules": [TAGGED_LAN]})
        # Applying again does not duplicate the record.
        self.fakes.queue(
            "pkexec",
            HEADER + f"\nufw allow in on wlan0 from 192.0.2.0/24 to any port 6001:6002 proto udp comment '{TAG}'\n",
        )
        self.assertEqual(reply(self.ufw("open", "--peer", "192.0.2.39"))["state"], "applied")
        self.assertEqual(json.loads(self.record.read_text()), {"rules": [TAGGED_LAN]})

    def test_recreating_an_absent_legacy_rule_uses_the_current_user_tag(self):
        self.record.parent.mkdir(parents=True)
        self.record.write_text(json.dumps({"rules": [LAN]}))
        spec = "ufw allow in on wlan0 from 192.0.2.0/24 to any port 6001:6002 proto udp"
        self.fakes.queue("pkexec", HEADER + f"\n{spec} comment 'Foamy Audio AirPlay'\n")
        self.assertEqual(reply(self.ufw("open", "--peer", "192.0.2.39"))["state"], "applied")
        self.assertEqual(self.pkexec_calls(), [ADDED])
        self.assertEqual(json.loads(self.record.read_text())["rules"], [LAN])

        self.fakes.queue("pkexec", EMPTY, "Rule added\n", "Rule deleted\n")
        self.assertEqual(reply(self.ufw("open", "--peer", "192.0.2.39"))["state"], "applied")
        self.assertEqual(self.pkexec_calls()[-1], ALLOW)
        self.assertEqual(json.loads(self.record.read_text())["rules"], [TAGGED_LAN])
        self.assertEqual(reply(self.ufw("remove"))["state"], "removed")
        self.assertEqual(self.pkexec_calls()[-1], [PKEXEC, UFW, "delete", *ALLOW[2:]])

    def test_apply_records_each_network_once_in_order(self):
        self.fakes.routes({**ON_LINK, "198.51.100.7": {"dst": "198.51.100.7", "gateway": "192.0.2.1", "dev": "wlan0"}})
        self.record.parent.mkdir(parents=True)
        self.record.write_text(json.dumps({"rules": [{"interface": "eth0", "network": "10.0.0.0/8"}]}))
        self.fakes.queue("pkexec", EMPTY, "a\n", EMPTY, "b\n")
        result = self.ufw("open", "--peer", "198.51.100.7", "--peer", "192.0.2.39")
        routed = {"interface": "wlan0", "network": "198.51.100.7/32"}
        self.assertEqual(
            reply(result),
            {
                "state": "applied",
                "message": "Rules applied. Verify to check.",
                "details": "a\nb",
                "rules": [routed, LAN],
            },
        )
        self.assertEqual(
            json.loads(self.record.read_text()),
            {"rules": [{"interface": "eth0", "network": "10.0.0.0/8"}, {**routed, "userTagged": True}, TAGGED_LAN]},
        )

    def test_concurrent_apply_preserves_both_recorded_rules(self):
        self.fakes.routes({**ON_LINK, "198.51.100.7": {"dst": "198.51.100.7", "gateway": "192.0.2.1", "dev": "wlan0"}})
        self.fakes.queue("pkexec", EMPTY, {"hold": "first", "stdout": "Rule added\n"}, EMPTY, "Rule added\n")
        first = self.spawn_ufw("open", "--peer", "192.0.2.39")
        wait_until(lambda: len(self.fakes.calls("pkexec")) == 2, "first open reaches pkexec")
        second = self.spawn_ufw("open", "--peer", "198.51.100.7")
        lock = Path(str(self.record) + ".lock")
        wait_until(
            lambda: second.poll() is not None or waits_for_lock(second.pid, lock),
            "second open waits on the record lock or finishes",
        )
        waited = second.poll() is None
        pkexec_while_held = len(self.fakes.calls("pkexec"))
        self.fakes.release("first")
        first_out, first_err = first.communicate(timeout=60)
        second_out, second_err = second.communicate(timeout=60)
        self.assertEqual(first.returncode, 0, first_out + first_err)
        self.assertEqual(second.returncode, 0, second_out + second_err)
        routed = {"interface": "wlan0", "network": "198.51.100.7/32"}
        self.assertEqual(json.loads(self.record.read_text()), {"rules": [TAGGED_LAN, {**routed, "userTagged": True}]})
        self.assertTrue(waited, "second open ran before the first released the record lock")
        self.assertEqual(pkexec_while_held, 2)

    def test_failed_intent_write_never_opens_a_port(self):
        self.record.parent.mkdir(parents=True)
        self.record.parent.chmod(0o777)
        self.fakes.queue("pkexec", EMPTY)
        result = self.ufw("open", "--peer", "192.0.2.39")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(reply(result)["state"], "error")
        self.assertEqual(self.pkexec_calls(), [ADDED])
        self.assertFalse(self.record.exists())

    def test_interrupted_allow_can_remove_only_the_tagged_rule(self):
        self.fakes.queue("pkexec", EMPTY, {"stop_helper": True})
        result = self.ufw("open", "--peer", "192.0.2.39")
        self.assertNotEqual(result.returncode, 0)
        self.fakes.queue("pkexec", "Rule deleted\n")
        self.assertEqual(reply(self.ufw("remove"))["state"], "removed")
        self.assertEqual(self.pkexec_calls()[-1], [PKEXEC, UFW, "delete", *ALLOW[2:]])

    def check_pending_writer(self, first_args, next_args, old_rule=None):
        fake = self.fakes.fake
        self.fakes.script(
            self.fakes.pkexec,
            """#!{python} -I
import os, sys
assert sys.argv[1] == "/usr/bin/ufw"
os.execv(sys.argv[1], sys.argv[1:])
""",
        )
        self.fakes.script(self.fakes.ufw_trap, PENDING_UFW)
        if old_rule:
            self.record.parent.mkdir(parents=True)
            self.record.write_text(json.dumps({"rules": [old_rule]}))
            (fake / "rule-tag").write_text(TAG if old_rule.get("userTagged") else DELETE[-1])
        (fake / "hold-first").touch()
        first = self.spawn_ufw(*first_args)
        wait_until((fake / "writer-ready").exists, "the synthetic writer is pending")
        first.kill()
        first.wait(timeout=5)
        commands = fake / "commands"
        lock_path = Path(str(self.record) + ".lock")
        try:
            # An older helper also takes this flock before acting. Probe it
            # with the launcher gone and the writer definitely still pending.
            with lock_path.open("rb") as lock:
                with self.assertRaises(BlockingIOError, msg="writer lost its lock on launcher exit"):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = commands.read_text()
            second = self.spawn_ufw(*next_args)

            def opened_lock():
                # /proc/locks can hide a lock after its original owner exits.
                # The contender still has to open the same inode to wait on it.
                try:
                    return second.poll() is not None or any(
                        fd.samefile(lock_path) for fd in Path(f"/proc/{second.pid}/fd").iterdir()
                    )
                except FileNotFoundError:
                    return False

            wait_until(opened_lock, "retry opens the record lock while the first writer is pending")
            self.assertEqual(commands.read_text(), before)
        finally:
            self.fakes.release("writer")
        output, errors = second.communicate(timeout=15)
        self.assertEqual(second.returncode, 0, output + errors)
        return [[PKEXEC, UFW, *json.loads(line)] for line in commands.read_text().splitlines()]

    def test_remove_waits_for_an_interrupted_allow(self):
        commands = self.check_pending_writer(("open", "--peer", "192.0.2.39"), ("remove",))
        self.assertEqual(commands, [ADDED, ALLOW, [PKEXEC, UFW, "delete", *ALLOW[2:]]])
        self.assertFalse((self.fakes.fake / "rule-tag").exists())
        self.assertEqual(json.loads(self.record.read_text()), {"rules": []})

    def test_apply_waits_for_an_interrupted_tagged_delete(self):
        commands = self.check_pending_writer(("remove",), ("open", "--peer", "192.0.2.39"), TAGGED_LAN)
        self.assertEqual(commands, [[PKEXEC, UFW, "delete", *ALLOW[2:]], ADDED, ALLOW])
        self.assertEqual((self.fakes.fake / "rule-tag").read_text(), TAG)
        self.assertEqual(json.loads(self.record.read_text()), {"rules": [TAGGED_LAN]})

    def test_apply_recreates_an_interrupted_legacy_delete_with_the_user_tag(self):
        commands = self.check_pending_writer(("remove",), ("open", "--peer", "192.0.2.39"), LAN)
        self.assertEqual(commands, [DELETE, ADDED, ALLOW])
        self.assertEqual((self.fakes.fake / "rule-tag").read_text(), TAG)
        self.assertEqual(json.loads(self.record.read_text()), {"rules": [TAGGED_LAN]})

    def test_apply_ignores_command_text_inside_another_rules_comment(self):
        embedded = "ufw deny in on wlan0 from 192.0.2.0/24 to any port 6001:6002 proto udp"
        self.fakes.queue("pkexec", HEADER + f"\nufw allow 22 comment 'notes\n{embedded}\nend'\n", "Rule added")
        self.assertEqual(reply(self.ufw("open", "--peer", "192.0.2.39"))["state"], "applied")
        self.assertEqual(self.pkexec_calls(), [ADDED, ALLOW])

    def test_apply_leaves_an_existing_rule_with_another_owner(self):
        spec = "in on wlan0 from 192.0.2.0/24 to any port 6001:6002 proto udp"
        for action, comment in (
            ("allow", ""),
            ("deny", " comment 'office'"),
            ("allow", " comment 'Foamy Audio AirPlay uid 17'"),
        ):
            self.fakes.queue("pkexec", HEADER + f"\nufw {action} {spec}{comment}\n")
            result = self.ufw("open", "--peer", "192.0.2.39")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(reply(self.ufw("remove"))["state"], "none")
        self.assertEqual(self.pkexec_calls(), [ADDED] * 3)

    def test_apply_without_speakers_asks_for_nothing(self):
        result = self.ufw("open")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(reply(result), {"state": "nopeers", "message": "No AirPlay speakers found.", "details": ""})
        self.assertEqual(self.fakes.calls(), [])

    def test_damaged_record_blocks_apply_and_remove_before_authorization(self):
        self.record.parent.mkdir(parents=True)
        for data in (b"{", b"{}", b'{"rules":{}}', json.dumps({"rules": [LAN, {}]}).encode(), b" " * (1 << 20) + b"0"):
            self.record.write_bytes(data)
            for args in (("open", "--peer", "192.0.2.39"), ("remove", "--legacy")):
                with self.subTest(size=len(data), args=args):
                    result = self.ufw(*args)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(reply(result)["state"], "error")
                    self.assertEqual(self.pkexec_calls(), [])
                    self.assertEqual(self.record.read_bytes(), data)

    def test_firewall_writer_inherits_a_lock_open_for_writing(self):
        # Exclusive flock on NFS needs write access. Exercise the inherited
        # descriptor without changing its contents or requiring an NFS mount.
        self.fakes.script(
            self.fakes.pkexec,
            """#!{python} -I
import os, sys
if sys.argv[2:] == ["show", "added"]:
    print("Added user rules (see 'ufw status' for running firewall):")
    print("(None)")
else:
    assert os.read(0, 1) == b""
    os.write(0, b"")
""",
        )
        for args in (("open", "--peer", "192.0.2.39"), ("remove",)):
            result = self.ufw(*args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_invalid_writer_lock_preserves_record_without_authorization(self):
        self.record.parent.mkdir(parents=True)
        original = json.dumps({"rules": [LAN]}).encode()
        self.record.write_bytes(original)
        lock = Path(str(self.record) + ".lock")
        for contents, mode in ((b"unexpected input", 0o600), (b"", 0o666)):
            with self.subTest(contents=contents, mode=mode):
                lock.write_bytes(contents)
                lock.chmod(mode)
                result = self.ufw("remove")
                self.assertEqual(reply(result)["state"], "error")
                self.assertEqual(self.pkexec_calls(), [])
                self.assertEqual(self.record.read_bytes(), original)
                self.assertEqual(lock.read_bytes(), contents)

    def test_rule_record_that_others_can_change_cannot_authorize_removal(self):
        self.record.parent.mkdir(parents=True)
        self.record.write_text(json.dumps({"rules": [LAN]}))
        self.record.chmod(0o666)
        result = self.ufw("remove")
        self.assertEqual(reply(result)["state"], "error")
        self.assertEqual(self.pkexec_calls(), [])
        self.assertEqual(json.loads(self.record.read_text()), {"rules": [LAN]})

    def test_remove_deletes_recorded_and_legacy_rules(self):
        self.record.parent.mkdir(parents=True)
        self.record.write_text(json.dumps({"rules": [LAN]}))
        self.fakes.queue("pkexec", "Rule deleted\n", "Rule deleted\nRule deleted (v6)\n")
        result = self.ufw("remove", "--legacy")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            reply(result),
            {
                "state": "removed",
                "message": "Rules removed.",
                "details": "Rule deleted\nRule deleted\nRule deleted (v6)",
            },
        )
        self.assertEqual(self.pkexec_calls(), [DELETE, LEGACY_DELETE])
        self.assertEqual(json.loads(self.record.read_text()), {"rules": []})
        result = self.ufw("remove")
        self.assertEqual(reply(result), {"state": "none", "message": "No Foamy Audio rules to remove.", "details": ""})
        self.assertEqual(len(self.pkexec_calls()), 2)

    def test_legacy_rule_alone_is_removed_without_a_record(self):
        self.fakes.queue("pkexec", "Could not delete non-existent rule\n")
        result = self.ufw("remove", "--legacy")
        self.assertEqual(reply(result)["state"], "removed")
        self.assertEqual(self.pkexec_calls(), [LEGACY_DELETE])
        self.assertFalse(self.record.exists())

    def test_failed_delete_keeps_the_record_for_a_retry(self):
        self.record.parent.mkdir(parents=True)
        self.record.write_text(json.dumps({"rules": [LAN]}))
        self.fakes.queue("pkexec", {"code": 126})
        result = self.ufw("remove")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            reply(result), {"state": "error", "message": "Could not remove UFW rules.", "details": CANCELLED}
        )
        self.assertEqual(json.loads(self.record.read_text()), {"rules": [LAN]})

    def test_cli_cancellation_reports_an_error_without_claiming_success(self):
        self.fakes.queue("pkexec", {"code": 127, "stderr": "Not authorized\n"})
        result = self.ufw("open", "--peer", "192.0.2.39")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            reply(result), {"state": "error", "message": "Could not apply UFW rules.", "details": CANCELLED}
        )
        # No verification follows: one authorization prompt, then the error.
        self.assertEqual(self.pkexec_calls(), [ADDED])
        self.assertFalse(self.record.exists())

    def test_ufw_failure_reports_its_output(self):
        self.fakes.queue("pkexec", {"code": 1, "stdout": "partial\n", "stderr": "ERROR: Bad port\n"})
        result = self.ufw("open", "--peer", "192.0.2.39")
        self.assertEqual(reply(result)["details"], "ERROR: Bad port")
        self.fakes.queue("pkexec", {"code": 1, "stdout": " only stdout \n"})
        self.assertEqual(reply(self.ufw("verify"))["details"], "only stdout")
        self.fakes.queue("pkexec", {"code": 1})
        self.assertEqual(reply(self.ufw("verify"))["details"], "UFW failed.")

    def test_record_goes_under_home_without_xdg_state_home(self):
        # Most sessions have no XDG_STATE_HOME (empty counts as unset): the
        # record that Remove later reads must land under ~/.local/state.
        self.fakes.queue("pkexec", EMPTY, "")
        result = self.ufw("open", "--peer", "192.0.2.39", env={"XDG_STATE_HOME": ""})
        self.assertEqual(reply(result)["state"], "applied", result.stderr)
        record = self.fakes.home / ".local/state/foamy-audio/firewall.json"
        self.assertEqual(json.loads(record.read_text()), {"rules": [TAGGED_LAN]})
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.record.exists())

    # ---- verify ------------------------------------------------------------

    def test_status_runs_system_ufw_in_the_c_locale(self):
        self.verify("Status: inactive\n")
        self.assertEqual(self.pkexec_calls(), [STATUS])

    def test_inactive_and_unrecognized_status(self):
        self.assertEqual(
            self.verify("Status: inactive"),
            {"state": "inactive", "message": "UFW is inactive.", "details": "Status: inactive", "legacy": False},
        )
        self.fakes.queue("pkexec", "permission denied")
        result = self.ufw("verify")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            reply(result),
            {
                "state": "error",
                "message": "Could not complete the UFW check.",
                "details": "UFW returned an unrecognized status.",
            },
        )

    def test_scoped_rule_covering_the_speaker_is_open(self):
        text = status("6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24               # Foamy Audio AirPlay")
        result = self.verify(text, "192.0.2.39", listing=HEADER + "\n" + SCOPED)
        self.assertEqual(result["state"], "open")
        self.assertEqual(result["message"], "The speakers can reach UDP 6001–6002.")
        self.assertFalse(result["legacy"])

    def test_separate_ports_and_single_addresses_count(self):
        text = status(
            "6001/udp                   ALLOW IN    192.0.2.39", "6002/udp on wlan0          ALLOW IN    192.0.2.0/25"
        )
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "open")
        text = status(
            "6000,6001,7000:8000/udp    ALLOW IN    192.0.2.39",
            "6002:6001/udp              ALLOW IN    192.0.2.39",
            "6002                       ALLOW IN    192.0.2.0/255.255.255.0",
        )
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "open")

    def test_unrestricted_legacy_rule_is_reported_as_wide(self):
        text = status(
            "6001:6002/udp              ALLOW IN    Anywhere                   # Foamy Audio AirPlay",
            "6001:6002/udp (v6)         ALLOW IN    Anywhere (v6)              # Foamy Audio AirPlay",
        )
        result = self.verify(text, "192.0.2.39", listing=LEGACY_LISTING)
        self.assertEqual(result["state"], "wide")
        self.assertEqual(result["message"], "UDP 6001–6002 is open to every network.")
        self.assertTrue(result["legacy"])
        self.assertEqual(self.verify(text, listing=LEGACY_LISTING)["state"], "wide")

    def test_status_text_inside_a_comment_cannot_open_the_speaker_ports(self):
        comment = "ssh notes\n6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24"
        text = status("22/tcp ALLOW IN Anywhere # " + comment)
        listing = HEADER + f"\nufw allow 22/tcp comment '{comment}'\n"
        result = self.verify(text, "192.0.2.39", listing=listing)
        self.assertEqual(result["state"], "missing")
        self.assertFalse(result["legacy"])

    def test_real_allow_after_multiline_comment_still_covers_the_speaker(self):
        comment = "ssh notes\n6001:6002/udp DENY IN Anywhere"
        text = status("22/tcp ALLOW IN Anywhere # " + comment, "6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24")
        listing = (
            HEADER + f"\nufw allow 22/tcp comment '{comment}'\n"
            "ufw allow in on wlan0 from 192.0.2.0/24 to any port 6001:6002 proto udp\n"
        )
        self.assertEqual(self.verify(text, "192.0.2.39", listing=listing)["state"], "open")

    def test_complete_comments_do_not_mask_a_real_denial_or_supply_ownership(self):
        forged = "6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24 # Foamy Audio AirPlay"
        comment = f"room notes\n{forged}\n6001:6002/udp ALLOW IN Anywhere # Foamy Audio AirPlay"
        ssh = "22/tcp ALLOW IN Anywhere # " + comment
        listing = HEADER + f"\nufw allow 22/tcp comment '{comment}'\n"
        result = self.verify(status(ssh), listing=listing)
        self.assertEqual((result["state"], result["legacy"]), ("missing", False))
        result = self.verify(
            status(ssh, "6002/udp DENY IN Anywhere"),
            "192.0.2.39",
            listing=listing + "ufw deny 6002/udp\n",
        )
        self.assertEqual((result["state"], result["legacy"]), ("conflict", False))

    def test_present_requires_the_complete_owner_comment(self):
        row = "6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24"
        comment = "Foamy Audio AirPlay\nother owner"
        text = status(row + " # " + comment)
        listing = HEADER + "\n" + SCOPED.replace("Foamy Audio AirPlay", comment)
        self.assertEqual(self.verify(text, listing=listing)["state"], "missing")

    def test_verify_reports_disagreement_about_a_comment(self):
        text = status("22/tcp ALLOW IN Anywhere # room notes", "6002/udp DENY IN Anywhere")
        self.fakes.queue("pkexec", text, HEADER + "\nufw allow 22/tcp comment 'room notes\nchanged'\n")
        result = self.ufw("verify")
        self.assertEqual(result.returncode, 1)
        self.assertIn("do not agree", reply(result)["details"])

    def test_shorter_configured_comment_cannot_turn_its_tail_into_a_rule(self):
        text = status("22/tcp ALLOW IN Anywhere # room notes", "6002/udp DENY IN Anywhere")
        self.fakes.queue("pkexec", text, HEADER + "\nufw allow 22/tcp comment 'room notes'\n")
        result = self.ufw("verify")
        self.assertEqual(result.returncode, 1)
        self.assertIn("do not agree", reply(result)["details"])

    def test_one_uncommented_command_cannot_confirm_two_different_rules(self):
        text = status(
            "22/tcp ALLOW IN Anywhere # room notes",
            "6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24",
            "443/tcp ALLOW IN Anywhere",
        )
        listing = HEADER + "\nufw allow 22/tcp comment 'room notes'\nufw allow 443/tcp\n"
        self.fakes.queue("pkexec", text, listing)
        result = self.ufw("verify", "--peer", "192.0.2.39")
        self.assertEqual(result.returncode, 1)
        self.assertIn("do not agree", reply(result)["details"])

    def test_comment_with_empty_first_line_keeps_its_rule_boundary(self):
        comment = "\n6002/udp DENY IN Anywhere"
        text = status("22/tcp ALLOW IN Anywhere # " + comment, "6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24")
        listing = (
            HEADER + f"\nufw allow 22/tcp comment '{comment}'\n"
            "ufw allow in on wlan0 from 192.0.2.0/24 to any port 6001:6002 proto udp\n"
        )
        self.assertEqual(self.verify(text, "192.0.2.39", listing=listing)["state"], "open")

    def test_quoted_app_and_adjacent_legacy_rule_keep_their_own_comments(self):
        row = "6001:6002/udp ALLOW IN Anywhere # Foamy Audio AirPlay"
        comment = 'Foamy Audio AirPlay\n6002/udp DENY IN Anywhere # "guest"'
        other = "22/tcp (Living DENY IN Room) ALLOW IN Anywhere # " + comment
        app = f"ufw allow 'Living DENY IN Room' comment '{comment}'\n"
        for text, listing in (
            (status(other, row), HEADER + "\n" + app + LEGACY_LISTING.split("\n", 1)[1]),
            (status(row, other), LEGACY_LISTING + app),
        ):
            with self.subTest(text=text):
                result = self.verify(text, listing=listing)
                self.assertEqual((result["state"], result["legacy"]), ("wide", True))

    def test_legacy_and_relabelled_ip_families_with_a_shared_first_line(self):
        tag = "Foamy Audio AirPlay"
        note = tag + "\n6002/udp DENY IN Anywhere"
        for v4, v6 in ((tag, note), (note, tag)):
            with self.subTest(v4=v4):
                text = status(
                    "6001:6002/udp ALLOW IN Anywhere # " + v4,
                    "6001:6002/udp (v6) ALLOW IN Anywhere (v6) # " + v6,
                )
                listing = HEADER + "".join(f"\nufw allow 6001:6002/udp comment '{comment}'" for comment in (v4, v6))
                result = self.verify(text, listing=listing)
                self.assertEqual((result["state"], result["legacy"]), ("wide", True))

    def test_dual_stack_rules_can_share_a_comment_first_line(self):
        short = "room notes"
        long = short + "\nliving room\n6002/udp DENY IN Anywhere"
        listing = HEADER + f"\nufw allow 22/tcp comment '{short}'\nufw allow 443/tcp comment '{long}'"
        text = status(
            f"22/tcp ALLOW IN Anywhere # {short}",
            f"443/tcp ALLOW IN Anywhere # {long}",
            f"22/tcp (v6) ALLOW IN Anywhere (v6) # {short}",
            f"443/tcp (v6) ALLOW IN Anywhere (v6) # {long}",
        )
        self.assertEqual(self.verify(text, "192.0.2.39", listing=listing)["state"], "missing")

    def test_ambiguous_comments_in_disagreeing_reports_return_an_error(self):
        short = "room notes"
        long = short + "\n6002/udp DENY IN Anywhere"
        # The second report no longer contains the separate 443/tcp rule.
        text = status(
            f"22/tcp ALLOW IN Anywhere # {long}",
            f"443/tcp ALLOW IN Anywhere # {short}",
            f"22/tcp (v6) ALLOW IN Anywhere (v6) # {short}",
        )
        listing = HEADER + f"\nufw allow 22/tcp comment '{long}'\nufw allow 25/tcp comment '{short}'"
        self.fakes.queue("pkexec", text, listing)
        result = self.ufw("verify")
        self.assertEqual(result.returncode, 1)
        self.assertIn("rule boundaries", reply(result)["details"])

    def test_multiline_comment_cannot_authorize_legacy_removal(self):
        row = "6001:6002/udp    ALLOW IN    Anywhere    # Foamy Audio AirPlay"
        text = status(row + "\n(living room)")
        listing = HEADER + "\nufw allow 6001:6002/udp comment 'Foamy Audio AirPlay\n(living room)'\n"
        result = self.verify(text, listing=listing)
        self.assertFalse(result["legacy"])
        self.assertEqual(result["state"], "wide")
        self.assertEqual(self.pkexec_calls(), [STATUS, ADDED])

        # A real legacy rule can follow an unrelated multiline comment.
        both_rules = listing + "ufw allow 6001:6002/udp comment 'Foamy Audio AirPlay'\n"
        result = self.verify(status(row + "\n(living room)", row), listing=both_rules)
        self.assertTrue(result["legacy"])

    def test_failed_legacy_confirmation_reports_the_listing_error(self):
        self.fakes.queue(
            "pkexec",
            status("6001:6002/udp ALLOW IN Anywhere # Foamy Audio AirPlay"),
            HEADER + "\nufw allow 22 comment 'unfinished",
        )
        result = self.ufw("verify")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unrecognized rule listing", reply(result)["details"])

    def test_legacy_removal_requires_the_original_unrestricted_rule(self):
        for destination, action, comment in (
            ("6001:6002/udp on wlan0", "ALLOW", TAG),
            ("6001:6002/udp", "ALLOW", TAG),
            ("6001:6002/udp on wlan0", "ALLOW", "Foamy Audio AirPlay"),
            ("6001/udp", "ALLOW", "Foamy Audio AirPlay"),
            ("6001:6002/udp", "DENY", "Foamy Audio AirPlay"),
            ("6001:6002/udp", "ALLOW", " Foamy Audio AirPlay"),
            ("6001:6002/udp", "ALLOW", "Foamy Audio AirPlay "),
            ("6001:6002/udp", "ALLOW", "Foamy Audio AirPlay\vnote"),
        ):
            with self.subTest(destination=destination, action=action, comment=comment):
                text = status(f"{destination}    {action} IN    Anywhere    # {comment}")
                spec = destination
                if destination.endswith(" on wlan0"):
                    spec = "in on wlan0 to any port 6001:6002 proto udp"
                listing = HEADER + f"\nufw {action.lower()} {spec} comment '{comment}'"
                self.assertFalse(self.verify(text, "192.0.2.39", listing=listing)["legacy"])

    def test_wide_rule_is_reported_even_next_to_a_scoped_rule(self):
        # An upgrade that applied the scoped rule but kept the 1.0 rule is still open everywhere.
        text = status(
            "6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24               # Foamy Audio AirPlay",
            "6001:6002/udp              ALLOW IN    Anywhere                   # Foamy Audio AirPlay",
            "6001:6002/udp (v6)         ALLOW IN    Anywhere (v6)              # Foamy Audio AirPlay",
        )
        result = self.verify(text, "192.0.2.39", listing=LEGACY_LISTING + SCOPED)
        self.assertEqual(result["state"], "wide")
        self.assertTrue(result["legacy"])
        self.assertEqual(self.verify(text, listing=LEGACY_LISTING + SCOPED)["state"], "wide")
        # A wide rule for another interface still exposes the ports there.
        text = status(
            "6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24", "6001:6002/udp on eth0       ALLOW IN    Anywhere"
        )
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "wide")
        self.assertFalse(self.verify(text, "192.0.2.39")["legacy"])

    def test_rules_for_another_network_or_interface_do_not_cover(self):
        for rule in (
            "6001:6002/udp on eth0       ALLOW IN    192.0.2.0/24",
            "6001:6002/udp              ALLOW IN    198.51.100.0/24",
            "6001:6002/udp (v6)         ALLOW IN    Anywhere (v6)",
            "6001:6002/udp              ALLOW IN    2001:db8::/32",
            "192.0.2.10 6001:6002/udp   ALLOW IN    192.0.2.0/24",
            "6001:6002/udp              ALLOW IN    not-a-network",
            "6001:6002/udp              ALLOW FWD   192.0.2.0/24",
        ):
            with self.subTest(rule=rule):
                self.assertEqual(self.verify(status(rule), "192.0.2.39")["state"], "missing")

    def test_every_speaker_must_be_covered(self):
        text = status("6001:6002/udp on wlan0      ALLOW IN    192.0.2.39")
        self.assertEqual(self.verify(text, "192.0.2.39", "192.0.2.40")["state"], "missing")
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "open")

    def test_logged_rules_still_determine_speaker_access(self):
        allow = "6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24"
        for flag in ("log", "log-all"):
            with self.subTest(flag=flag, action="allow"):
                result = self.verify(status(allow + f"    ({flag})"), "192.0.2.39")
                self.assertEqual(result["state"], "open")
            with self.subTest(flag=flag, action="deny"):
                deny = f"6001:6002/udp DENY IN Anywhere    ({flag})"
                self.assertEqual(self.verify(status(deny, allow), "192.0.2.39")["state"], "conflict")

    def test_protocol_and_application_profile_rows_cover_the_speaker_ports(self):
        allow = "6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24"
        for rule, expected in (
            ("Anywhere/udp DENY IN Anywhere/udp", "conflict"),
            ("Anywhere DENY IN 192.0.2.0/24/udp", "conflict"),
            ("6001:6002/udp (Studio Audio) DENY IN Anywhere", "conflict"),
            ("6001:6002/udp (Music on LAN) on wlan0 DENY IN Anywhere", "conflict"),
            ("Anywhere/tcp DENY IN Anywhere/tcp", "open"),
            ("6001:6002/tcp (Studio Audio) DENY IN Anywhere", "open"),
            ("6001:6002/udp (Studio Audio) on eth0 DENY IN Anywhere", "open"),
        ):
            with self.subTest(rule=rule):
                self.assertEqual(self.verify(status(rule + " (log)", allow), "192.0.2.39")["state"], expected)
        profile = "6001:6002/udp (Studio Audio) on wlan0 ALLOW IN 192.0.2.0/24 (log-all)"
        self.assertEqual(self.verify(status(profile), "192.0.2.39")["state"], "open")

    def test_address_only_denies_and_v6_named_profiles(self):
        self.fakes.routes({**ON_LINK, "2001:db8::7": {"dst": "2001:db8::7", "dev": "wlan0"}})
        for peer, scope, target, source in (
            ("192.0.2.39", "192.0.2.0/24", "192.0.2.1/udp", "Anywhere"),
            ("2001:db8::7", "2001:db8::/64", "2001:db8::1/udp", "Anywhere (v6)"),
            ("192.0.2.39", "192.0.2.0/24", "6001:6002/udp (v6)", "Anywhere"),
        ):
            with self.subTest(target=target):
                allow = f"6001:6002/udp on wlan0 ALLOW IN {scope}"
                deny = f"{target} on wlan0 DENY IN {source} (log)"
                self.assertEqual(self.verify(status(deny, allow), peer)["state"], "conflict")
        self.assertEqual(self.verify(status("::1/udp ALLOW IN Anywhere (v6)"), "2001:db8::7")["state"], "missing")

    def test_expanded_ipv4_profile_named_v6_matches_one_configured_rule(self):
        listing = HEADER + "\nufw deny v6 comment 'studio'\n"
        rows = [f"{port}/udp (v6) DENY IN Anywhere # studio" for port in (6001, 6002)]
        result = self.verify(status(*rows), "192.0.2.39", listing=listing)
        self.assertEqual(result["state"], "conflict")
        self.assertFalse(result["legacy"])

    def test_expanded_v6_profile_with_explicit_address_or_paired_profiles(self):
        self.fakes.routes({**ON_LINK, "2001:db8::7": {"dev": "wlan0"}})
        for spec, row, peer in (
            ("to 2001:db8::1 app v6", "2001:db8::1 {port}/udp (v6) DENY IN Anywhere (v6)", "2001:db8::7"),
            ("from 2001:db8::/64 app v6", "Anywhere (v6) DENY IN 2001:db8::/64 {port}/udp (v6)", "2001:db8::7"),
            ("from any app v6 to any app v6", "{port}/udp (v6) DENY IN {port}/udp (v6)", "192.0.2.39"),
        ):
            with self.subTest(spec=spec):
                listing = HEADER + f"\nufw deny {spec} comment 'studio'\n"
                rows = [row.format(port=port) + " # studio" for port in (6001, 6002)]
                self.assertEqual(self.verify(status(*rows), peer, listing=listing)["state"], "conflict")

    def test_profile_expansion_preserves_networks_across_ufw_reads(self):
        self.fakes.routes({"2001:db8::7": {"dev": "wlan0"}})
        for endpoint in ("from", "to"):
            with self.subTest(endpoint=endpoint):
                rows = []
                commands = []
                for subnet in ("2001:db8::/64", "2001:db8:1::/64"):
                    commands.append(f"ufw deny {endpoint} {subnet} app v6 comment 'studio'")
                    for port in (6001, 6002):
                        field = f"{subnet} {port}/udp (v6)"
                        dest, source = (field, "Anywhere (v6)") if endpoint == "to" else ("Anywhere (v6)", field)
                        rows.append(f"{dest} DENY IN {source} # studio")
                listing = HEADER + "\n" + "\n".join(commands) + "\n"
                self.assertEqual(self.verify(status(*rows), "2001:db8::7", listing=listing)["state"], "conflict")
                self.fakes.queue("pkexec", status(*rows), HEADER + "\n" + commands[1] + "\n")
                result = self.ufw("verify", "--peer", "2001:db8::7")
                self.assertEqual(result.returncode, 1)
                self.assertIn("do not agree", reply(result)["details"])

    def test_source_port_restrictions_affect_denies_and_do_not_guarantee_access(self):
        allow = "6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24"
        for source, expected in (
            ("192.0.2.0/24 1024:65535/udp", "conflict"),
            ("1024:65535/udp", "conflict"),
            ("6001:6002/udp (Studio Audio)", "conflict"),
            ("6001:6002/udp (v6)", "conflict"),
            ("198.51.100.0/24 1024:65535/udp", "open"),
            ("6001:6002/tcp (Studio Audio)", "open"),
        ):
            with self.subTest(source=source):
                deny = f"Anywhere DENY IN {source}"
                self.assertEqual(self.verify(status(deny, allow), "192.0.2.39")["state"], expected)
                limited = f"Anywhere ALLOW IN {source}"
                self.assertEqual(self.verify(status(limited), "192.0.2.39")["state"], "missing")

    def test_ipv6_deny_with_distinct_endpoint_ports_only_applies_to_ipv6(self):
        self.fakes.routes({**ON_LINK, "2001:db8::7": {"dev": "wlan0"}})
        rules = status(
            "6001:6002/udp (v6) on wlan0 DENY IN 1024:65535/udp (v6) (log)",
            "6001:6002/udp on wlan0 ALLOW IN 192.0.2.0/24",
            "6001:6002/udp on wlan0 ALLOW IN 2001:db8::/64",
        )
        for peer, expected in (("192.0.2.39", "open"), ("2001:db8::7", "conflict")):
            with self.subTest(peer=peer):
                self.assertEqual(self.verify(rules, peer)["state"], expected)

    def test_route_requires_a_string_interface_and_valid_gateway(self):
        for invalid in ({"dev": None}, {"dev": True}, {"dev": 42}, {"dev": "wlan0", "gateway": False}):
            with self.subTest(route=invalid):
                self.fakes.routes({"192.0.2.39": invalid})
                result = self.ufw("open", "--peer", "192.0.2.39")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.pkexec_calls(), [])
        for empty in (None, ""):
            with self.subTest(gateway=empty):
                self.fakes.routes({"192.0.2.39": {"dev": "wlan0", "gateway": empty}})
                self.fakes.queue("pkexec", EMPTY, "Rule added")
                self.assertEqual(reply(self.ufw("open", "--peer", "192.0.2.39"))["rules"], [LAN])

    def test_logged_ipv6_wide_rule_does_not_offer_the_unlogged_delete(self):
        text = status("6001:6002/udp (v6) ALLOW IN Anywhere (v6)    (log-all) # Foamy Audio AirPlay")
        listing = HEADER + "\nufw allow log-all 6001:6002/udp comment 'Foamy Audio AirPlay'\n"
        result = self.verify(text, listing=listing)
        self.assertEqual(result["state"], "wide")
        self.assertFalse(result["legacy"])

    def test_blocking_rule_prevents_success_claim(self):
        text = status(
            "6002/udp                   DENY IN     192.0.2.0/24", "6001:6002/udp on wlan0     ALLOW IN    192.0.2.0/24"
        )
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "conflict")
        # A deny for another network does not affect these speakers.
        text = status(
            "6002/udp                   DENY IN     198.51.100.0/24",
            "6001:6002/udp on wlan0     ALLOW IN    192.0.2.0/24",
        )
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "open")
        # A limit or reject with a destination address still counts as blocking.
        text = status(
            "192.0.2.10 6001/udp        LIMIT IN    Anywhere", "6001:6002/udp on wlan0     ALLOW IN    192.0.2.0/24"
        )
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "conflict")
        self.assertEqual(
            self.verify(status("6001/udp REJECT IN Anywhere"))["message"], "A blocking UFW rule may affect AirPlay."
        )

    def test_tcp_and_output_rules_do_not_satisfy_udp_input(self):
        text = status(
            "6001:6002/tcp              ALLOW IN    192.0.2.0/24", "6001:6002/udp              ALLOW OUT   192.0.2.0/24"
        )
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "missing")

    def test_anywhere_destination_and_bare_ports_cover(self):
        text = status(
            "Anywhere on wlan0          ALLOW IN    192.0.2.0/24", "6001:6002                  ALLOW IN    192.0.2.0/24"
        )
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "open")

    def test_without_speakers_owned_rules_are_reported(self):
        text = status("6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24               # Foamy Audio AirPlay")
        payload = self.verify(text, listing=HEADER + "\n" + SCOPED)
        self.assertEqual(payload["state"], "present")
        self.assertEqual(payload["message"], "A Foamy Audio rule exists. Find speakers to check it.")
        missing = self.verify(status())
        self.assertEqual(missing["state"], "missing")
        self.assertEqual(missing["message"], "No rule lets the speakers reach UDP 6001–6002.")

    def test_verify_resolves_each_speaker_interface(self):
        self.fakes.routes(
            {"192.0.2.39": {"dst": "192.0.2.39", "dev": "wlan0"}, "192.0.2.41": {"dst": "192.0.2.41", "dev": "eth1"}},
            [{"ifname": "x", "addr_info": [{"local": "192.0.2.10", "prefixlen": 24}]}],
        )
        text = status("6001:6002/udp on wlan0      ALLOW IN    192.0.2.0/24")
        self.assertEqual(self.verify(text, "192.0.2.39")["state"], "open")
        self.assertEqual(self.verify(text, "192.0.2.41")["state"], "missing")
        self.assertEqual(
            self.fakes.argvs("ip")[-2:],
            [["ip", "-j", "route", "get", "192.0.2.41"], ["ip", "-j", "-4", "addr", "show", "dev", "eth1"]],
        )


if __name__ == "__main__":
    unittest.main()
