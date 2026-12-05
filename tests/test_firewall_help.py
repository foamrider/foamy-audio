"""Black-box tests of `firewall-help` (see blackbox.py): the UFW commands the
helper suggests, as text. `ip` is a fake; the record of earlier rules lives in
a temporary XDG_STATE_HOME. The last class proves that no helper command runs
a tool that elevates or touches the firewall."""

import fcntl
import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from blackbox import ELEVATION, WLAN, Fakes, needs_namespace, reply

USAGE = "usage: foamy-audio-helper firewall-help [--peer ADDRESS]... | --forget --revision REVISION"
ON_LINK = {
    "192.0.2.39": {"dst": "192.0.2.39", "dev": "wlan0", "prefsrc": "192.0.2.10"},
    "192.0.2.40": {"dst": "192.0.2.40", "dev": "wlan0"},
}
ROUTED = {
    "198.51.100.7": {"dst": "198.51.100.7", "gateway": "192.0.2.1", "dev": "wlan0"},
    # Behind a gateway although its address is inside wlan0's subnet.
    "192.0.2.77": {"dst": "192.0.2.77", "gateway": "192.0.2.1", "dev": "wlan0"},
    # The same through a next hop of the other family: iproute2 prints `via`.
    "192.0.2.78": {"dst": "192.0.2.78", "via": {"family": "inet6", "host": "fe80::1"}, "dev": "wlan0"},
}
LAN = {"interface": "wlan0", "network": "192.0.2.0/24"}
LEGACY = "Foamy Audio AirPlay"


def rule(interface, network):
    return f"in on {interface} proto udp from {network} to any port 6001:6002"


def allow(interface, network, comment=LEGACY):
    """One entry of the reply's `commands`."""
    command = f"sudo ufw allow {rule(interface, network)} comment '{comment}'"
    return {"interface": interface, "network": network, "command": command}


def delete(interface, network, comment):
    """One entry of the reply's `record.commands`."""
    command = f"sudo ufw delete allow {rule(interface, network)} comment '{comment}'"
    return {"interface": interface, "network": network, "command": command}


class FirewallHelpCase(unittest.TestCase):
    def setUp(self):
        self.fakes = Fakes(tools=())
        self.addCleanup(self.fakes.close)
        self.fakes.routes({**ON_LINK, **ROUTED})
        self.record = self.fakes.state / "foamy-audio/firewall.json"
        self.no_record = {"state": "none", "path": str(self.record), "details": "", "revision": "", "commands": []}

    def help(self, *peers):
        args = []
        for peer in peers:
            args += ["--peer", peer]
        return self.fakes.run("firewall-help", *args)

    def revision(self):
        """The revision the helper shows for the record now."""
        return reply(self.help())["record"]["revision"]

    def forget(self, revision):
        return self.fakes.run("firewall-help", "--forget", "--revision", revision)

    def write_lock(self, text=""):
        """The lock file of the earlier versions (mode 0600, like the record)."""
        lock = Path(str(self.record) + ".lock")
        lock.write_text(text)
        lock.chmod(0o600)
        return lock

    def write_record(self, payload, mode=0o600):
        self.record.parent.mkdir(parents=True, exist_ok=True)
        text = payload if isinstance(payload, str) else json.dumps(payload)
        self.record.write_text(text)
        self.record.chmod(mode)
        return text


