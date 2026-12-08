import QtQuick
import Quickshell
import "harness"
import "plugin" as Audio
import "plugin/kit"

// An AirPlay discovery session left behind by a shell that crashed with the
// popup open: the fake helper's `status` reports it active (tests/runtime.py).
// The service stops it only under a known, bound output that is not AirPlay;
// offscreen there is no PipeWire, so the startup status leaves it running.
ShellRoot {
  id: shell
  readonly property var service: Audio.AudioService
  property int checks: 0
  property int failures: 0

  function check(ok, label) {
    checks++
    if (!ok) {
      failures++
      console.log("FOAMY FAIL leftover " + label)
    }
  }
  function eq(actual, expected, label) {
    check(actual === expected, label + ": got " + JSON.stringify(actual) + ", expected " + JSON.stringify(expected))
  }

  QtObject {
    id: lateSink
    property string name: ""
    property bool ready: false
    property var properties: ({})
  }

  FoamyMember {
    id: member
    scope: "audio"
  }

  FoamyWait {
    id: wait
  }

  Component.onCompleted: wait.waitFor(function () {
    return shell.service.airplayDiscoveryActive
  }, 10000, statusSeen, "status reports the leftover session")

  function statusSeen() {
    eq(service.wanted, false, "no popup wants discovery")
    eq(service.sink, null, "no default output offscreen")
    eq(service.airplayStopping, false, "no stop while the default output is unknown")
    // An unsolicited startup status must survive the full eight-second empty-scan deadline.
    wait.after(8500, bindLocal)
  }

  function bindLocal() {
    eq(service.airplayDiscoveryActive, true, "unknown output preserves discovery past the scan deadline")
    service.teardown()
    eq(service.airplayDiscoveryActive, true, "unloading a panel leaves the unknown startup output alone")
    // PipeWire binds the default first, then supplies its name/properties.
    // A renamed RAOP sink can only be identified from those properties.
    service.sink = lateSink
    eq(service.airplayStopping, false, "the newly bound default has no name or properties")
    lateSink.name = "alsa_output.speakers"
    eq(service.airplayStopping, false, "a name alone does not make the default ready")
    eq(service.stopUnwantedDiscovery({
      name: "alsa_output.speakers",
      ready: false
    }), false, "not before the output is bound")
    eq(service.stopUnwantedDiscovery({
      name: "raop_sink.Kitchen.local",
      ready: true,
      properties: {
        "device.api": "raop"
      }
    }), false, "never under an AirPlay output")
    eq(service.stopUnwantedDiscovery({
      name: "foamy_airplay_group_1",
      ready: true,
      properties: {}
    }), false, "never under an AirPlay group")
    eq(service.airplayStopping, false, "nothing stopped so far")
    lateSink.ready = true
    eq(service.airplayStopping, true, "a late local output stops abandoned discovery")
    eq(service.stopUnwantedDiscovery(lateSink), false, "one stop at a time")
    wait.waitFor(function () {
      return !shell.service.airplayDiscoveryActive && !shell.service.airplayBusy
    }, 10000, stopped, "the leftover session stopped")
  }

  function stopped() {
    eq(service.airplayScanState, "idle", "discovery idle after the stop")
    eq(service.stopUnwantedDiscovery({
      name: "alsa_output.speakers",
      ready: true,
      properties: {}
    }), false, "nothing left to stop")
    service.sink = null
    service.applyAirplayStatus(0, '{"ok":true,"active":true}')
    lateSink.ready = false
    lateSink.name = "living-room"
    service.sink = lateSink
    wait.after(8500, bindAirplay)
  }

  function bindAirplay() {
    eq(service.airplayDiscoveryActive, true, "unbound RAOP output survives the scan deadline")
    lateSink.properties = {
      "device.api": "raop"
    }
    lateSink.ready = true
    eq(service.airplayStopping, false, "late RAOP properties preserve the playing sink")

    service.sink = {
      name: "alsa_output.usb",
      id: 17,
      ready: true,
      properties: {}
    }
    wait.waitFor(function () {
      return !shell.service.airplayDiscoveryActive && !shell.service.airplayBusy
    }, 10000, requestScan, "switching from AirPlay routes to the chosen local device")
  }

  function requestScan() {
    service.sink = null
    service.applyAirplayStatus(0, '{"ok":true,"active":true}')
    member.demanding = true
    wait.waitFor(function () {
      return !shell.service.airplayDiscoveryActive && shell.service.airplayScanState === "empty"
    }, 12000, finished, "an explicitly requested empty scan still times out")
  }

  function finished() {
    console.log("FOAMY RESULT leftover " + checks + " checks, " + failures + " failures (a wait that timed out is reported on its own line)")
    console.log("FOAMY DONE")
    Qt.quit()
  }
}
