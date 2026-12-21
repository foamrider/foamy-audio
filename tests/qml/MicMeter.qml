import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Services.Pipewire
import "harness"
import "plugin" as Audio
import "plugin/kit"
import "plugin/kit/FoamyNative.js" as FoamyNative

// MicrophonePeak + AudioView + AudioRow against synthetic PipeWire sources and
// a scripted fake helper: hides both the Input section alert and the selected
// input's level bar whenever monitoring is unavailable, and shows the bar only
// while monitoring is active.
ShellRoot {
  id: shell
  property int checks: 0
  property int failures: 0
  property var currentNode: null
  property bool untyped: false
  property string gates: ""

  function check(ok, label) {
    checks++
    if (!ok) {
      failures++
      console.log("FOAMY FAIL mic-meter " + label)
    }
  }
  function findWith(item, test) {
    if (!item)
      return null
    if (test(item))
      return item
    var kids = item.children || []
    for (var i = 0; i < kids.length; i++) {
      var hit = findWith(kids[i], test)
      if (hit)
        return hit
    }
    return null
  }
  function nodeNamed(name) {
    var list = Pipewire.nodes ? Pipewire.nodes.values : []
    for (var i = 0; i < list.length; i++)
      if (list[i] && list[i].name === name)
        return list[i]
    return null
  }
  function sourceNodes() {
    var wanted = ["alsa_input.stereo", "bluez_input.no_map", "bluez_input.stall", "alsa_input.mono", "alsa_input.nocpu"]
    var list = []
    for (var i = 0; i < wanted.length; i++) {
      var n = nodeNamed(wanted[i])
      if (n)
        list.push(n)
    }
    return list
  }
  function release(gate, then) {
    releaseFile.writing = true
    releaseFile.saveFailed = false
    gates += gate + "\n"
    releaseFile.setText(gates)
    wait.waitFor(function () {
      return !releaseFile.writing
    }, 5000, function (ok) {
      check(ok && !releaseFile.saveFailed, "wrote gate " + gate)
      if (ok && !releaseFile.saveFailed && then)
        then()
      else if (!ok || releaseFile.saveFailed)
        finish()
    }, "write gate " + gate)
  }

  FileView {
    id: releaseFile
    path: Quickshell.env("FOAMY_OUT") + "/release"
    property bool writing: false
    property bool saveFailed: false
    onSaved: writing = false
    onSaveFailed: {
      saveFailed = true
      writing = false
    }
  }
  FileView {
    id: stallStarted
    path: Quickshell.env("FOAMY_OUT") + "/stall-started"
    watchChanges: true
    onFileChanged: reload()
  }

  PwObjectTracker {
    objects: Pipewire.nodes ? Pipewire.nodes.values : []
  }

  Audio.MicrophonePeak {
    id: meter
    source: shell.untyped ? null : shell.currentNode
    enabled: !!shell.currentNode
  }

  FloatingWindow {
    implicitWidth: 1920
    implicitHeight: 1080
    color: "black"
    ScreenSim {
      id: sim
    }
    Audio.Panel {
      id: realPanel
      x: 1100
      y: 4
      bar: mockBar
      moduleName: "foamy.audio"
      settings: ({
          id: "foamy.audio",
          showPercentage: true
        })
    }
    Item {
      id: anchor
      x: 1200
      y: 4
      width: 40
      height: 30
    }
    FoamyPopup {
      id: popup
      anchorItem: anchor
      bar: mockBar
      open: true
      body: Component {
        Audio.AudioView {
          audio: mock
        }
      }
    }
  }

  MockBar {
    id: mockBar
    moduleName: "foamy.audio"
  }
  FoamyWait {
    id: wait
  }

  QtObject {
    id: mock
    property bool opened: true
    readonly property bool editingSettings: false
    readonly property real volumeStep: 0.05
    readonly property var displayAudioSinks: []
    property var displayAudioSources: []
    readonly property var displayAudioStreams: []
    readonly property var displayWirelessAudioSinks: []
    readonly property string outputLabel: ""
    readonly property bool hasOutput: false
    readonly property bool hasInput: !!shell.currentNode
    readonly property real outputVolume: 0
    readonly property bool outputMuted: false
    readonly property bool inputMuted: false
    readonly property bool anyAudible: hasInput
    readonly property bool airplayActive: false
    readonly property string airplayScanState: "idle"
    readonly property string airplayError: ""
    readonly property bool airplayScanning: false
    readonly property bool airplayStopping: false
    readonly property bool airplaySelecting: false
    readonly property real inputPeak: meter.peak
    readonly property bool inputMeterAvailable: meter.available
    // Kept on the mock so restoring AudioView's old errorText binding fails checkNoInputAlert.
    readonly property string inputMeterError: meter.error
    readonly property bool showPercentage: true
    readonly property bool saving: false
    readonly property string settingsError: ""
    readonly property bool settingsRetryable: false
    readonly property string firewallHelpState: ""
    readonly property var firewallHelpCommands: []
    readonly property string firewallRecordState: "none"
    readonly property var firewallRecordCommands: []
    readonly property string firewallRecordPath: ""
    readonly property string firewallRecordRecoveryPath: ""
    readonly property bool firewallHelpBusy: false
    readonly property bool firewallForgetting: false
    readonly property bool firewallForgetFailed: false
    readonly property string copiedText: ""
    readonly property bool copyFailed: false
    function nodeFor(row) {
      return row ? shell.nodeNamed(row.name) : null
    }
    function rowLabel(kind, n) {
      return n ? String(n.name) : ""
    }
    function rowIcon(kind, n) {
      return "mic"
    }
    function streamIconSource(n) {
      return ""
    }
    function isSelected(kind, n) {
      return kind === "source" && !!n && !!shell.currentNode && n.id === shell.currentNode.id
    }
    function volumeTarget(kind, n) {
      return n
    }
    function nodeHasVolume(n) {
      return !!(n && n.audio)
    }
    function nodeVolume(n) {
      return n && n.audio ? n.audio.volume : 1
    }
    function nodeMuted(n) {
      return !!(n && n.audio && n.audio.muted)
    }
    function setNodeVolume(n, v, m) {
    }
    function toggleNodeMute(n) {
    }
    function activate(kind, n) {
    }
    function setOutputVolume(v) {
    }
    function toggleOutputMute() {
    }
    function toggleInputMute() {
    }
    function toggleAllMuted() {
    }
    function openSettings() {
    }
    function closeSettings() {
    }
    function close() {
    }
    function switchPanel(d) {
    }
    function save(k, v) {
    }
    function retrySave() {
    }
    function openFirewallHelp() {
    }
    function closeFirewallHelp() {
    }
    function retryFirewallHelp() {
    }
    function forgetFirewallRules() {
    }
    function copyText(text) {
    }
  }

  readonly property var view: popup.bodyItem

  function inputSection() {
    return findWith(view, function (item) {
      return item.name === "input" && item.errorText !== undefined
    })
  }
  function inputAlert() {
    var sec = inputSection()
    return findWith(sec, function (item) {
      return item.Accessible && item.Accessible.role === Accessible.AlertMessage
    })
  }
  function rowFor(name) {
    return findWith(inputSection(), function (item) {
      return item.label === name && item.showLevelMeter !== undefined
    })
  }
  function meterBarFor(row) {
    return findWith(row, function (item) {
      return item.Accessible && item.Accessible.role === Accessible.Indicator && item.Accessible.description === "Microphone level"
    })
  }
  function checkBar(name, shown, context) {
    var row = rowFor(name)
    var bar = meterBarFor(row)
    check(row !== null && bar !== null, context + ": row and meter bar exist for " + name)
    if (!row || !bar)
      return
    check(row.levelVisible === shown, context + ": levelVisible=" + row.levelVisible + ", expected " + shown)
    check(bar.opacity === (shown ? 1 : 0), context + ": bar opacity=" + bar.opacity + ", expected " + (shown ? 1 : 0))
    check(bar.Accessible.ignored === !shown, context + ": bar Accessible.ignored=" + bar.Accessible.ignored + ", expected " + !shown)
    // The reserved slot keeps percentages aligned even when the bar is hidden.
    check(bar.visible === true && bar.width > 0, context + ": reserved meter slot stays in layout")
  }
  function checkNoInputAlert(context) {
    var sec = inputSection()
    var alert = inputAlert()
    check(sec !== null && alert !== null, context + ": input section and alert item exist")
    if (!sec || !alert)
      return
    check(sec.errorText === "" && !alert.visible, context + ": no visible input error (errorText=" + JSON.stringify(sec.errorText) + ", visible=" + alert.visible + ")")
  }

  Component.onCompleted: wait.waitFor(function () {
    var list = shell.sourceNodes()
    if (list.length !== 5 || !shell.view)
      return false
    for (var i = 0; i < list.length; i++) {
      if (!list[i].ready || !list[i].audio)
        return false
      if (list[i].name !== "bluez_input.no_map" && (!list[i].audio.channels || list[i].audio.channels.length === 0))
        return false
    }
    return true
  }, 10000, function (ok) {
    check(ok, "private PipeWire exposed all 5 ready audio sources")
    if (!ok)
      return finish()
    mock.displayAudioSources = shell.sourceNodes().map(function (n) {
      return {
        id: n.id,
        name: n.name
      }
    })
    shell.currentNode = shell.nodeNamed("alsa_input.stereo")
    wait.waitFor(function () {
      return shell.rowFor("alsa_input.stereo") !== null && shell.rowFor("bluez_input.no_map") !== null
    }, 5000, function (ready) {
      check(ready, "input rows rendered")
      if (ready)
        stepStereo()
      else
        finish()
    }, "input rows rendered")
  }, "private PipeWire sources ready")

  function stepStereo() {
    check(meter.available === true && meter.error === "", "stereo source: meter available without error")
    checkNoInputAlert("stereo source")
    checkBar("alsa_input.stereo", true, "stereo selected")
    checkBar("bluez_input.no_map", false, "stereo unselected sibling")
    stepNoChannels()
  }

  function stepNoChannels() {
    shell.currentNode = shell.nodeNamed("bluez_input.no_map")
    check(meter.available === false && meter.error === "", "source without channels: meter unavailable")
    checkNoInputAlert("source without channels")
    checkBar("bluez_input.no_map", false, "source without channels hides bar")
    stepStallAndFail()
  }

  function stepStallAndFail() {
    shell.currentNode = shell.nodeNamed("bluez_input.stall")
    wait.waitFor(function () {
      stallStarted.reload()
      return stallStarted.text().trim() === "started"
    }, 5000, function (ok) {
      check(ok, "stalling helper started")
      if (!ok)
        return finish()
      // While the helper has not produced a sample, the bar stays hidden.
      check(meter.available === false && meter.error === "", "stalling helper before timeout: unavailable without error yet")
      checkNoInputAlert("stalling helper running")
      checkBar("bluez_input.stall", false, "stalling helper hides bar while waiting")
      release("fail-stall", function () {
        wait.waitFor(function () {
          return meter.error === "Microphone level unavailable"
        }, 5000, function (failed) {
          check(failed, "stalling helper exited with failure")
          check(meter.available === false, "failed helper: meter unavailable")
          checkNoInputAlert("failed helper")
          checkBar("bluez_input.stall", false, "failed helper keeps bar hidden")
          stepMonoWorkingThenDrop()
        }, "stalling helper failed")
      })
    }, "stalling helper started")
  }

  function stepMonoWorkingThenDrop() {
    shell.currentNode = shell.nodeNamed("alsa_input.mono")
    wait.waitFor(function () {
      return meter.available === true && meter.peak > 0.4
    }, 5000, function (ok) {
      check(ok, "working mono helper became available with peak=" + meter.peak)
      check(meter.error === "", "working mono helper: no error")
      checkNoInputAlert("working mono helper")
      checkBar("alsa_input.mono", true, "working mono helper shows bar")
      release("drop-mono", function () {
        wait.waitFor(function () {
          return meter.error === "Microphone level unavailable"
        }, 5000, function (dropped) {
          check(dropped, "mono helper exited mid-session")
          check(meter.available === false && meter.peak === 0, "dropped mono helper: meter unavailable and peak reset")
          checkNoInputAlert("dropped mono helper")
          checkBar("alsa_input.mono", false, "dropped mono helper hides bar again")
          stepUntyped()
        }, "mono helper dropped")
      })
    }, "working mono helper emits level")
  }

  function stepUntyped() {
    shell.currentNode = shell.nodeNamed("alsa_input.stereo")
    check(meter.available === true, "switching back to stereo restores availability")
    checkBar("alsa_input.stereo", true, "stereo restored before untyped check")
    shell.untyped = true
    check(meter.available === false && meter.error === "", "untyped source: unavailable without error")
    checkNoInputAlert("untyped source")
    checkBar("alsa_input.stereo", false, "untyped source hides bar")
    shell.untyped = false
    stepNoCpuHelper()
  }

  function stepNoCpuHelper() {
    shell.currentNode = shell.nodeNamed("alsa_input.nocpu")
    wait.waitFor(function () {
      return meter.helperUnavailable === true
    }, 5000, function (ok) {
      check(ok, "exit 127 marks helperUnavailable")
      check(meter.available === false, "unsupported CPU: meter unavailable")
      check(meter.error === FoamyNative.UNAVAILABLE_TEXT, "unsupported CPU: error retained for diagnostics (" + meter.error + ")")
      checkNoInputAlert("unsupported CPU")
      checkBar("alsa_input.nocpu", false, "unsupported CPU hides bar")
      stepRealPanel()
    }, "unsupported CPU exit 127")
  }

  // Exercise the real Panel -> AudioView -> AudioRow inputMeterAvailable wiring
  // against the private PipeWire daemon's default stereo microphone.
  function stepRealPanel() {
    check(realPanel.inputMeterAvailable === false, "real Panel closed: inputMeterAvailable is false")
    realPanel.open()
    wait.waitFor(function () {
      var panelView = realPanel.popup.bodyItem
      var sec = findWith(panelView, function (item) {
        return item.name === "input" && item.errorText !== undefined
      })
      var row = findWith(sec, function (item) {
        return item.selected === true && item.showLevelMeter !== undefined
      })
      return realPanel.inputMeterAvailable === true && row !== null && row.levelVisible === true
    }, 5000, function (ok) {
      check(ok, "real Panel open with stereo default source: inputMeterAvailable and level bar visible")
      var panelView = realPanel.popup.bodyItem
      var sec = findWith(panelView, function (item) {
        return item.name === "input" && item.errorText !== undefined
      })
      var row = findWith(sec, function (item) {
        return item.selected === true && item.showLevelMeter !== undefined
      })
      var bar = meterBarFor(row)
      check(bar !== null && bar.opacity === 1 && bar.Accessible.ignored === false, "real Panel selected input bar painted and accessible")
      realPanel.close()
      check(realPanel.inputMeterAvailable === false, "real Panel closed again: inputMeterAvailable resets to false")
      finish()
    }, "real Panel inputMeterAvailable wiring")
  }

  function finish() {
    console.log("FOAMY RESULT mic-meter " + checks + " checks, " + failures + " failures")
    console.log("FOAMY DONE")
    Qt.quit()
  }
}
