import QtQuick
import Quickshell
import "harness"
import "plugin" as Audio
import "plugin/kit"

// The microphones the service offers from its cache follow the source
// availability snapshot. No PipeWire is reachable here, so the live list is
// empty and the service falls back to the list it cached through PipeWire
// churn; the scene fills that cache with a headset and a USB microphone.
// tests/runtime.py's fake `omarchy-audio-sink-availability sources` answers
// by its run: 1 the headset unplugged, 2 an empty listing, 3 unplugged again,
// 4 plugged in. Each run is started by raising demand again, as reopening
// the popup does.
ShellRoot {
  id: shell

  readonly property var service: Audio.AudioService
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

  function names() {
    var list = []
    for (var i = 0; i < service.audioSources.length; i++)
      list.push(service.audioSources[i].name)
    return list.join(",")
  }
  function check(ok, label) {
    checks++
    if (!ok) {
      failures++
      console.log("FOAMY FAIL source availability " + label + ": offered " + names())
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
    if (service.source || service.rawAudioSources.length !== 0) {
      check(false, "precondition: a live source list (PipeWire reachable?)")
      done()
      return
    }
    service.cachedAudioSources = [headset, usb]
    check(names() === "alsa_input.headset,alsa_input.usb", "before any snapshot both are offered")
    refresh(headsetIs(false), "unplugged", unplugged)
  }
  function unplugged() {
    check(names() === "alsa_input.usb", "an unplugged headset is not offered from the cache")
    refresh(function () {
      return Object.keys(service.sourceAvailability).length === 0
    }, "empty listing", emptied)
  }
  function emptied() {
    check(names() === "alsa_input.headset,alsa_input.usb", "an empty snapshot hides nothing")
    refresh(headsetIs(false), "unplugged again", unpluggedAgain)
  }
  function unpluggedAgain() {
    check(names() === "alsa_input.usb", "unplugged again: hidden again")
    refresh(headsetIs(true), "plugged in", pluggedIn)
  }
  function pluggedIn() {
    check(names() === "alsa_input.headset,alsa_input.usb", "plugged in again: offered again")
    member.demanding = false
    done()
  }
}