class CommandTest(FirewallHelpCase):
    def test_a_speaker_on_the_local_subnet_gets_a_command_for_that_subnet(self):
        result = self.help("192.0.2.39")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            reply(result),
            {"state": "ok", "details": "", "commands": [allow("wlan0", "192.0.2.0/24")], "record": self.no_record},
        )
        ip = self.fakes.calls()
        self.assertEqual(
            [call["argv"] for call in ip],
            [["ip", "-j", "route", "get", "192.0.2.39"], ["ip", "-j", "-4", "addr", "show", "dev", "wlan0"]],
        )
        self.assertEqual({call["lc_all"] for call in ip}, {"C"})

    def test_one_command_per_network_of_the_speakers(self):
        cases = [
            (
                "several speakers on one network",
                ["192.0.2.39", "192.0.2.40", "192.0.2.39"],
                [("wlan0", "192.0.2.0/24")],
            ),
            ("a routed speaker: its own address", ["198.51.100.7"], [("wlan0", "198.51.100.7/32")]),
            ("a routed speaker inside the subnet: still its own address", ["192.0.2.77"], [("wlan0", "192.0.2.77/32")]),
            ("routed through an IPv6 next hop, inside the subnet", ["192.0.2.78"], [("wlan0", "192.0.2.78/32")]),
            (
                "two networks, in the order found",
                ["198.51.100.7", "192.0.2.39", "192.0.2.40"],
                [("wlan0", "198.51.100.7/32"), ("wlan0", "192.0.2.0/24")],
            ),
        ]
        for label, peers, scopes in cases:
            with self.subTest(label):
                result = self.help(*peers)
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = reply(result)
                self.assertEqual(payload["state"], "ok")
                self.assertEqual(payload["commands"], [allow(*scope) for scope in scopes])

    def test_overlapping_networks_give_the_most_specific_one_and_never_every_address(self):
        wide = {"family": "inet", "local": "192.0.2.10", "prefixlen": 16}
        narrow = {"family": "inet", "local": "192.0.2.11", "prefixlen": 24}
        every = {"family": "inet", "local": "192.0.2.12", "prefixlen": 0}
        cases = [
            ([narrow, wide], "192.0.2.0/24"),
            ([wide, narrow], "192.0.2.0/24"),
            ([every, wide], "192.0.0.0/16"),
            ([wide, every], "192.0.0.0/16"),
            # Only "every address" holds the speaker: its own address instead.
            ([every], "192.0.2.39/32"),
        ]
        for infos, network in cases:
            with self.subTest(infos=infos):
                self.fakes.routes(ON_LINK, [{"ifname": "wlan0", "addr_info": infos}])
                result = self.help("192.0.2.39")
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(reply(result)["commands"], [allow("wlan0", network)])

    def test_only_the_addresses_of_the_route_s_interface_count(self):
        other = {"ifname": "eth0", "addr_info": [{"family": "inet", "local": "192.0.2.10", "prefixlen": 25}]}
        unnamed = {"addr_info": [{"family": "inet", "local": "192.0.2.10", "prefixlen": 26}]}
        cases = [
            ([other, *WLAN], "192.0.2.0/24"),
            ([*WLAN, other], "192.0.2.0/24"),
            # No entry is of wlan0: the speaker's own address.
            ([other, unnamed], "192.0.2.39/32"),
        ]
        for addresses, network in cases:
            with self.subTest(addresses=addresses):
                self.fakes.routes(ON_LINK, addresses)
                self.assertEqual(reply(self.help("192.0.2.39"))["commands"], [allow("wlan0", network)])

    def test_a_point_to_point_address_is_no_local_network(self):
        # A tunnel: `local` is this end, `address` the other end, and the
        # prefix belongs to the other end.
        tunnel = {"family": "inet", "local": "192.0.2.10", "address": "198.51.100.1", "prefixlen": 24}
        lan = {"family": "inet", "local": "192.0.2.11", "prefixlen": 25}
        # The key decides, not its value: an entry that names another end
        # in any form is not a local network.
        odd = {"family": "inet", "local": "192.0.2.10", "address": None, "prefixlen": 24}
        cases = [
            ([tunnel], "192.0.2.39/32"),
            ([odd], "192.0.2.39/32"),
            ([tunnel, lan], "192.0.2.0/25"),
            ([lan, tunnel], "192.0.2.0/25"),
        ]
        for infos, network in cases:
            with self.subTest(infos=infos):
                self.fakes.routes(ON_LINK, [{"ifname": "wlan0", "addr_info": infos}])
                self.assertEqual(reply(self.help("192.0.2.39"))["commands"], [allow("wlan0", network)])

    def test_the_details_of_a_failing_ip_are_cut(self):
        self.fakes.routes({"192.0.2.39": {"fail": "x" * 5000}})
        result = self.help("192.0.2.39")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result)["details"], "x" * 2000)

    def test_an_ipv6_speaker_uses_the_v6_family_and_canonical_addresses(self):
        self.fakes.routes(
            {"2001:db8::7": {"dst": "2001:db8::7", "dev": "eth0"}},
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
        result = self.help("2001:DB8:0:0::7")
        self.assertEqual(reply(result)["commands"], [allow("eth0", "2001:db8::/64")])
        self.assertEqual(
            self.fakes.argvs(),
            [["ip", "-j", "route", "get", "2001:db8::7"], ["ip", "-j", "-6", "addr", "show", "dev", "eth0"]],
        )

    def test_without_speakers_there_is_no_command(self):
        result = self.help()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(reply(result), {"state": "nopeers", "details": "", "commands": [], "record": self.no_record})
        self.assertEqual(self.fakes.calls(), [])

    def test_a_speaker_without_a_usable_route_gives_an_error_and_no_command(self):
        cases = [
            # A name that would add words to the pasted command.
            ({"192.0.2.39": {"dst": "192.0.2.39", "dev": "wlan0 from any"}}, "No local interface reaches 192.0.2.39."),
            ({"192.0.2.39": {"dst": "192.0.2.39", "dev": "wlan0; reboot"}}, "No local interface reaches 192.0.2.39."),
            # A word of UFW's rule grammar as the name: ufw would read another rule.
            ({"192.0.2.39": {"dst": "192.0.2.39", "dev": "from"}}, "No local interface reaches 192.0.2.39."),
            ({"192.0.2.39": {"dst": "192.0.2.39", "dev": "comment"}}, "No local interface reaches 192.0.2.39."),
            ({"192.0.2.39": {"dst": "192.0.2.39", "dev": "log-all"}}, "No local interface reaches 192.0.2.39."),
            # The name is never cut at "@": "wlan0" would be another interface.
            ({"192.0.2.39": {"dst": "192.0.2.39", "dev": "wlan0@if3"}}, "No local interface reaches 192.0.2.39."),
            ({}, "RTNETLINK answers: Network is unreachable"),
        ]
        # The record part does not depend on the speakers.
        self.write_record({"rules": [LAN]})
        for routes, detail in cases:
            with self.subTest(detail=detail, routes=routes):
                self.fakes.routes(routes)
                result = self.help("192.0.2.39")
                self.assertEqual(result.returncode, 1)
                payload = reply(result)
                self.assertEqual((payload["state"], payload["details"], payload["commands"]), ("error", detail, []))
                self.assertEqual(payload["record"]["commands"], [delete("wlan0", "192.0.2.0/24", LEGACY)])

    def test_peers_that_are_not_addresses_are_refused_before_any_tool_runs(self):
        # "-h" as a value is a value, not a request for the usage text.
        for peer in ("192.0.2.39; rm -rf /", "0.0.0.0/0", "192.0.2.039", "", "192.0.2.39 ", "fe80::1%wlan0", "-h"):
            with self.subTest(peer=peer):
                result = self.fakes.run("firewall-help", "--peer=" + peer)
                self.assertEqual(result.returncode, 1)
                payload = reply(result)
                self.assertEqual(payload["state"], "error")
                self.assertIn("is not an IPv4 or IPv6 address", payload["details"])
        many = [f"10.0.{n // 256}.{n % 256}" for n in range(257)]
        result = self.help(*many)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"state": "error", "details": "more than 256 --peer addresses"})
        self.assertEqual(self.fakes.calls(), [])

    def test_usage(self):
        for args in (("-h",), ("--help",), ("--peer", "192.0.2.39", "-h"), ("--forget", "--help")):
            with self.subTest(args=args):
                result = self.fakes.run("firewall-help", *args)
                self.assertEqual((result.returncode, result.stdout), (0, USAGE + "\n"))
        cases = [
            (("--forget", "--revision", "1-a", "--peer", "192.0.2.39"), "--forget takes no --peer"),
            (("--forget",), "--forget needs one --revision"),
            (("--forget", "--revision", "1-a", "--revision", "1-a"), "--forget needs one --revision"),
            (("--forget", "--revision", ""), "--revision is not a revision"),
            (("--forget", "--revision", "1-A; reboot"), "--revision is not a revision"),
            (("--revision", "1-a"), "--revision needs --forget"),
            (("--forget", "--revision"), "argument --revision: expected one argument"),
            (("verify",), "unrecognized arguments: verify"),
            (("--legacy",), "unrecognized arguments: --legacy"),
            (("--peer",), "argument --peer: expected one argument"),
        ]
        self.write_record({"rules": [LAN]})
        for args, detail in cases:
            with self.subTest(args=args):
                result = self.fakes.run("firewall-help", *args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(reply(result), {"state": "error", "details": f"{USAGE}: {detail}"})
        self.assertEqual(self.fakes.calls(), [])
        # A refused --forget deleted nothing.
        self.assertTrue(self.record.exists())

    def test_the_retired_ufw_command_is_a_usage_error(self):
        # Earlier versions had `ufw verify|open|remove`; this helper has no such tool.
        self.write_record({"rules": [LAN]})
        for args in (("verify",), ("open", "--peer", "192.0.2.39"), ("remove",), ("remove", "--legacy"), ()):
            with self.subTest(args=args):
                result = self.fakes.run("ufw", *args)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertIn("usage: foamy-audio-helper", result.stderr)
        self.assertEqual(self.fakes.calls(), [])
        self.assertTrue(self.record.exists())


class RecordTest(FirewallHelpCase):
    def test_recorded_rules_give_the_delete_command_with_each_rule_s_comment(self):
        text = self.write_record(
            {
                "rules": [
                    LAN,
                    {"interface": "wlan0", "network": "198.51.100.7/32", "userTagged": True},
                    {"interface": "eth0", "network": "2001:db8::/64", "userTagged": False},
                    # Stored in a form UFW also takes; the command shows the canonical one.
                    {"interface": "br-1.2_x", "network": "10.0.0.0/255.0.0.0", "userTagged": True},
                ]
            }
        )
        tagged = f"Foamy Audio AirPlay uid {os.getuid()}"
        result = self.help()
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = reply(result)
        self.assertEqual(payload["state"], "nopeers")
        self.assertRegex(payload["record"].pop("revision"), r"\A[0-9a-f-]{1,40}\Z")
        self.assertEqual(
            payload["record"],
            {
                "state": "rules",
                "path": str(self.record),
                "details": "",
                "commands": [
                    delete("wlan0", "192.0.2.0/24", LEGACY),
                    delete("wlan0", "198.51.100.7/32", tagged),
                    delete("eth0", "2001:db8::/64", LEGACY),
                    delete("br-1.2_x", "10.0.0.0/8", tagged),
                ],
            },
        )
        # Reading never changes the record.
        self.assertEqual(self.record.read_text(), text)

    def test_a_record_without_rules_shows_nothing(self):
        self.write_record({"rules": []})
        result = self.help("192.0.2.39")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = reply(result)["record"]
        self.assertEqual((record["state"], record["commands"]), ("none", []))

    def test_the_allow_command_has_the_comment_of_a_recorded_rule_for_the_same_scope(self):
        # UFW changes only the comment of a rule when an `allow` differs only
        # there; the recorded delete command must keep matching.
        tagged = f"Foamy Audio AirPlay uid {os.getuid()}"
        cases = [
            ("the same interface and network: the recorded comment", {**LAN, "userTagged": True}, tagged),
            ("an untagged rule: the plain comment", LAN, LEGACY),
            ("another interface", {**LAN, "interface": "eth0", "userTagged": True}, LEGACY),
            ("another network", {"interface": "wlan0", "network": "192.0.2.0/25", "userTagged": True}, LEGACY),
        ]
        for label, recorded, comment in cases:
            with self.subTest(label):
                self.write_record({"rules": [recorded]})
                payload = reply(self.help("192.0.2.39", "198.51.100.7"))
                self.assertEqual(
                    payload["commands"],
                    [allow("wlan0", "192.0.2.0/24", comment), allow("wlan0", "198.51.100.7/32")],
                )
        # Two recorded rules for one scope: the first one's comment.
        self.write_record({"rules": [{**LAN, "userTagged": True}, LAN]})
        self.assertEqual(reply(self.help("192.0.2.39"))["commands"], [allow("wlan0", "192.0.2.0/24", tagged)])

    def invalid_records(self):
        """(label, a function that puts the record in place and returns what must stay)."""

        def content(payload, mode=0o600):
            return lambda: [(self.record, self.write_record(payload, mode))]

        def too_large():
            # Valid JSON and a valid record, one byte over the 1 MiB limit.
            body = json.dumps({"rules": [LAN]})
            return [(self.record, self.write_record(body + " " * ((1 << 20) + 1 - len(body))))]

        def symlink():
            target = self.fakes.state / "elsewhere.json"
            target.write_text(json.dumps({"rules": [LAN]}))
            target.chmod(0o600)
            self.record.parent.mkdir(parents=True, exist_ok=True)
            self.record.symlink_to(target)
            return [(target, target.read_text())]

        def directory():
            self.record.mkdir(parents=True)
            return []

        def fifo():
            self.record.parent.mkdir(parents=True, exist_ok=True)
            os.mkfifo(self.record, 0o600)
            return []

        def bad_rule(**fields):
            return content({"rules": [LAN, {**LAN, **fields}]})

        return [
            ("not JSON", content("{")),
            ("no rules list", content({"rule": []})),
            ("rules is not a list", content({"rules": {"interface": "wlan0"}})),
            ("an interface that would add shell words", bad_rule(interface="wlan0; reboot")),
            ("an interface with a quote", bad_rule(interface="wlan0'")),
            ("an interface that is too long", bad_rule(interface="a" * 16)),
            ("an interface named like a word of UFW's grammar", bad_rule(interface="from")),
            ("a network with host bits", bad_rule(network="192.0.2.5/24")),
            ("a network that would add shell words", bad_rule(network="192.0.2.0/24 to any; reboot")),
            ("a network that is no text", bad_rule(network=24)),
            ("a tag that is no boolean", bad_rule(userTagged="yes")),
            ("more than 256 rules", content({"rules": [LAN] * 257})),
            # A JSON map keeps only the last of two equal keys: the first
            # would be deleted unseen.
            ("two rules lists, the first is no list", content('{"rules": "keep", "rules": [%s]}' % json.dumps(LAN))),
            ("two rules lists", content('{"rules": [%s], "rules": []}' % json.dumps(LAN))),
            (
                "a rule with two interfaces",
                content('{"rules": [{"interface": "eth0", "interface": "wlan0", "network": "192.0.2.0/24"}]}'),
            ),
            (
                "a rule with two tags",
                content(
                    '{"rules": [{"interface": "wlan0", "network": "192.0.2.0/24", "userTagged": true, "userTagged": false}]}'
                ),
            ),
            ("a rule without a network", content({"rules": [{"interface": "wlan0"}]})),
            # Forget would delete what nobody was shown.
            ("a key next to the rules", content({"rules": [LAN], "notes": "keep"})),
            ("a key in a rule that no version wrote", bad_rule(comment="keep")),
            ("a rule that is no object", content({"rules": [LAN, "wlan0"]})),
            ("a list instead of an object", content([{"rules": [LAN]}])),
            ("larger than 1 MiB", too_large),
            ("a symlink to a valid record", symlink),
            ("writable by the group", content({"rules": [LAN]}, 0o660)),
            ("a directory", directory),
            ("a FIFO", fifo),
        ]

    def test_a_record_that_is_not_valid_is_reported_and_never_deleted(self):
        for label, place in self.invalid_records():
            with self.subTest(label):
                self.setUp()
                kept = place()
                result = self.help("192.0.2.39")
                self.assertEqual(result.returncode, 1, result.stdout)
                payload = reply(result)
                # The speakers' command does not depend on the record.
                self.assertEqual((payload["state"], payload["commands"]), ("ok", [allow("wlan0", "192.0.2.0/24")]))
                record = payload["record"]
                self.assertEqual(
                    (record["state"], record["commands"], record["path"]), ("invalid", [], str(self.record))
                )
                self.assertIn(str(self.record), record["details"])
                self.assertEqual(record["revision"], "")
                forgotten = self.forget("1-a")
                self.assertEqual(forgotten.returncode, 1, forgotten.stdout)
                answer = reply(forgotten)
                self.assertEqual(answer["state"], "error")
                self.assertIn(str(self.record), answer["details"])
                self.assertTrue(os.path.lexists(self.record), "the invalid record was deleted")
                for path, text in kept:
                    self.assertEqual(path.read_text(), text)
                self.doCleanups()

    def test_a_record_holds_at_most_256_rules(self):
        self.write_record({"rules": [LAN] * 256})
        result = self.help()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(reply(result)["record"]["commands"]), 256)
        # One more: the details say so and where the file is.
        self.write_record({"rules": [LAN] * 257})
        record = reply(self.help())["record"]
        self.assertEqual(
            (record["state"], record["details"]),
            (
                "invalid",
                f"The record has more than 256 rules, too many to show. Open the file to see them: {self.record}",
            ),
        )

    def test_forget_deletes_the_record_that_was_shown_and_nothing_else(self):
        lock = Path(str(self.record) + ".lock")
        for label, payload in (("with rules", {"rules": [LAN, {**LAN, "userTagged": True}]}), ("empty", {"rules": []})):
            with self.subTest(label):
                self.write_record(payload)
                # Earlier versions kept this file; it is not this version's to delete.
                self.write_lock()
                result = self.forget(self.revision())
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(reply(result), {"state": "forgotten", "details": ""})
                self.assertFalse(self.record.exists())
                self.assertTrue(lock.exists())
                self.assertEqual(reply(self.help())["record"], self.no_record)
        # Nothing to forget is not an error.
        result = self.forget("1-a")
        self.assertEqual((result.returncode, reply(result)), (0, {"state": "none", "details": ""}))
        self.assertEqual(self.fakes.calls(), [])

    def test_forget_leaves_a_record_that_changed_after_it_was_shown(self):
        self.write_record({"rules": [LAN]})
        shown = self.revision()
        changes = [
            ("another rule", {"rules": [LAN, {**LAN, "interface": "eth0"}]}),
            ("the same rules, other bytes", json.dumps({"rules": [LAN]}) + "\n"),
            ("no rules", {"rules": []}),
        ]
        for label, payload in changes:
            with self.subTest(label):
                text = self.write_record(payload)
                self.assertNotEqual(self.revision(), shown)
                result = self.forget(shown)
                self.assertEqual((result.returncode, reply(result)), (0, {"state": "changed", "details": ""}))
                self.assertEqual(self.record.read_text(), text)
        # The revision is of the content: the shown record put back is the shown one.
        self.write_record({"rules": [LAN]})
        self.assertEqual(self.revision(), shown)
        self.assertEqual(reply(self.forget(shown))["state"], "forgotten")

    def test_forget_keeps_the_file_of_an_editor_that_still_has_it_open_for_writing(self):
        self.write_record({"rules": [LAN]})
        shown = self.revision()
        with self.record.open("ab") as editor:
            result = self.forget(shown)
            editor.write(b"late edit")
        self.assertTrue(self.record.exists(), "Forget unlinked the editor's still-writable inode")
        self.assertTrue(self.record.read_bytes().endswith(b"late edit"))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(str(self.record), reply(result)["details"])

    def test_interrupted_forget_reports_the_retained_path_after_restart(self):
        self.write_record({"rules": [LAN]})
        shown = self.revision()
        retained = self.record.parent / ".firewall-forget" / "firewall-05a6.json"
        retained.parent.mkdir(mode=0o700)
        with self.write_lock().open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.record.rename(retained)
            self.assertEqual(reply(self.help())["record"], self.no_record)
        before = retained.read_bytes()
        result = self.help()
        self.assertEqual(reply(result)["record"]["path"], str(retained))
        self.assertEqual(reply(result)["record"].get("recoveryPath"), str(retained))
        self.assertEqual(reply(result)["record"]["state"], "invalid")
        for new_record in (False, True):
            if new_record:
                self.write_record({"rules": [LAN]})
                current = reply(self.help())["record"]
                self.assertEqual(current["state"], "rules")
                self.assertIn(str(retained), current["details"])
                self.assertEqual(current["recoveryPath"], str(retained))
            result = self.forget(shown)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(str(retained), reply(result)["details"])
            self.assertEqual(retained.read_bytes(), before)
            self.assertEqual(self.record.exists(), new_record)

    def test_forget_needs_the_lock_file_of_the_earlier_versions(self):
        lock = Path(str(self.record) + ".lock")
        text = self.write_record({"rules": [LAN]})
        shown = self.revision()
        # No record: nothing is created, not even the lock file.
        self.record.unlink()
        self.assertEqual(reply(self.forget(shown))["state"], "none")
        self.assertFalse(lock.exists())
        # A file at the lock's name that is not the lock: the record stays.
        self.write_record({"rules": [LAN]})
        for label, place in (
            ("holds text", lambda: self.write_lock("notes")),
            ("a symlink", lambda: lock.symlink_to(self.record)),
        ):
            with self.subTest(label):
                place()
                result = self.forget(shown)
                self.assertEqual(result.returncode, 1, result.stdout)
                answer = reply(result)
                self.assertEqual(answer["state"], "error")
                self.assertIn(str(lock), answer["details"])
                self.assertEqual(self.record.read_text(), text)
                lock.unlink()
        # Without a lock file the earlier versions created it; so does Forget, and it stays.
        self.assertEqual(reply(self.forget(shown))["state"], "forgotten")
        self.assertEqual((self.record.exists(), lock.read_text()), (False, ""))

    def test_the_record_is_in_the_state_directory_of_the_user(self):
        # The earlier versions wrote it there; no other variable moves it.
        default = self.fakes.home / ".local/state/foamy-audio/firewall.json"
        elsewhere = self.fakes.root / "elsewhere.json"
        for label, state_home in (("XDG_STATE_HOME is not set", None), ("XDG_STATE_HOME is empty", "")):
            with self.subTest(label):
                if state_home is None:
                    self.fakes.env.pop("XDG_STATE_HOME", None)
                else:
                    self.fakes.env["XDG_STATE_HOME"] = state_home
                self.fakes.env["FOAMY_AUDIO_FIREWALL_STATE"] = str(elsewhere)
                self.record = default
                self.write_record({"rules": [LAN]})
                elsewhere.write_text(json.dumps({"rules": [{**LAN, "interface": "eth0"}]}))
                elsewhere.chmod(0o600)
                record = reply(self.help())["record"]
                self.assertEqual(
                    (record["path"], record["commands"]), (str(default), [delete("wlan0", "192.0.2.0/24", LEGACY)])
                )
                self.assertEqual(reply(self.forget(record["revision"]))["state"], "forgotten")
                self.assertFalse(default.exists())
                self.assertTrue(elsewhere.exists())


