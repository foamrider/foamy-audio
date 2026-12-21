#!/usr/bin/env python3
"""Black-box tests of the AirPlay bridge (see blackbox.py): fake pactl and
avahi-browse, the session state in a temporary XDG_RUNTIME_DIR."""

import json
import os
from pathlib import Path
import signal
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from blackbox import RAOP_DIR, Fakes, needs_namespace, reply  # noqa: E402

AVAHI = ["avahi-browse", "-rtp", "_raop._tcp"]
MODULES = ["pactl", "list", "modules", "short"]
SINKS = ["pactl", "-f", "json", "list", "sinks"]
STREAMS = ["pactl", "-f", "json", "list", "sink-inputs"]
GET_DEFAULT = ["pactl", "get-default-sink"]
ECHO_DEFAULT = {"echo_default": True}
LOCAL_SINKS = json.dumps([{"index": 62, "name": "alsa_output.local", "properties": {"device.api": "alsa"}}])
GROUP_LEFT = "Output changed, but an earlier AirPlay group could not be removed."


def wait_until(condition, what, timeout=30):
    """Polls `condition` until it holds; fails after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting until {what}")
        time.sleep(0.01)


def waits_for_lock(pid, path):
    """Whether process `pid` is blocked on the flock of `path` (/proc/locks)."""
    try:
        inode = str(os.stat(path).st_ino)
    except FileNotFoundError:
        return False
    for line in Path("/proc/locks").read_text().splitlines():
        # A blocked request: "<n>: -> FLOCK ADVISORY WRITE <pid> <major>:<minor>:<inode> <start> <end>"
        fields = line.split()
        if "->" in fields:
            at = fields.index("->")
            waiter, device = fields[at + 4], fields[at + 5]
            if waiter == str(pid) and device.rsplit(":", 1)[-1] == inode:
                return True
    return False


def discovery_state(module_id, restore_name="", restore_id="", **fields):
    return {
        "moduleId": module_id,
        "peers": [],
        "restoreId": restore_id,
        "restoreName": restore_name,
        **fields,
    }


class AirPlayBridgeTest(unittest.TestCase):
    def setUp(self):
        self.fakes = Fakes()
        self.addCleanup(self.fakes.close)
        self.state = self.fakes.runtime / "foamy-audio-airplay.json"

    def write_state(self, payload):
        self.state.write_text(json.dumps(payload))

    def saved(self):
        return json.loads(self.state.read_text())

    def run_bridge(self, *args, **kwargs):
        return self.fakes.run("airplay", *args, **kwargs)

    def assertNothingLeft(self):
        for tool in ("pactl", "avahi-browse"):
            self.assertEqual(self.fakes.leftover(tool), [], f"unused {tool} responses")

    # ---- select ------------------------------------------------------------

    def test_select_local_removes_group_but_keeps_discovery_and_peers(self):
        state = {
            **discovery_state(50, "alsa_output.old", "61"),
            "peers": [
                {
                    "name": "Speaker",
                    "hostname": "room.local",
                    "address": "192.0.2.1",
                    "port": 7000,
                    "model": "",
                    "vendor": "",
                }
            ],
            "groupModuleId": 51,
            "groupName": "foamy_airplay_group_1",
            "selectedNames": ["raop_sink.a", "raop_sink.b"],
        }
        self.write_state(state)
        self.fakes.queue(
            "pactl",
            json.dumps([{"index": 62, "name": "alsa_output.local"}]),
            "foamy_airplay_group_1",
            "",
            "alsa_output.local",
            "[]",
            "50\tmodule-raop-discover\n51\tmodule-combine-sink\tsink_name=foamy_airplay_group_1\n",
            "",
        )
        result = self.run_bridge("select", "--local-name", "alsa_output.local")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(reply(result), {"ok": True, "error": "", "selectedNames": [], "target": "alsa_output.local"})
        saved = self.saved()
        self.assertEqual(saved["moduleId"], 50)
        self.assertEqual(saved["peers"], state["peers"])
        self.assertEqual(saved["restoreName"], "alsa_output.local")
        self.assertEqual(saved["restoreId"], "62")
        self.assertEqual(saved["selectedNames"], [])
        self.assertNotIn("groupModuleId", saved)
        self.assertNotIn("groupName", saved)
        self.assertEqual(
            self.fakes.argvs(),
            [
                SINKS,
                GET_DEFAULT,
                ["pactl", "set-default-sink", "alsa_output.local"],
                GET_DEFAULT,
                STREAMS,
                MODULES,
                ["pactl", "unload-module", "51"],
            ],
        )
        self.assertNothingLeft()

    def test_missing_local_output_preserves_session_and_routing(self):
        original = json.dumps(discovery_state(50, selectedNames=["raop_sink.a"]))
        self.state.write_text(original)
        self.fakes.queue("pactl", "[]")
        result = self.run_bridge("select", "--local-name", "alsa_output.missing")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "The local output is no longer available."})
        self.assertEqual(self.fakes.argvs(), [SINKS])
        self.assertEqual(self.state.read_text(), original)

    def test_an_airplay_sink_is_not_a_local_output(self):
        self.fakes.queue("pactl", json.dumps([{"index": 70, "name": "raop_sink.a"}]))
        result = self.run_bridge("select", "--local-name", "raop_sink.a")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result)["error"], "The local output is no longer available.")

    def test_unavailable_selection_does_not_change_routing(self):
        self.fakes.queue("pactl", json.dumps([{"index": 3, "name": "alsa_output.local"}]))
        result = self.run_bridge("select", "raop_sink.missing")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            reply(result), {"ok": False, "error": "An AirPlay speaker is no longer available. Reopen the panel."}
        )
        self.assertEqual(self.fakes.argvs(), [SINKS])
        self.assertFalse(self.state.exists())

    def test_an_output_named_like_the_help_option_is_a_value(self):
        # A rule in the user's PipeWire config can set any node.name.
        self.fakes.queue("pactl", json.dumps([{"index": 62, "name": "-h"}]), "alsa_output.old", "", "-h", "[]")
        result = self.run_bridge("select", "--local-name", "-h")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(reply(result), {"ok": True, "error": "", "selectedNames": [], "target": "-h"})
        self.assertEqual(self.saved(), {"selectedNames": [], "restoreName": "-h", "restoreId": "62"})
        self.assertNothingLeft()

    def test_a_speaker_name_after_the_option_end_is_a_name(self):
        self.fakes.queue("pactl", json.dumps([{"index": 70, "name": "raop_sink.a"}]))
        result = self.run_bridge("select", "--", "--help")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(
            reply(result), {"ok": False, "error": "An AirPlay speaker is no longer available. Reopen the panel."}
        )
        self.assertEqual(self.fakes.argvs(), [SINKS])

    def test_help_prints_the_usage_only_in_an_option_position(self):
        for args in (("-h",), ("--help",), ("select", "-h"), ("status", "--help"), ("stop", "--skip-restore", "-h")):
            result = self.run_bridge(*args)
            self.assertEqual(result.returncode, 0, args)
            self.assertEqual(result.stdout, "usage: foamy-audio-helper airplay {start,stop,status,select} …\n", args)
        self.assertEqual(self.fakes.calls(), [])

    def test_local_and_speakers_together_are_refused_before_any_command(self):
        result = self.run_bridge("select", "raop_sink.a", "--local-name", "alsa_output.local")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "Choose a local output or AirPlay speakers, not both."})
        self.assertEqual(self.fakes.calls(), [])

    def test_select_without_names_returns_to_the_remembered_output(self):
        # Unticking the last speaker: apps go back to the remembered output,
        # then the group goes; discovery stays on.
        self.write_state(
            {
                **discovery_state(50, "alsa_output.local", "62"),
                "groupModuleId": 51,
                "groupName": "foamy_airplay_group_1",
                "selectedNames": ["raop_sink.a", "raop_sink.b"],
            }
        )
        self.fakes.queue(
            "pactl",
            json.dumps([{"index": 62, "name": "alsa_output.local"}]),
            "foamy_airplay_group_1",
            "",
            "alsa_output.local",
            json.dumps([{"index": 9, "properties": {"application.name": "Music"}}]),
            "",
            "50\tmodule-raop-discover\n51\tmodule-combine-sink\tsink_name=foamy_airplay_group_1\n",
            "",
        )
        result = self.run_bridge("select")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(reply(result), {"ok": True, "error": "", "selectedNames": [], "target": "alsa_output.local"})
        self.assertEqual(
            self.fakes.argvs(),
            [
                SINKS,
                GET_DEFAULT,
                ["pactl", "set-default-sink", "alsa_output.local"],
                GET_DEFAULT,
                STREAMS,
                ["pactl", "move-sink-input", "9", "alsa_output.local"],
                MODULES,
                ["pactl", "unload-module", "51"],
            ],
        )
        self.assertEqual(self.saved(), discovery_state(50, "alsa_output.local", "62", selectedNames=[]))
        self.assertNothingLeft()

    def test_no_target_without_a_remembered_output(self):
        self.fakes.queue("pactl", "[]")
        result = self.run_bridge("select")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "No local output is available"})

    def test_failed_default_verification_is_reported_and_rolled_back(self):
        self.fakes.queue("pactl", json.dumps([{"index": 70, "name": "raop_sink.test"}]), "alsa_output.local", "")
        self.fakes.queue("pactl", *["some_other_sink"] * 20)
        self.fakes.queue("pactl", "", "alsa_output.local", "[]")
        result = self.run_bridge("select", "raop_sink.test")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            reply(result),
            {"ok": False, "error": "AirPlay helper failed: The selected output did not become the default"},
        )
        argvs = self.fakes.argvs()
        self.assertEqual(argvs[:3], [SINKS, GET_DEFAULT, ["pactl", "set-default-sink", "raop_sink.test"]])
        self.assertEqual(argvs[3:23], [GET_DEFAULT] * 20)
        # The rollback restores the previous default and never moves streams to the speaker.
        self.assertEqual(argvs[23:], [["pactl", "set-default-sink", "alsa_output.local"], GET_DEFAULT, STREAMS])
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    def test_default_verification_waits_for_wireplumber(self):
        self.fakes.queue(
            "pactl",
            json.dumps([{"index": 70, "name": "raop_sink.speaker"}]),
            "previous",
            "",
            "previous",
            "raop_sink.speaker",
            "[]",
        )
        result = self.run_bridge("select", "raop_sink.speaker")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            reply(result),
            {"ok": True, "error": "", "selectedNames": ["raop_sink.speaker"], "target": "raop_sink.speaker"},
        )
        self.assertEqual(self.fakes.argvs()[3:5], [GET_DEFAULT, GET_DEFAULT])
        self.assertEqual(self.saved(), {"selectedNames": ["raop_sink.speaker"]})
        self.assertNothingLeft()

    def test_route_preserves_processing_streams(self):
        streams = [
            {"index": 1, "properties": {}},
            {"index": 2, "properties": {"application.name": "EasyEffects"}},
            {"index": 3, "properties": {"application.name": "Music"}},
            {"index": 4},
            {"index": 5, "properties": {"application.name": ""}},
        ]
        self.fakes.queue(
            "pactl",
            json.dumps([{"index": 70, "name": "raop_sink.speaker"}]),
            "previous",
            "",
            "raop_sink.speaker",
            json.dumps(streams),
            "",
        )
        result = self.run_bridge("select", "raop_sink.speaker")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fakes.argvs()[5:], [["pactl", "move-sink-input", "3", "raop_sink.speaker"]])
        self.assertNothingLeft()

    def test_a_failed_stream_move_rolls_back_to_the_previous_output(self):
        streams = [{"index": 3, "properties": {"application.name": "Music"}}]
        self.fakes.queue(
            "pactl",
            json.dumps([{"index": 70, "name": "raop_sink.speaker"}]),
            "alsa_output.local",
            "",
            ECHO_DEFAULT,
            json.dumps(streams),
            {"stderr": "Failure: No such entity\n", "code": 1},
            "",
            ECHO_DEFAULT,
            json.dumps(streams),
            "",
        )
        result = self.run_bridge("select", "raop_sink.speaker")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "AirPlay helper failed: Failure: No such entity"})
        self.assertEqual(
            self.fakes.argvs()[6:],
            [
                ["pactl", "set-default-sink", "alsa_output.local"],
                GET_DEFAULT,
                STREAMS,
                ["pactl", "move-sink-input", "3", "alsa_output.local"],
            ],
        )
        self.assertNothingLeft()

    def test_several_speakers_route_to_one_combine_group_and_record_it(self):
        sinks = [{"index": 70, "name": "raop_sink.a"}, {"index": 71, "name": "raop_sink.b"}]
        self.write_state(
            {
                **discovery_state(50, "alsa_output.local", "62"),
                "groupModuleId": 40,
                "groupName": "foamy_airplay_group_7",
                "selectedNames": ["raop_sink.c", "raop_sink.d"],
            }
        )
        self.fakes.queue(
            "pactl",
            json.dumps(sinks),
            "536870920\n",
            "alsa_output.local",
            "",
            ECHO_DEFAULT,
            json.dumps([{"index": 9, "properties": {"application.name": "Music"}}]),
            "",
            "40\tmodule-combine-sink\tsink_name=foamy_airplay_group_7 sinks=raop_sink.c\n",
            "",
            # The new group is recorded now, so it stays.
            {"group_listing": 536870920},
        )
        result = self.run_bridge("select", "raop_sink.a", "raop_sink.b", "raop_sink.a")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = reply(result)
        group = payload["target"]
        self.assertRegex(group, r"^foamy_airplay_group_\d+$")
        self.assertEqual(payload["selectedNames"], ["raop_sink.a", "raop_sink.b"])
        self.assertEqual(
            self.fakes.argvs(),
            [
                SINKS,
                [
                    "pactl",
                    "load-module",
                    "module-combine-sink",
                    "sink_name=" + group,
                    "sinks=raop_sink.a,raop_sink.b",
                    "latency_compensate=true",
                    'sink_properties=device.description="AirPlay group"',
                ],
                GET_DEFAULT,
                ["pactl", "set-default-sink", group],
                GET_DEFAULT,
                STREAMS,
                ["pactl", "move-sink-input", "9", group],
                MODULES,
                ["pactl", "unload-module", "40"],
                MODULES,
            ],
        )
        self.assertEqual(
            self.saved(),
            {
                **discovery_state(50, "alsa_output.local", "62"),
                "groupModuleId": 536870920,
                "groupName": group,
                "selectedNames": ["raop_sink.a", "raop_sink.b"],
            },
        )
        self.assertNothingLeft()

    def test_a_speaker_name_that_would_split_the_module_arguments_is_refused(self):
        # PipeWire's raop_sink.<host>.<ip>.<port> with Avahi's escape for a space
        # in the host name; pactl would pass the backslash to pipewire-pulse,
        # which reads it as an escape and changes the name.
        odd = "raop_sink.Living\\032Room.local.192.0.2.7.7000"
        self.fakes.queue("pactl", json.dumps([{"index": 70, "name": "raop_sink.a"}, {"index": 71, "name": odd}]))
        result = self.run_bridge("select", "raop_sink.a", odd)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "An AirPlay speaker's name can't be used in a group."})
        self.assertEqual(self.fakes.argvs(), [SINKS])
        self.assertFalse(self.state.exists())

    def test_a_group_that_cannot_become_the_default_is_removed_again(self):
        sinks = [{"index": 70, "name": "raop_sink.a"}, {"index": 71, "name": "raop_sink.b"}]
        self.fakes.queue(
            "pactl",
            json.dumps(sinks),
            "88\n",
            "alsa_output.local",
            {"stderr": "Failure: busy\n", "code": 1},
            "",
            "alsa_output.local",
            "[]",
            {"group_listing": 88},
            "",
        )
        result = self.run_bridge("select", "raop_sink.a", "raop_sink.b")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "AirPlay helper failed: Failure: busy"})
        argvs = self.fakes.argvs()
        self.assertRegex(argvs[1][3], r"^sink_name=foamy_airplay_group_\d+$")
        # Apps go back to the previous output first, then the new group is unloaded.
        self.assertEqual(
            argvs[4:],
            [
                ["pactl", "set-default-sink", "alsa_output.local"],
                GET_DEFAULT,
                STREAMS,
                MODULES,
                ["pactl", "unload-module", "88"],
            ],
        )
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    def test_a_group_whose_previous_output_cannot_be_read_is_removed_again(self):
        sinks = [{"index": 70, "name": "raop_sink.a"}, {"index": 71, "name": "raop_sink.b"}]
        self.fakes.queue(
            "pactl",
            json.dumps(sinks),
            "88\n",
            {"stderr": "Connection failure\n", "code": 1},
            {"group_listing": 88},
            "",
        )
        result = self.run_bridge("select", "raop_sink.a", "raop_sink.b")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "AirPlay helper failed: Connection failure"})
        # The default never changed, so nothing routes back; the new group goes.
        self.assertEqual(self.fakes.argvs()[2:], [GET_DEFAULT, MODULES, ["pactl", "unload-module", "88"]])
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    def test_a_group_is_removed_again_when_the_previous_group_cannot_be(self):
        sinks = [{"index": 70, "name": "raop_sink.a"}, {"index": 71, "name": "raop_sink.b"}]
        previous = {
            "groupModuleId": 40,
            "groupName": "foamy_airplay_group_7",
            "selectedNames": ["raop_sink.c", "raop_sink.d"],
        }
        self.write_state(previous)
        self.fakes.queue(
            "pactl",
            json.dumps(sinks),
            "88\n",
            "alsa_output.local",
            "",
            ECHO_DEFAULT,
            "[]",
            {"stderr": "Failure: busy\n", "code": 1},
            "",
            "alsa_output.local",
            "[]",
            {"group_listing": 88},
            "",
        )
        result = self.run_bridge("select", "raop_sink.a", "raop_sink.b")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "AirPlay helper failed: Failure: busy"})
        # Apps go back to the previous output, then the new group is unloaded;
        # the previous group stays recorded for the next select or stop.
        self.assertEqual(
            self.fakes.argvs()[6:],
            [
                MODULES,
                ["pactl", "set-default-sink", "alsa_output.local"],
                GET_DEFAULT,
                STREAMS,
                MODULES,
                ["pactl", "unload-module", "88"],
            ],
        )
        self.assertEqual(self.saved(), previous)
        self.assertNothingLeft()

    # Without a new group the select routes first and is not undone when a
    # later step fails: the reply says the output changed and what failed.

    def test_a_switch_whose_previous_group_cannot_be_removed_says_the_output_changed(self):
        previous = {
            "groupModuleId": 40,
            "groupName": "foamy_airplay_group_7",
            "selectedNames": ["raop_sink.a", "raop_sink.b"],
        }
        self.write_state(previous)
        self.fakes.queue(
            "pactl",
            json.dumps([{"index": 70, "name": "raop_sink.a"}]),
            "foamy_airplay_group_7",
            "",
            ECHO_DEFAULT,
            "[]",
            "40\tmodule-combine-sink\tsink_name=foamy_airplay_group_7 sinks=raop_sink.a,raop_sink.b\n",
            {"stderr": "Failure: busy\n", "code": 1},
        )
        result = self.run_bridge("select", "raop_sink.a")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(
            reply(result),
            {
                "ok": False,
                "error": GROUP_LEFT,
                "details": "Failure: busy",
                "selectedNames": ["raop_sink.a"],
                "target": "raop_sink.a",
            },
        )
        # The speaker stays the output, and the group stays recorded for the
        # next select or stop.
        self.assertEqual(self.fakes.argvs()[2], ["pactl", "set-default-sink", "raop_sink.a"])
        self.assertEqual(self.fakes.argvs()[-2:], [MODULES, ["pactl", "unload-module", "40"]])
        self.assertEqual(self.saved(), previous)
        self.assertNothingLeft()

    def test_a_switch_whose_session_cannot_be_saved_says_the_output_changed(self):
        blocked = self.fakes.root / "a-file"
        self.fakes.queue(
            "pactl",
            json.dumps([{"index": 62, "name": "alsa_output.local"}]),
            "raop_sink.a",
            "",
            ECHO_DEFAULT,
            {"hold": "move", "stdout": "[]"},
        )
        process = self.spawn_bridge(
            "select",
            "--local-name",
            "alsa_output.local",
            env={"FOAMY_AUDIO_AIRPLAY_STATE": str(blocked / "state.json")},
        )
        wait_until(lambda: STREAMS in self.fakes.argvs(), "route reaches the stream list")
        blocked.write_text("")
        self.fakes.release("move")
        stdout, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 1, stdout + stderr)
        payload = json.loads(stdout)
        self.assertEqual(
            (payload["ok"], payload["error"]), (False, "Output changed, but the AirPlay session could not be saved.")
        )
        self.assertTrue(payload["details"].startswith("cannot create "), payload)
        self.assertEqual((payload["selectedNames"], payload["target"]), ([], "alsa_output.local"))
        # The local output stays: nothing routes back to the speaker.
        self.assertEqual(
            self.fakes.argvs()[2:], [["pactl", "set-default-sink", "alsa_output.local"], GET_DEFAULT, STREAMS]
        )
        self.assertNothingLeft()

    def test_a_switch_whose_pending_groups_cannot_be_removed_says_the_output_changed(self):
        Path(str(self.state) + ".groups").write_text(json.dumps({"foamy_airplay_group_9": 88}))
        self.fakes.queue(
            "pactl",
            json.dumps([{"index": 70, "name": "raop_sink.a"}]),
            "alsa_output.local",
            "",
            ECHO_DEFAULT,
            "[]",
            "88\tmodule-combine-sink\tsink_name=foamy_airplay_group_9 sinks=raop_sink.a,raop_sink.b\n",
            {"stderr": "Failure: busy\n", "code": 1},
        )
        result = self.run_bridge("select", "raop_sink.a")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(
            reply(result),
            {
                "ok": False,
                "error": GROUP_LEFT,
                "details": "Failure: busy",
                "selectedNames": ["raop_sink.a"],
                "target": "raop_sink.a",
            },
        )
        # The switch is done and saved; only the old group is left.
        self.assertEqual(self.saved(), {"selectedNames": ["raop_sink.a"]})
        self.assertEqual(self.fakes.argvs()[-2:], [MODULES, ["pactl", "unload-module", "88"]])
        self.assertNothingLeft()

    def test_a_group_switch_whose_pending_groups_cannot_be_removed_names_its_speakers(self):
        Path(str(self.state) + ".groups").write_text(json.dumps({"foamy_airplay_group_9": 77}))
        # The new group plays and is recorded: the panel takes its speakers
        # from this reply, or its next tick builds on the speakers before.
        sinks = [{"index": 70, "name": "raop_sink.a"}, {"index": 71, "name": "raop_sink.b"}]
        self.write_state({"selectedNames": ["raop_sink.a"]})
        self.fakes.queue(
            "pactl",
            json.dumps(sinks),
            "88\n",
            "raop_sink.a",
            "",
            ECHO_DEFAULT,
            "[]",
            "77\tmodule-combine-sink\tsink_name=foamy_airplay_group_9 sinks=raop_sink.c\n",
            {"stderr": "Failure: busy\n", "code": 1},
        )
        result = self.run_bridge("select", "raop_sink.a", "raop_sink.b")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        group = self.loaded_group().removeprefix("sink_name=")
        self.assertEqual(
            reply(result),
            {
                "ok": False,
                "error": GROUP_LEFT,
                "details": "Failure: busy",
                "selectedNames": ["raop_sink.a", "raop_sink.b"],
                "target": group,
            },
            "the reply does not name the speakers that play now",
        )
        self.assertEqual(
            (self.saved()["groupModuleId"], self.saved()["selectedNames"]), (88, ["raop_sink.a", "raop_sink.b"])
        )
        self.assertEqual(self.fakes.argvs()[-2:], [MODULES, ["pactl", "unload-module", "77"]])
        self.assertNothingLeft()

    # ---- interrupted group changes -----------------------------------------
    # A select can leave its combine sink outside the current routing state.
    # A subsequent select or stop uses the ownership record to find it.

    def loaded_group(self):
        """The sink_name argument of the group the last load-module asked for."""
        return (self.fakes.fake / "group-sink").read_text()

    def assertNextStopUnloads(self, module_id):
        self.fakes.queue("pactl", {"group_listing": module_id}, "")
        result = self.run_bridge("stop", "--skip-restore")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.fakes.argvs()[-2:],
            [MODULES, ["pactl", "unload-module", str(module_id)]],
            "the next stop did not unload the interrupted selection's group",
        )
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    def test_the_group_a_stopped_select_replaced_goes_at_the_next_select(self):
        # The shell quits or reloads after the select saved its new group and
        # before it unloaded the previous one.
        sinks = [
            {"index": 70, "name": "raop_sink.a"},
            {"index": 71, "name": "raop_sink.b"},
            {"index": 62, "name": "alsa_output.local"},
        ]
        self.write_state(
            {
                "restoreName": "alsa_output.local",
                "restoreId": "62",
                "groupModuleId": 40,
                "groupName": "foamy_airplay_group_7",
                "selectedNames": ["raop_sink.c", "raop_sink.d"],
            }
        )
        self.fakes.queue(
            "pactl", json.dumps(sinks), "88\n", "foamy_airplay_group_7", "", ECHO_DEFAULT, "[]", {"stop_helper": True}
        )
        result = self.run_bridge("select", "raop_sink.a", "raop_sink.b")
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stdout + result.stderr)
        new = self.loaded_group()
        self.assertEqual("sink_name=" + self.saved()["groupName"], new)
        old_line = "40\tmodule-combine-sink\tsink_name=foamy_airplay_group_7 sinks=raop_sink.c,raop_sink.d\n"
        new_line = f"88\tmodule-combine-sink\t{new} sinks=raop_sink.a,raop_sink.b\n"
        # Then the local output is chosen: the recorded group goes, then the other.
        self.fakes.queue(
            "pactl",
            json.dumps(sinks),
            new.removeprefix("sink_name="),
            "",
            ECHO_DEFAULT,
            "[]",
            old_line + new_line,
            "",
            old_line,
            "",
        )
        result = self.run_bridge("select", "--local-name", "alsa_output.local")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.fakes.argvs()[-4:],
            [MODULES, ["pactl", "unload-module", "88"], MODULES, ["pactl", "unload-module", "40"]],
            "the group the stopped select replaced is still loaded",
        )
        self.assertEqual(self.saved()["restoreName"], "alsa_output.local")
        self.assertNothingLeft()

    def spawn_bridge(self, *args, **kwargs):
        """The bridge started in the background; ended if the test stops early."""
        process = self.fakes.spawn("airplay", *args, **kwargs)

        def end():
            if process.returncode is None:
                process.kill()
                process.communicate()

        self.addCleanup(end)
        return process

    def test_teardown_waiting_for_a_selection_keeps_the_new_airplay_output(self):
        self.write_state(discovery_state(27, "alsa_output.local", moduleTag="a" * 32))
        sinks = [{"index": 70, "name": "raop_sink.a"}]
        self.fakes.queue(
            "pactl",
            json.dumps(sinks),
            "alsa_output.local",
            {"hold": "route"},
            ECHO_DEFAULT,
            "[]",
            ECHO_DEFAULT,
        )
        select = self.spawn_bridge("select", "raop_sink.a")
        wait_until(lambda: ["pactl", "set-default-sink", "raop_sink.a"] in self.fakes.argvs(), "route starts")
        stop = self.spawn_bridge("stop", "--skip-restore")
        lock = self.fakes.runtime / "foamy-audio-airplay.lock"
        wait_until(lambda: stop.poll() is not None or waits_for_lock(stop.pid, lock), "teardown waits for select")
        self.fakes.release("route")
        selected = select.communicate(timeout=60)
        stopped = stop.communicate(timeout=60)
        self.assertEqual(select.returncode, 0, selected)
        self.assertEqual(stop.returncode, 0, stopped)
        self.assertTrue(self.state.exists(), "teardown discarded the session that is now playing")
        self.assertIs(json.loads(stopped[0])["active"], True)
        self.assertEqual(self.saved()["selectedNames"], ["raop_sink.a"])
        self.assertEqual(self.fakes.argvs()[-1], GET_DEFAULT)
        self.assertNothingLeft()

    def test_a_stop_that_overlaps_a_later_select_leaves_its_group(self):
        # A shell reload: the stop the quitting shell started (detached) still
        # runs when the new shell's select starts. Discovery was enabled from
        # outside, so the stop leaves the discovery module.
        self.write_state(discovery_state(27, "alsa_output.local"))
        sinks = [{"index": 70, "name": "raop_sink.a"}, {"index": 71, "name": "raop_sink.b"}]
        self.fakes.queue(
            "pactl",
            "alsa_output.local",
            LOCAL_SINKS,
            # The stop's listing answers once the test opens its gate, and
            # lists the select's group if that is loaded by then.
            {"hold": "stop", "group_listing": 88},
            json.dumps(sinks),
            "88\n",
            "alsa_output.local",
            "",
            ECHO_DEFAULT,
            "[]",
            {"group_listing": 88},
        )
        Path(str(self.state) + ".groups").write_text(json.dumps({"foamy_airplay_group_123": 77}))
        stop = self.spawn_bridge("stop", "--skip-restore")
        wait_until(lambda: MODULES in self.fakes.argvs(), "the stop lists the modules")
        select = self.spawn_bridge("select", "raop_sink.a", "raop_sink.b")
        lock = self.fakes.runtime / "foamy-audio-airplay.lock"
        wait_until(
            lambda: select.poll() is not None or waits_for_lock(select.pid, lock),
            "the select has ended or waits for the stop",
        )
        self.fakes.release("stop")
        stopped = stop.communicate(timeout=60)
        selected = select.communicate(timeout=60)
        self.assertNotIn(
            ["pactl", "unload-module", "88"],
            self.fakes.argvs(),
            "the stop an earlier shell started unloaded the group the later select saved",
        )
        self.assertEqual(stop.returncode, 0, stopped)
        self.assertEqual(select.returncode, 0, selected)
        group = self.loaded_group().removeprefix("sink_name=")
        self.assertEqual(
            json.loads(selected[0]),
            {"ok": True, "error": "", "selectedNames": ["raop_sink.a", "raop_sink.b"], "target": group},
        )
        self.assertEqual(self.saved()["groupModuleId"], 88)
        self.assertNothingLeft()

    def leave_a_group_whose_id_was_never_read(self, load, error):
        sinks = [{"index": 70, "name": "raop_sink.a"}, {"index": 71, "name": "raop_sink.b"}]
        self.fakes.queue("pactl", json.dumps(sinks), load)
        result = self.run_bridge("select", "raop_sink.a", "raop_sink.b")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(error, reply(result)["error"])
        self.assertFalse(self.state.exists())

    def test_a_group_whose_load_printed_no_id_goes_at_the_next_stop(self):
        self.leave_a_group_whose_id_was_never_read("not a number\n", "invalid literal for int()")
        self.assertNextStopUnloads(88)

    def test_a_group_whose_load_answer_was_lost_goes_at_the_next_stop(self):
        # A load-module past its 12 s deadline ends the same way: the helper
        # never reads an id, while the server may still load the group. One
        # byte over the 4 MiB output bound takes that path without the wait.
        self.leave_a_group_whose_id_was_never_read({"stdout": "x" * ((4 << 20) + 1)}, "printed more than")
        self.assertNextStopUnloads(88)

    def test_a_group_whose_cleanup_failed_goes_at_the_next_stop(self):
        # The group cannot become the default, and unloading it fails too.
        sinks = [{"index": 70, "name": "raop_sink.a"}, {"index": 71, "name": "raop_sink.b"}]
        self.fakes.queue(
            "pactl",
            json.dumps(sinks),
            "88\n",
            "alsa_output.local",
            {"stderr": "Failure: busy\n", "code": 1},
            "",
            ECHO_DEFAULT,
            "[]",
            {"stderr": "Connection failure\n", "code": 1},
        )
        result = self.run_bridge("select", "raop_sink.a", "raop_sink.b")
        self.assertEqual(reply(result), {"ok": False, "error": "AirPlay helper failed: Connection failure"})
        self.assertFalse(self.state.exists())
        self.assertNextStopUnloads(88)

    # ---- stop and status ---------------------------------------------------

    def test_stopping_borrowed_discovery_keeps_the_return_route_while_playing(self):
        self.write_state(discovery_state(27, "alsa_output.local", selectedNames=["raop_sink.a"]))
        self.fakes.queue("pactl", "raop_sink.a")
        result = self.run_bridge("stop", "--skip-restore")
        self.assertTrue(reply(result).get("active"), "automatic cleanup lost the borrowed selection")
        self.fakes.queue("pactl", LOCAL_SINKS, "raop_sink.a", "", ECHO_DEFAULT, "[]")
        restored = self.run_bridge("select")
        self.assertEqual(restored.returncode, 0, restored.stdout)
        self.assertEqual(reply(restored)["target"], "alsa_output.local")
        self.assertNothingLeft()

    def test_cleanup_requires_a_known_local_default_even_when_a_speaker_is_renamed(self):
        self.write_state(discovery_state(27, "alsa_output.local", moduleTag="a" * 32))
        initial = self.saved()
        for properties in ({"device.api": "raop"}, {"raop.name": "Kitchen"}, None):
            with self.subTest(properties=properties):
                sinks = [] if properties is None else [{"index": 63, "name": "kitchen", "properties": properties}]
                self.fakes.queue("pactl", "kitchen", json.dumps(sinks))
                result = self.run_bridge("stop", "--skip-restore")
                self.assertTrue(reply(result).get("active"), "an unknown or renamed AirPlay output lost discovery")
                self.assertEqual(self.saved(), initial)
                self.assertNothingLeft()

    def test_follow_default_never_overrides_a_new_selection_and_moves_apps_only_on_local(self):
        self.write_state(discovery_state(27, "alsa_output.old", selectedNames=["raop_sink.a"]))
        self.fakes.queue("pactl", "raop_sink.a")
        active = self.run_bridge("stop", "--follow-default")
        self.assertTrue(reply(active).get("active"), "automatic routing displaced the new AirPlay selection")
        self.assertEqual(self.fakes.argvs(), [GET_DEFAULT])
        streams = json.dumps([{"index": 5, "properties": {"application.name": "Music"}}])
        self.fakes.queue("pactl", "alsa_output.local", LOCAL_SINKS, streams, "", "alsa_output.local", LOCAL_SINKS)
        result = self.run_bridge("stop", "--follow-default")
        self.assertEqual(result.returncode, 0, result.stdout)
        move = ["pactl", "move-sink-input", "5", "@DEFAULT_SINK@"]
        self.assertEqual(self.fakes.argvs()[1:], [GET_DEFAULT, SINKS, STREAMS, move, GET_DEFAULT, SINKS])
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    def test_return_to_airplay_during_a_stream_move_keeps_discovery(self):
        state = discovery_state(27, "alsa_output.local", moduleTag="a" * 32, selectedNames=["raop_sink.a"])
        self.write_state(state)
        streams = json.dumps([{"index": i, "properties": {"application.name": "Music"}} for i in (5, 6)])
        self.fakes.queue("pactl", "alsa_output.local", LOCAL_SINKS, streams, {"hold": "move"})
        stop = self.spawn_bridge("stop", "--follow-default")
        wait_until(lambda: any(call[1] == "move-sink-input" for call in self.fakes.argvs()), "stream move starts")
        self.fakes.queue("pactl", "", "raop_sink.a")
        self.fakes.release("move")
        stopped = stop.communicate(timeout=60)
        self.assertEqual(stop.returncode, 0, stopped)
        self.assertTrue(json.loads(stopped[0]).get("active"), "cleanup lost the speaker selected during a move")
        targets = {call[2]: call[3] for call in self.fakes.argvs() if call[1] == "move-sink-input"}
        self.assertEqual(targets, {"5": "@DEFAULT_SINK@", "6": "@DEFAULT_SINK@"}, "an app stayed pinned locally")
        self.assertEqual(self.saved(), state)
        self.assertNotIn(MODULES, self.fakes.argvs())
        self.assertNothingLeft()

    def test_reopened_panel_follows_the_default_without_reselecting_a_stale_local_output(self):
        state = discovery_state(27, "alsa_output.old", selectedNames=["raop_sink.a"])
        self.write_state(state)
        self.fakes.queue("pactl", {"hold": "observe", "stdout": "raop_sink.a"})
        follow = self.spawn_bridge("select", "--follow-default")
        wait_until(lambda: follow.poll() is not None or GET_DEFAULT in self.fakes.argvs(), "read the live output")
        self.fakes.release("observe")
        observed = follow.communicate(timeout=60)
        self.assertEqual(follow.returncode, 0, observed)
        self.assertEqual(json.loads(observed[0])["selectedNames"], ["raop_sink.a"])
        self.assertEqual(self.saved(), state)
        self.assertEqual(self.fakes.argvs(), [GET_DEFAULT])

        local = "alsa_output.local"
        self.fakes.queue("pactl", local, LOCAL_SINKS, "[]", local, LOCAL_SINKS)
        result = self.run_bridge("select", "--follow-default")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(reply(result)["selectedNames"], [])
        self.assertEqual(self.saved()["restoreName"], local)
        self.assertNotIn("set-default-sink", [call[1] for call in self.fakes.argvs()])
        self.fakes.queue("pactl", LOCAL_SINKS, "raop_sink.a", "", ECHO_DEFAULT, "[]")
        self.assertEqual(reply(self.run_bridge("select"))["target"], local)
        self.assertNothingLeft()

    def test_stop_leaves_a_manually_configured_group_with_the_plugin_prefix(self):
        Path(str(self.state) + ".groups").write_text(json.dumps({"foamy_airplay_group_314158": 91}))
        self.fakes.queue("pactl", "91\tmodule-combine-sink\tsink_name=foamy_airplay_group_314159 sinks=raop_sink.a\n")
        result = self.run_bridge("stop", "--skip-restore")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn(["pactl", "unload-module", "91"], self.fakes.argvs())

    def test_group_cleanup_never_unloads_reused_module_id(self):
        self.write_state(
            {"groupModuleId": 42, "groupName": "foamy_airplay_group_1", "selectedNames": ["raop_sink.a", "raop_sink.b"]}
        )
        # The listed module has the recorded id and a different name.
        self.fakes.queue("pactl", "alsa_output.local", LOCAL_SINKS, "42\tmodule-combine-sink\tsink_name=someone_else\n")
        result = self.run_bridge("stop", "--skip-restore")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(reply(result), {"ok": True, "error": "", "restoreName": ""})
        self.assertEqual(self.fakes.argvs(), [GET_DEFAULT, SINKS, MODULES])
        self.assertFalse(self.state.exists())

    def test_stop_restores_audio_and_leaves_external_discovery_loaded(self):
        self.write_state(discovery_state(536870916, "alsa_output.creative", "62"))
        self.fakes.queue("pactl", "", "alsa_output.creative", "[]")
        result = self.run_bridge("stop")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(reply(result), {"ok": True, "error": "", "restoreName": "alsa_output.creative"})
        self.assertEqual(
            self.fakes.argvs(),
            [["pactl", "set-default-sink", "alsa_output.creative"], GET_DEFAULT, STREAMS],
        )
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    def test_stop_restores_the_requested_output_and_keeps_the_session_on_failure(self):
        self.write_state(discovery_state(30, "alsa_output.old"))
        saved = self.state.read_text()
        self.fakes.queue("pactl", {"stderr": "Failure: Access denied\n", "code": 1})
        result = self.run_bridge("stop", "--restore-id", "9", "--restore-name", "alsa_output.new")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(reply(result)["ok"])
        self.assertEqual(self.fakes.argvs(), [["pactl", "set-default-sink", "alsa_output.new"]])
        # The session stays so a retry can restore the output.
        self.assertEqual(self.state.read_text(), saved)

    def test_stop_leaves_untagged_discovery_even_with_a_legacy_owned_flag(self):
        # Reused module numbers make a boolean ownership claim insufficient.
        legacy = {**discovery_state(30), "owned": True}
        for record in (discovery_state(30), legacy, {**legacy, "owned": False}):
            with self.subTest(record=record):
                before = len(self.fakes.argvs())
                self.write_state(record)
                self.fakes.queue("pactl", "alsa_output.local", LOCAL_SINKS)
                result = self.run_bridge("stop", "--skip-restore")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(reply(result), {"ok": True, "error": "", "restoreName": ""})
                self.assertEqual(self.fakes.argvs()[before:], [GET_DEFAULT, SINKS])
                self.assertFalse(self.state.exists())

    def test_a_record_from_an_earlier_version_works_without_its_owned_flag(self):
        legacy = {**discovery_state(30, "alsa_output.local", "4"), "owned": True}
        self.write_state(legacy)
        self.fakes.queue("pactl", "30\tmodule-raop-discover\n")
        result = self.run_bridge("status")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            reply(result), {"ok": True, "active": True, "error": "", **discovery_state(30, "alsa_output.local", "4")}
        )
        self.fakes.queue("pactl", "30\tmodule-raop-discover\n")
        self.fakes.queue("avahi-browse", "")
        result = self.run_bridge("start")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("owned", reply(result))
        self.assertEqual(self.saved(), discovery_state(30, "alsa_output.local", "4"))
        self.assertNothingLeft()

    def test_module_listing_accepts_pulse_and_native_raop_names(self):
        listing = "\n536870916\tmodule-raop-discover\n27 libpipewire-module-raop-discover { }\nnot-an-id module-raop-discover\n"
        for module_id in (536870916, 27):
            self.write_state(discovery_state(module_id))
            self.fakes.queue("pactl", listing)
            result = self.run_bridge("status")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                reply(result),
                {"ok": True, "active": True, "error": "", **discovery_state(module_id)},
            )
            self.assertTrue(self.state.exists())

    def test_status_forgets_a_session_whose_module_is_gone(self):
        self.write_state(discovery_state(12))
        self.fakes.queue("pactl", "13\tmodule-raop-discover\n")
        result = self.run_bridge("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(reply(result), {"ok": True, "active": False, "error": ""})
        self.assertFalse(self.state.exists())

    def test_status_reports_the_last_line_of_a_pactl_failure(self):
        # A failed listing proves nothing about the module: the session stays.
        self.write_state(discovery_state(12))
        saved = self.state.read_text()
        self.fakes.queue(
            "pactl", {"stdout": "ignored", "stderr": "Connection failure\nConnection refused\n", "code": 1}
        )
        result = self.run_bridge("status")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "active": False, "error": "Connection refused"})
        self.assertEqual(self.state.read_text(), saved)

    def test_start_and_stop_require_a_local_restore_target(self):
        for verb in ("start", "stop"):
            for name in ("raop_sink.kitchen", "foamy_airplay_group_7"):
                with self.subTest(verb=verb, name=name):
                    result = self.run_bridge(verb, "--restore-name", name)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(self.fakes.argvs(), [])
                    self.assertFalse(self.state.exists())

    def test_unreadable_session_blocks_actions_and_preserves_ownership(self):
        complete = json.dumps(discovery_state(31)).encode()
        duplicates = dict(
            discovery_state(31),
            groupModuleId=42,
            groupName="foamy_airplay_group_1",
            selectedNames=["raop_sink.a", "raop_sink.a"],
        )
        for data, mode in (
            (b"{not json", 0o600),
            (complete + b" " * (1 << 20), 0o600),
            (complete, 0o666),
            (json.dumps({**discovery_state(31), "owned": "yes"}).encode(), 0o600),
            (json.dumps(discovery_state(31, moduleTag="")).encode(), 0o600),
            (json.dumps(discovery_state(31, moduleTag="x" * 32)).encode(), 0o600),
            (b'{"owned":true}', 0o600),
            (b'{"groupModuleId":9}', 0o600),
            (json.dumps(discovery_state(-1)).encode(), 0o600),
            (b'{"peers":[]}', 0o600),
            (json.dumps(duplicates).encode(), 0o600),
            (json.dumps(discovery_state(31, "raop_sink.kitchen", "2")).encode(), 0o600),
            (json.dumps(discovery_state(31, "foamy_airplay_group_7", "2")).encode(), 0o600),
            (b'{"groupModuleId":40,"groupName":"foamy_airplay_group_7"}', 0o600),
            (json.dumps({k: v for k, v in duplicates.items() if k != "selectedNames"}).encode(), 0o600),
            (b'{"restoreId":"2","restoreName":"raop_sink.kitchen","selectedNames":[]}', 0o600),
            (b'{"restoreId":"2","restoreName":"foamy_airplay_group_7","selectedNames":[]}', 0o600),
            (b'{"restoreId":"","restoreName":"","selectedNames":["raop_sink.a"]}', 0o600),
            (b'{"peers":[],"selectedNames":["raop_sink.a"]}', 0o600),
            (b'{"owned":true,"moduleId":31}', 0o600),
            (b'{"owned":true,"moduleId":31,"restoreId":"","restoreName":""}', 0o600),
            (b'{"restoreName":"local","restoreId":"4"}', 0o600),
            (b'{"restoreId":"4","selectedNames":["raop_sink.a"]}', 0o600),
            (b'{"selectedNames":["raop_sink.a","raop_sink.b"]}', 0o600),
            (b'{"selectedNames":[]}', 0o600),
            (json.dumps(discovery_state(31, peers=[{"address": 17}])).encode(), 0o600),
            (b'{"restoreId":"4","restoreName":{},"selectedNames":[]}', 0o600),
            (b'{"selectedNames":[false]}', 0o600),
            (b'{"restoreId":"","restoreName":"","selectedNames":[]}', 0o600),
            (b'{"ok":true,"active":true}', 0o600),
        ):
            for args in (("stop", "--skip-restore"), ("start",), ("select",), ("status",)):
                with self.subTest(record=data[:100], mode=mode, action=args[0]):
                    self.state.write_bytes(data)
                    self.state.chmod(mode)
                    result = self.run_bridge(*args)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(reply(result)["ok"])
                    self.assertEqual(self.state.read_bytes(), data)
                    self.assertEqual(self.fakes.argvs(), [])

    def test_oversize_discovery_preserves_the_session_for_stop(self):
        state = discovery_state(31, "local")
        self.write_state(state)

        def receiver(i, model):
            return f'=;eth0;IPv4;Room{i};RAOP;local;a.local;192.0.2.1;7000;"am={model}"\n'

        # A single bad record, too many receivers, and valid records whose
        # combined JSON exceeds the limit must all leave a stoppable session.
        for listing in (
            receiver(0, "x" * (1 << 20)),
            "".join(receiver(i, "") for i in range(257)),
            "".join(receiver(i, "x" * 4200) for i in range(256)),
        ):
            with self.subTest(bytes=len(listing)):
                self.fakes.queue("pactl", "31\tmodule-raop-discover\n")
                self.fakes.queue("avahi-browse", listing)
                result = self.run_bridge("start")
                self.assertNotEqual(result.returncode, 0)
                self.assertIs(reply(result)["active"], True)
                self.assertEqual(self.saved(), state)
        self.fakes.queue("pactl", "alsa_output.local", LOCAL_SINKS)
        self.assertEqual(self.run_bridge("stop", "--skip-restore").returncode, 0)
        self.assertNotIn(["pactl", "unload-module", "31"], self.fakes.argvs())
        self.assertFalse(self.state.exists())

    def test_a_missing_tool_still_answers_in_json(self):
        os.unlink(self.fakes.bin / "pactl")
        self.write_state(discovery_state(1, "alsa_output.local"))
        result = self.run_bridge("stop")
        self.assertEqual(result.returncode, 1)
        payload = reply(result)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"].startswith("AirPlay helper failed: "), payload)
        self.assertTrue(self.state.exists())

    def test_status_keeps_the_session_when_pactl_cannot_run(self):
        # pactl missing (or past its deadline) says nothing about the module:
        # forgetting the session would lose its restore target and group.
        self.write_state(discovery_state(12))
        saved = self.state.read_text()
        os.unlink(self.fakes.bin / "pactl")
        result = self.run_bridge("status")
        self.assertEqual(result.returncode, 1)
        payload = reply(result)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"].startswith("AirPlay helper failed: "), payload)
        self.assertEqual(self.state.read_text(), saved)

    # ---- start and discovery -----------------------------------------------

    def test_start_reuses_a_module_loaded_elsewhere(self):
        self.fakes.queue("pactl", "27\tlibpipewire-module-raop-discover\n")
        self.fakes.queue("avahi-browse", "")
        result = self.run_bridge("start", "--restore-id", "62", "--restore-name", "alsa_output.creative")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = reply(result)
        self.assertEqual(
            payload,
            {
                "ok": True,
                "error": "",
                "moduleId": 27,
                "restoreId": "62",
                "restoreName": "alsa_output.creative",
                "peers": [],
            },
        )
        self.assertEqual(self.fakes.argvs(), [MODULES, AVAHI])
        self.assertEqual(self.saved(), {k: v for k, v in payload.items() if k not in ("ok", "error")})

    def test_start_keeps_the_remembered_module_group_and_restore_target(self):
        self.write_state(
            {
                "moduleId": 31,
                "owned": True,
                "restoreId": "5",
                "restoreName": "alsa_output.kept",
                "groupModuleId": 32,
                "groupName": "foamy_airplay_group_3",
                "selectedNames": ["raop_sink.a", "raop_sink.b"],
                "peers": [
                    {
                        "name": "old",
                        "hostname": "room.local",
                        "address": "192.0.2.1",
                        "port": 7000,
                        "model": "",
                        "vendor": "",
                    }
                ],
                "extra": 1,
            }
        )
        self.fakes.queue("pactl", "30\tmodule-raop-discover\n31\tmodule-raop-discover\n")
        self.fakes.queue("avahi-browse", {"stdout": "", "code": 255})
        result = self.run_bridge("start", "--restore-id", "", "--restore-name", "")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.saved(),
            {
                "moduleId": 31,
                "restoreId": "5",
                "restoreName": "alsa_output.kept",
                "peers": [],
                "groupModuleId": 32,
                "groupName": "foamy_airplay_group_3",
                "selectedNames": ["raop_sink.a", "raop_sink.b"],
            },
        )

    def test_avahi_records_become_deduplicated_receiver_metadata(self):
        output = (
            "+;eth0;IPv4;020000000002\\064Stue;AirTunes Remote Audio;local\n"
            "=;eth0;IPv6;020000000002\\064Stue;AirTunes Remote Audio;local;Sonos-020000000002.local;"
            'fe80::1;7000;"cn=0,1" "am=Beam"\n'
            "=;eth0;IPv4;020000000002\\064Stue;AirTunes Remote Audio;local;Sonos-020000000002.local;"
            '192.0.2.17;7000;"cn=0,1" "am=Beam"\n'
            "=;eth0;IPv4;Kj\\195\\184kken;AirTunes Remote Audio;local;kitchen.local;192.0.2.18;7000;"
            '"am=One" "x=a\\"b"\n'
            '=;eth0;IPv6;KJ\\195\\184KKEN;AirTunes Remote Audio;local;kitchen.local;fe80::2;7000;"am=Two"\n'
            '=;eth0;IPv4;Hall\\999;AirTunes Remote Audio;local;hall.local;192.0.2.19;+7001;"am=A" "am=B;C"\n'
        )
        self.fakes.queue("pactl", "27\tmodule-raop-discover\n")
        self.fakes.queue("avahi-browse", output)
        result = self.run_bridge("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            reply(result)["peers"],
            [
                {
                    "name": "Stue",
                    "hostname": "Sonos-020000000002.local",
                    "address": "192.0.2.17",
                    "port": 7000,
                    "vendor": "Sonos",
                    "model": "Beam",
                },
                {
                    "name": "Kjøkken",
                    "hostname": "kitchen.local",
                    "address": "192.0.2.18",
                    "port": 7000,
                    "vendor": "",
                    "model": "One",
                },
                {
                    "name": "Hall\\999",
                    "hostname": "hall.local",
                    "address": "192.0.2.19",
                    "port": 7001,
                    "vendor": "",
                    "model": "B;C",
                },
            ],
        )

    def test_malformed_avahi_record_is_skipped_not_fatal(self):
        output = (
            '=;eth0;IPv4;Kitchen;AirTunes Remote Audio;local;kitchen.local;192.0.2.20;notaport;"am=One"\n'
            '=;eth0;IPv4;Hall;AirTunes Remote Audio;local;hall.local;192.0.2.21;99999;"am=One"\n'
            '=;eth0;IPv4;Zero;AirTunes Remote Audio;local;zero.local;192.0.2.22;0;"am=One"\n'
            "=;eth0;IPv4;Short;record\n"
            '=;eth0;IPv4;Stue;AirTunes Remote Audio;local;stue.local;192.0.2.17;7000;"am=Beam"\n'
        )
        self.fakes.queue("pactl", "27\tmodule-raop-discover\n")
        self.fakes.queue("avahi-browse", output)
        peers = reply(self.run_bridge("start"))["peers"]
        self.assertEqual([peer["name"] for peer in peers], ["Stue"])
        self.assertEqual(peers[0]["port"], 7000)

    def test_remembered_outputs_named_like_the_help_option_are_values(self):
        self.fakes.queue("pactl", "27\tmodule-raop-discover\n")
        self.fakes.queue("avahi-browse", "")
        result = self.run_bridge("start", "--restore-id", "-h", "--restore-name", "--help")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = reply(result)
        self.assertEqual((payload["restoreId"], payload["restoreName"]), ("-h", "--help"))

    def test_inspecting_modules_failure_is_reported(self):
        self.fakes.queue("pactl", {"code": 1})
        result = self.run_bridge("start")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "Could not inspect PipeWire modules"})

    def loaded_discovery(self):
        load = self.fakes.argvs()[1]
        self.assertEqual(load[:3], ["pactl", "load-module", "module-raop-discover"])
        return f"536870916\tmodule-raop-discover\t{' '.join(load[3:])}\t\n"

    @needs_namespace(RAOP_DIR)
    def test_closing_a_local_session_removes_the_discovered_outputs(self):
        self.fakes.bind_raop(installed=True)
        self.fakes.queue("pactl", "", "536870916\n")
        self.fakes.queue("avahi-browse", "")
        result = self.run_bridge("start", "--restore-id", "62", "--restore-name", "alsa_output.creative")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = reply(result)
        self.assertTrue(payload["ok"])
        self.assertNotIn("owned", payload)
        self.assertEqual(payload["moduleId"], 536870916)
        listing = self.loaded_discovery()
        self.assertEqual(self.saved()["restoreName"], "alsa_output.creative")
        # Opening the panel again on the same session must retain ownership.
        self.fakes.queue("pactl", listing, "", "alsa_output.creative", "[]", listing, "")
        self.fakes.queue("avahi-browse", "")
        self.assertEqual(self.run_bridge("start").returncode, 0)
        result = self.run_bridge("stop")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.fakes.argvs()[2:],
            [
                AVAHI,
                MODULES,
                AVAHI,
                ["pactl", "set-default-sink", "alsa_output.creative"],
                GET_DEFAULT,
                STREAMS,
                MODULES,
                ["pactl", "unload-module", "536870916"],
            ],
        )
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    @needs_namespace(RAOP_DIR)
    def test_reused_discovery_id_does_not_confer_ownership(self):
        self.fakes.bind_raop(installed=True)
        self.fakes.queue("pactl", "", "31\n", "alsa_output.local", LOCAL_SINKS, "31\tmodule-raop-discover\t\t\n")
        self.fakes.queue("avahi-browse", "")
        self.assertEqual(self.run_bridge("start").returncode, 0)
        result = self.run_bridge("stop", "--skip-restore")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.fakes.argvs()[-1], MODULES)
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    @needs_namespace(RAOP_DIR)
    def test_interrupted_load_is_recovered_and_failed_unload_can_be_retried(self):
        self.fakes.bind_raop(installed=True)
        self.fakes.queue("pactl", "", {"stop_helper": True})
        self.assertNotEqual(self.run_bridge("start").returncode, 0)
        listing = self.loaded_discovery()
        local = "alsa_output.local"
        self.fakes.queue("pactl", listing, local, LOCAL_SINKS, listing, {"code": 1, "stderr": "busy"})
        self.assertTrue(reply(self.run_bridge("status"))["active"])
        failed = self.run_bridge("stop", "--skip-restore")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("busy", reply(failed)["error"])
        self.assertTrue(self.state.exists())
        self.fakes.queue("pactl", local, LOCAL_SINKS, listing, "")
        self.assertEqual(self.run_bridge("stop", "--skip-restore").returncode, 0)
        self.assertEqual(self.fakes.argvs()[-1], ["pactl", "unload-module", "536870916"])
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    @needs_namespace(RAOP_DIR)
    def test_a_scan_that_cannot_run_leaves_a_session_for_the_next_stop(self):
        # avahi-browse is optional, and it can also time out: the start fails
        # after it loaded discovery. The panel still has to end the session.
        self.fakes.bind_raop(installed=True)
        os.unlink(self.fakes.bin / "avahi-browse")
        self.fakes.queue("pactl", "", "536870916\n")
        result = self.run_bridge("start", "--restore-id", "62", "--restore-name", "alsa_output.creative")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("avahi-browse", reply(result)["error"])
        self.assertIs(reply(result)["active"], True)
        self.assertEqual(self.saved()["restoreName"], "alsa_output.creative")
        self.fakes.queue("pactl", "alsa_output.local", LOCAL_SINKS, self.loaded_discovery(), "")
        result = self.run_bridge("stop", "--skip-restore")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.fakes.argvs()[2:], [GET_DEFAULT, SINKS, MODULES, ["pactl", "unload-module", "536870916"]])
        self.assertFalse(self.state.exists())
        self.assertNothingLeft()

    def test_a_failed_scan_with_discovery_from_elsewhere_leaves_a_session(self):
        # Reused discovery is saved before the scan too, so a failed scan
        # reports an active session that the panel can end.
        os.unlink(self.fakes.bin / "avahi-browse")
        self.fakes.queue("pactl", "27\tlibpipewire-module-raop-discover\n")
        result = self.run_bridge("start", "--restore-id", "62", "--restore-name", "alsa_output.creative")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIs(reply(result)["active"], True)
        self.assertEqual(self.saved(), discovery_state(27, "alsa_output.creative", "62"))
        self.assertEqual(self.fakes.argvs(), [MODULES])

    @needs_namespace(RAOP_DIR)
    def test_a_start_that_cannot_save_ownership_never_loads_discovery(self):
        self.fakes.bind_raop(installed=True)
        blocked = self.fakes.root / "a-file"
        self.fakes.queue("pactl", {"hold": "list"})
        process = self.spawn_bridge("start", env={"FOAMY_AUDIO_AIRPLAY_STATE": str(blocked / "state.json")})
        wait_until(lambda: self.fakes.argvs() == [MODULES], "discovery module listing starts")
        blocked.write_text("")
        self.fakes.release("list")
        stdout, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 1, stdout + stderr)
        self.assertTrue(json.loads(stdout)["error"].startswith("AirPlay helper failed: cannot create "), stdout)
        self.assertEqual(self.fakes.argvs(), [MODULES])
        self.assertNothingLeft()

    @needs_namespace(RAOP_DIR)
    def test_failed_module_load_passes_on_pactl_status(self):
        self.fakes.bind_raop(installed=True)
        self.fakes.queue("pactl", "", {"stderr": "Failure: Module initialization failed\n", "code": 3}, "")
        result = self.run_bridge("start")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(reply(result), {"ok": False, "error": "Failure: Module initialization failed"})
        self.assertFalse(self.state.exists())

    @needs_namespace(RAOP_DIR)
    def test_invalid_module_id_is_reported(self):
        self.fakes.bind_raop(installed=True)
        self.fakes.queue("pactl", "", "not a number\n", "")
        result = self.run_bridge("start")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(reply(result), {"ok": False, "error": "PipeWire returned an invalid AirPlay module id"})

    @needs_namespace(RAOP_DIR)
    def test_missing_pipewire_support_is_actionable(self):
        self.fakes.bind_raop(installed=False)
        self.fakes.queue("pactl", "")
        result = self.run_bridge("start")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(reply(result), {"ok": False, "error": "AirPlay support is not installed (pipewire-zeroconf)"})
        self.assertEqual(self.fakes.argvs(), [MODULES])


if __name__ == "__main__":
    unittest.main()
