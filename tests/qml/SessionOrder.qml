import QtQuick
import Quickshell
import Quickshell.Io
import "harness"
import "plugin" as Audio
import "plugin/kit"

// The order of the AirPlay session's helper calls against the gated fake of
// tests/runtime.py (SESSION_HELPER), which holds the first and third status
// and the first stop until this scene releases them. A status answers what
// the session was when it began, so a held one is stale by the time it
// answers. tests/runtime.py checks the helper's call log.
//   1. A popup opens while the startup status is held: no start runs before
//      that status answers, and its stale "inactive" starts no second scan.
//   2. The empty-scan deadline belongs to the popup: after the close, an
//      output that is still binding keeps the session past the deadline.
//   3. That output binds as AirPlay: the session stays.
//   4. A popup opens during the stop that its close began: one new scan.
//   5. A status in flight when the last panel goes away (teardown) is stale:
//      its "active" does not bring the stopped session back.
ShellRoot {
  id: shell
  readonly property var service: Audio.AudioService
  property int checks: 0
  property int failures: 0
  property string released: ""
  readonly property string order: Quickshell.env("FOAMY_RECHECK_ORDER")

  function check(ok, label) {
    checks++
    if (!ok) {
      failures++
      console.log("FOAMY FAIL session order " + label)
    }
  }
  function eq(actual, expected, label) {
    check(actual === expected, label + ": got " + JSON.stringify(actual) + ", expected " + JSON.stringify(expected))
  }

  // A default output PipeWire has bound but not described yet.
  QtObject {
    id: bindingSink
    property string name: ""
    property var audio: null
    property bool ready: false
    property var properties: ({})
  }
  QtObject {
    id: laterSink
    property string name: ""
    property var audio: null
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
  FileView {
    id: gates
    path: Quickshell.env("FOAMY_OUT") + "/release"
    preload: false
    blockWrites: true
    onSaveFailed: function (error) {
      shell.check(false, "writing the release file failed: " + FileViewError.toString(error))
    }
  }
  function release(gate) {
    released += gate + "\n"
    gates.setText(released)
  }
  // A wait that timed out has logged its failure: the scene ends there.
  function until(condition, then, label) {
    wait.waitFor(condition, 10000, function (ok) {
      if (ok)
        then()
      else
        finish()
    }, label)
  }

  Component.onCompleted: {
    // Create the service (and its startup status) before the popup opens.
    service.resolveVolumeSink()
    member.demanding = true
    until(function () {
      return shell.service.wanted
    }, startupHeld, "the popup wants discovery")
  }

  function startupHeld() {
    // Long enough for a start the service would begin at once.
    wait.after(500, function () {
      eq(service.airplayScanning, true, "the open popup shows loading while the startup status runs")
      release("status1")
      until(function () {
        return !shell.service.airplayBusy && shell.service.airplayDiscoveryActive && shell.service.airplayScanState === "scanning"
      }, closeWhileBinding, "the scan starts after the startup status")
    })
  }

  // Reopen a session used in this shell while the helper holds its status
  // reply. Deliver the local output switch or popup close on either side.
  function checkReopen() {
    bindingSink.properties = {
      "device.api": "raop"
    }
    bindingSink.name = "raop_sink.Kitchen.local"
    bindingSink.ready = true
    service.sink = bindingSink
    member.demanding = false
    until(() => !service.wanted, function () {
      if (order === "local-during-stop" || order === "reopen-during-stop") {
        service.sink = null
        until(() => service.airplayStopping, function () {
          if (order === "reopen-during-stop") {
            member.demanding = true
            until(() => service.wanted, function () {
              changeDuringRecheck(() => release("stop1"))
              finishRecheck()
            }, "the popup reopens before cleanup settles")
            return
          }
          changeDuringRecheck(() => release("stop1"))
          until(() => !service.airplayBusy, function () {
            eq(service.airplayDiscoveryActive, false, "a local output bound during cleanup ends the retained session")
            service.sink = null
            finish()
          }, "cleanup rechecked the latest output")
        }, "the first cleanup is in flight")
        return
      }
      if (order === "disconnect" || order === "still-playing") {
        service.sink = null
        if (order === "still-playing")
          service.sink = bindingSink
        release("stop1")
        if (order === "still-playing") {
          until(() => !service.airplayBusy, function () {
            eq(service.airplayDiscoveryActive, true, "cleanup preserves the AirPlay session the helper found playing")
            service.sink = null
            until(() => !service.airplayBusy && !service.airplayDiscoveryActive, finish, "a later disconnect ends the session")
          }, "the helper left the session active")
          return
        }
        until(() => !service.airplayDiscoveryActive && !service.airplayBusy, finish, "disconnect after close ends the owned session")
        return
      }
      member.demanding = true
      until(() => service.wanted && service.airplayBusy, function () {
        release("stop1")
        if (order.endsWith("first"))
          changeDuringRecheck(() => release("status2"))
        else {
          release("status2")
          until(() => !service.airplayBusy, () => changeDuringRecheck(finishRecheck), "the status settled before the change")
          return
        }
        finishRecheck()
      }, "the reopened popup has a pending status")
    }, "the selected AirPlay sink keeps its session after close")
  }

  function changeDuringRecheck(done) {
    if (order.startsWith("close")) {
      service.sink = null
      member.demanding = false
      until(() => !service.wanted, done, "the popup released the session")
    } else {
      laterSink.name = "alsa_output.usb"
      laterSink.ready = true
      service.sink = laterSink
      done()
    }
  }

  function finishRecheck() {
    until(() => !service.airplayBusy && (!order.startsWith("close") || !service.wanted), function () {
      if (order.startsWith("close")) {
        eq(service.airplayDiscoveryActive, false, "a rechecked session ends even with no default sink")
        finish()
      } else {
        member.demanding = false
        until(() => !service.wanted && !service.airplayBusy, function () {
          service.sink = null
          finish()
        }, "release after the local output switch")
      }
    }, "the recheck and requested operations have settled")
  }

  function finishHeldFollow() {
    release("stop1")
    release("follow")
    until(() => !service.airplayBusy, function () {
      eq(service.airplayDiscoveryActive, false, "a deferred stop releases discovery")
      if (order === "empty-during-follow" || order === "failure-before-expiry")
        eq(service.airplayScanState, "empty", "the empty-scan deadline survives group cleanup")
      service.sink = null
      finish()
    }, "the held follow and its cleanup have finished")
  }

  function closeWhileBinding() {
    if (order === "failure-during-follow" || order === "external-during-follow" || order === "failure-before-expiry" || order === "empty-during-follow") {
      if (order === "external-during-follow") {
        bindingSink.name = "raop_sink.kitchen"
        bindingSink.ready = true
        service.sink = bindingSink
        eq(service.selectedAirplayNames.length, 0, "a speaker chosen outside the panel has no saved selection")
      }
      changeDuringRecheck(function () {
        until(() => service.airplaySelecting, function () {
          if (order === "empty-during-follow") {
            service.expireAirplayScan()
            finishHeldFollow()
          } else if (order === "failure-before-expiry") {
            release("follow")
            until(() => !service.airplayBusy && service.airplayScanState === "error", function () {
              service.expireAirplayScan()
              finishHeldFollow()
            }, "the move fails before the scan deadline")
          } else {
            member.demanding = false
            until(() => !service.wanted, finishHeldFollow, "panel closed before the failed move")
          }
        }, "local observation is pending")
      })
      return
    }
    if (order === "local-during-follow") {
      bindingSink.name = "foamy_airplay_group_123"
      bindingSink.ready = true
      service.sink = bindingSink
      changeDuringRecheck(function () {
        until(() => service.airplaySelecting, function () {
          service.sink = {
            name: "alsa_output.second",
            ready: true,
            properties: {}
          }
          release("follow")
          release("stop1")
          finishRecheck()
        }, "group cleanup holds the first local observation")
      })
      return
    }
    if (order === "switch-during-select") {
      bindingSink.name = "raop_sink.kitchen"
      bindingSink.ready = true
      service.sink = bindingSink
      service.selectAirplaySink({
        name: "raop_sink.office"
      })
      until(() => service.airplaySelecting, function () {
        changeDuringRecheck(() => release("select"))
        until(() => !service.airplayBusy && service.airplayScanState === "error", function () {
          release("stop1")
          finishRecheck()
        }, "adding the second speaker failed before close")
      }, "adding a second speaker")
      return
    }
    if (order === "select-failure" || order === "local-during-select") {
      bindingSink.name = "raop_sink.kitchen"
      service.selectAirplaySink(bindingSink)
      until(() => service.airplaySelecting, function () {
        member.demanding = false
        until(() => !service.wanted, function () {
          if (order === "local-during-select") {
            bindingSink.ready = true
            service.sink = bindingSink
            changeDuringRecheck(() => release("select"))
          } else
            release("select")
          release("stop1")
          until(() => !service.airplayBusy && !service.airplayDiscoveryActive, function () {
            service.sink = null
            finish()
          }, "closing during selection ends the unused session once the output is local")
        }, "the popup closed during selection")
      }, "speaker selection started")
      return
    }
    if (order) {
      checkReopen()
      return
    }
    service.sink = bindingSink
    member.demanding = false
    until(function () {
      return !shell.service.wanted
    }, function () {
      eq(service.airplayStopping, false, "no stop under an output that is still binding")
      eq(service.airplayScanning, false, "a closed popup searches no more")
      // Past the eight-second empty-scan deadline of the scan above.
      wait.after(9000, bindAirplay)
    }, "the popup lets go")
  }

  function bindAirplay() {
    eq(service.airplayDiscoveryActive, true, "the closed popup's deadline leaves the session to the binding output")
    eq(service.airplayStopping, false, "no stop after the closed popup's deadline")
    eq(service.airplayScanState === "empty", false, "the closed popup's deadline reports no empty scan")
    bindingSink.properties = {
      "device.api": "raop"
    }
    bindingSink.name = "raop_sink.Kitchen.local"
    bindingSink.ready = true
    eq(service.airplayStopping, false, "an AirPlay output keeps the session")
    eq(service.airplayDiscoveryActive, true, "the AirPlay output's session stays")
    reopenDuringStop()
  }

  function reopenDuringStop() {
    member.demanding = true
    until(function () {
      return shell.service.wanted && !shell.service.airplayBusy && shell.service.airplayScanState === "results"
    }, function () {
      service.sink = null
      member.demanding = false
      until(function () {
        return !shell.service.wanted && shell.service.airplayStopping
      }, function () {
        member.demanding = true
        until(function () {
          return shell.service.wanted
        }, function () {
          release("stop1")
          until(function () {
            return !shell.service.airplayBusy && shell.service.airplayDiscoveryActive && shell.service.airplayScanState === "scanning"
          }, staleAfterTeardown, "a popup opened during the stop gets a new scan")
        }, "the popup opens again during the stop")
      }, "closing stops the session")
    }, "reopening checks the active session")
  }

  function staleAfterTeardown() {
    service.sink = laterSink
    member.demanding = false
    until(function () {
      return !shell.service.wanted && !shell.service.airplayBusy
    }, function () {
      eq(service.airplayDiscoveryActive, true, "the session stays under an output that is still binding")
      member.demanding = true
      until(function () {
        return shell.service.wanted && shell.service.airplayBusy
      }, function () {
        service.sink = null
        service.teardown()
        eq(service.airplayDiscoveryActive, false, "teardown ends the session")
        release("status3")
        until(function () {
          return !shell.service.airplayBusy
        }, function () {
          eq(service.airplayDiscoveryActive, false, "a status from before teardown is stale")
          eq(service.airplayScanning, false, "a status from before teardown starts no scan")
          member.demanding = false
          until(function () {
            return !shell.service.wanted
          }, finish, "the popup closes")
        }, "the held status answers")
      }, "reopening checks the session again")
    }, "the popup lets go again")
  }

  function finish() {
    console.log("FOAMY RESULT session order " + checks + " checks, " + failures + " failures (a wait that timed out is reported on its own line)")
    console.log("FOAMY DONE")
    Qt.quit()
  }
}