@needs_namespace()
class NoElevationTest(unittest.TestCase):
    """No helper command runs pkexec, sudo, ufw or another tool of ELEVATION,
    by name or by absolute path."""

    def setUp(self):
        self.fakes = Fakes()
        self.addCleanup(self.fakes.close)
        self.fakes.trap_elevation()
        self.fakes.bind_raop(installed=True)
        self.fakes.routes({**ON_LINK, **ROUTED})
        self.record = self.fakes.state / "foamy-audio/firewall.json"
        self.record.parent.mkdir(parents=True)

    def test_the_traps_catch_a_call_by_name_and_by_path(self):
        # Fixture: without working traps the test below would pass for nothing.
        self.assertEqual(self.fakes.run_command("sudo", "-n", "true").returncode, 98)
        expected = [["trap:sudo", "-n", "true"]]
        for name in ELEVATION:
            path = f"/usr/bin/{name}"
            if os.path.exists(path):
                self.assertEqual(self.fakes.run_command(path, "status").returncode, 98, path)
                expected.append([f"trap:{name}", "status"])
        self.assertGreater(len(expected), 1, "no elevation tool is installed to bind over")
        self.assertEqual(self.fakes.trapped(), expected)

    def test_no_helper_command_runs_an_elevation_or_firewall_tool(self):
        self.record.write_text(json.dumps({"rules": [LAN, {**LAN, "userTagged": True}]}))
        self.record.chmod(0o600)
        modules = "50\tmodule-raop-discover\n"
        self.fakes.queue("pactl", "", "50\n", modules, "[]", modules, "")
        self.fakes.queue("avahi-browse", "")
        revision = reply(self.fakes.run("firewall-help"))["record"]["revision"]
        runs = [
            (("firewall-help", "--peer", "192.0.2.39", "--peer", "198.51.100.7"), 0),
            (("firewall-help",), 0),
            (("firewall-help", "--peer", "203.0.113.5"), 1),
            (("firewall-help", "--forget", "--revision", "1-a"), 0),
            (("firewall-help", "--forget", "--revision", revision), 0),
            (("firewall-help", "--forget", "--revision", revision), 0),
            (("ufw", "verify"), 2),
            (("airplay", "start"), 0),
            (("airplay", "status"), 0),
            (("airplay", "select", "--local-name", "alsa_output.gone"), 1),
            (("airplay", "stop", "--skip-restore"), 0),
            # No pw-record on this PATH: the meter fails to start its capture.
            (("microphone-peak", "1", "MONO"), 1),
        ]
        for argv, code in runs:
            with self.subTest(argv=argv):
                result = self.fakes.run(*argv)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual(self.fakes.trapped(), [])
        # The commands did real work: the fake tools ran.
        ran = {argv[0] for argv in self.fakes.argvs()}
        self.assertEqual(ran, {"ip", "pactl", "avahi-browse"})


if __name__ == "__main__":
    unittest.main()
