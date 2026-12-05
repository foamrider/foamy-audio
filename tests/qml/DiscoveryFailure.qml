import QtQuick
import Quickshell
import Quickshell.Io
import "harness"
import "plugin" as Audio
import "plugin/kit"

ShellRoot {
  id: shell

  readonly property var service: Audio.AudioService
  readonly property bool commandFailure: Quickshell.env("FOAMY_MODE") !== "nonzero"
  FoamyMember {
    id: member
    scope: "audio"
  }
  FoamyWait {
    id: wait
  }
  function until(test, next, label) {
    wait.waitFor(test, 5000, function (ok) {
      if (ok)
        next()
      else
        Qt.quit()
    }, label)
  }
  function done() {
    console.log("FOAMY DONE")
    Qt.quit()
  }
  FileView {
    id: releaseGate
    path: Quickshell.env("FOAMY_OUT") + "/release"
  }
  Component.onCompleted: {
    // Force singleton creation before joining demand.
    service.resolveVolumeSink()
    member.demanding = true
    if (Quickshell.env("FOAMY_MODE") === "interrupted-close") {
      until(function () {
        return service.airplayScanState === "error"
      }, function () {
        member.demanding = false
        until(function () {
          return !service.wanted
        }, function () {
          releaseGate.setText("closed")
          until(function () {
            return !service.airplayBusy && service.airplayScanState === "idle" && !service.airplayDiscoveryActive
          }, done, "late recovery ends the session when the popup already closed")
        }, "popup releases demand before the recovery reply")
      }, "scan interrupted while the recovery reply is held")
      return
    }
    if (Quickshell.env("FOAMY_MODE") === "interrupted") {
      until(function () {
        return !service.airplayBusy && service.airplayDiscoveryActive && service.airplayScanState === "error" && service.airplayError !== ""
      }, function () {
        member.demanding = false
        until(function () {
          return !service.wanted && !service.airplayDiscoveryActive && !service.airplayBusy
        }, done, "closing ends the session recovered after an interrupted scan")
      }, "status recovers the saved session and preserves the scan error")
      return
    }
    until(function () {
      return !service.airplayBusy && service.airplayScanState === "error" && !service.airplayDiscoveryActive
    }, commandFailure ? failedStopLaunch : retryScan, "failed start settles without accepting a success payload")
  }
  function failedStopLaunch() {
    service.stopAirplayDiscovery(null, true)
    until(function () {
      return !service.airplayBusy && service.airplayScanState === "error"
    }, Quickshell.env("FOAMY_MODE") === "missing" ? failedHelpLaunch : done, "failed stop launch settles")
  }
  // The firewall help and Copy also run under `timeout`. Without it on PATH
  // ("missing") neither can start and there is no exit: both must still end,
  // as failures.
  function failedHelpLaunch() {
    service.openFirewallHelp()
    until(function () {
      return !service.firewallHelpBusy && service.firewallHelpState === "error"
    }, function () {
      service.copyText("text")
      until(function () {
        return service.copyFailed && service.copiedText === ""
      }, function () {
        service.closeFirewallHelp()
        done()
      }, "a copy that cannot start settles as failed")
    }, "a firewall help that cannot start settles as an error")
  }
  function retryScan() {
    if (service.sinkAvailabilityLoaded || service.sourceAvailability.speaker !== undefined) {
      console.log("FOAMY FAIL an oversized availability reply published a partial snapshot")
      Qt.quit()
      return
    }
    service.startAirplayScan()
    until(function () {
      return !service.airplayBusy && service.airplayDiscoveryActive && service.airplayScanState === "error"
    }, closePopup, "a failed scan reports the running module")
  }
  function closePopup() {
    member.demanding = false
    until(function () {
      return !service.wanted && !service.airplayBusy && service.airplayScanState === "error" && service.airplayDiscoveryActive
    }, retryStop, "closing retries cleanup and a nonzero stop keeps ownership")
  }
  function retryStop() {
    service.stopAirplayDiscovery(null, true)
    until(function () {
      return !service.airplayDiscoveryActive && !service.airplayBusy && service.airplayScanState === "idle"
    }, done, "the next stop succeeds")
  }
}
