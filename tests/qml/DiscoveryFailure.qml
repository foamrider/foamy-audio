import QtQuick
import Quickshell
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
  Component.onCompleted: {
    // Force singleton creation before joining demand.
    service.resolveVolumeSink()
    member.demanding = true
    until(function () {
      return !service.airplayBusy && service.airplayScanState === "error" && !service.airplayDiscoveryActive
    }, commandFailure ? failedStopLaunch : retryScan, "failed start settles without accepting a success payload")
  }
  function failedStopLaunch() {
    service.stopAirplayDiscovery(null, true)
    until(function () {
      return !service.airplayBusy && service.airplayScanState === "error"
    }, done, "failed stop launch settles")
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
