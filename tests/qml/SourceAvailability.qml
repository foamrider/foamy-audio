import QtQuick
import Quickshell
import "harness"
import "plugin" as Audio
import "plugin/kit"

// Run the same port transitions against the private PipeWire nodes and the
// cache used during graph churn. The private server sets USB as the default.
ShellRoot {
  id: shell

  readonly property var service: Audio.AudioService
  readonly property bool live: Quickshell.env("FOAMY_SOURCE_MODE") === "live"
  property int checks: 0
  property int failures: 0

  FoamyMember {
    id: member
    scope: "audio"
  }
  FoamyWait {
    id: wait
  }
  QtObject {
    id: headset
    property string name: "alsa_input.headset"
  }
  QtObject {
    id: usb
    property string name: "alsa_input.usb"
  }

  function names(nodes) {
    var list = []
    for (var i = 0; i < nodes.length; i++)
      list.push(nodes[i].name)
    // PipeWire can announce the two live nodes in either order.
    if (live)
      list.sort()
    return list.join(",")
  }
  function offered() {
    return names(live ? service.rawAudioSources : service.audioSources)
  }
  function check(ok, label) {
    checks++
    if (!ok) {
      failures++
      console.log("FOAMY FAIL source availability " + label + ": offered " + offered())
    }
  }
  function done() {
    console.log("FOAMY RESULT " + checks + " checks, " + failures + " failures")
    console.log("FOAMY DONE")
    Qt.quit()
  }
  // Each step drops demand, raises it again (the refresh timer starts with a
  // run) and waits for the snapshot the step names.
  function refresh(test, label, next) {
    member.demanding = false
    wait.after(0, function () {
      member.demanding = true
      wait.waitFor(test, 8000, function (ok) {
        check(ok, label + " (snapshot)")
        if (ok)
          next()
        else
          done()
      }, label)
    })
  }
  function headsetIs(value) {
    return function () {
      return service.sourceAvailability["alsa_input.headset"] === value
    }
  }

  Component.onCompleted: {
    if (live) {
      wait.waitFor(function () {
        return service.source && service.source.name === usb.name && names(service.candidateSources) === "alsa_input.headset,alsa_input.usb"
      }, 8000, function (ok) {
        check(ok, "private PipeWire exposes both microphones and USB is the default")
        if (ok)
          begin()
        else
          done()
      }, "private microphones")
    } else {
      if (service.source || service.rawAudioSources.length !== 0) {
        check(false, "cache fixture needs an empty PipeWire graph")
        done()
        return
      }
      service.cachedAudioSources = [headset, usb]
      begin()
    }
  }
  function begin() {
    check(offered() === "alsa_input.headset,alsa_input.usb", "before any snapshot both are offered")
    refresh(headsetIs(false), "unplugged", unplugged)
  }
  function unplugged() {
    check(offered() === "alsa_input.usb", "an unplugged headset is hidden")
    refresh(function () {
      return Object.keys(service.sourceAvailability).length === 0
    }, "empty listing", emptied)
  }
  function emptied() {
    check(offered() === "alsa_input.headset,alsa_input.usb", "an empty snapshot hides nothing")
    refresh(function () {
      return service.sourceAvailability[headset.name] === false && service.sourceAvailability[usb.name] === false
    }, "both unplugged", unpluggedAgain)
  }
  function unpluggedAgain() {
    check(offered() === (live ? usb.name : ""), "when both ports report unplugged only the current input remains")
    refresh(headsetIs(true), "plugged in", pluggedIn)
  }
  function pluggedIn() {
    check(offered() === "alsa_input.headset,alsa_input.usb", "plugged in again: offered again")
    member.demanding = false
    done()
  }
}
