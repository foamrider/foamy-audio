import QtQuick
import "../kit"
import ".." as Audio

// Mock states for the foamy-kit preview harness (no PipeWire, no processes).
// The harness sets bar/anchorItem, then cycles previewState and captures `popup`.
Item {
  id: preview
  required property QtObject bar
  required property Item anchorItem
  property var previewStates: ["default", "meter-unavailable", "wireless", "empty", "settings", "settings-help", "settings-help-earlier", "settings-help-empty", "settings-help-error", "cursor-volume"]
  property string previewState: "default"
  readonly property var popup: previewPopup

  function node(id, name, label, volume, muted) {
    return {
      id: id,
      name: name,
      label: label,
      audio: {
        volume: volume,
        muted: !!muted
      }
    }
  }
  readonly property var sinks: [node(1, "alsa_output.speakers", "Speakers", 0.46), node(2, "bluez_output.headphones", "WH-1000XM5", 0.6), node(3, "alsa_output.hdmi", "LG UltraFine", 0.8)]
  readonly property var sources: [node(4, "alsa_input.mic", "Laptop microphone", 0.7), node(5, "alsa_input.usb", "Yeti Nano", 0.5)]
  readonly property var streams: [node(6, "spotify", "Spotify", 0.9), node(7, "firefox", "Firefox", 1.0, true)]
  readonly property var speakers: [node(8, "raop_sink.living", "Living room", 0.35), node(9, "raop_sink.kitchen", "Kitchen", 0.5)]
  readonly property var allNodes: sinks.concat(sources, streams, speakers)
  function rows(list) {
    return list.map(function (n) {
      return {
        id: n.id,
        name: n.name
      }
    })
  }

  QtObject {
    id: mock
    readonly property string state: preview.previewState
    readonly property bool empty: state === "empty"
    readonly property bool wireless: state === "wireless"
    property bool opened: true
    readonly property bool editingSettings: state.indexOf("settings") === 0
    readonly property real volumeStep: 0.05
    readonly property var displayAudioSinks: empty ? [] : preview.rows(preview.sinks)
    readonly property var displayAudioSources: empty ? [] : preview.rows(preview.sources)
    readonly property var displayAudioStreams: empty ? [] : preview.rows(preview.streams)
    readonly property var displayWirelessAudioSinks: wireless ? preview.rows(preview.speakers) : []
    readonly property string outputLabel: empty ? "" : wireless ? "Living room" : "Speakers"
    readonly property bool hasOutput: !empty
    readonly property bool hasInput: !empty
    readonly property real outputVolume: wireless ? 0.35 : 0.46
    readonly property bool outputMuted: false
    readonly property bool inputMuted: false
    readonly property bool anyAudible: !empty
    readonly property bool airplayActive: wireless
    readonly property string airplayScanState: empty ? "error" : wireless ? "results" : "scanning"
    readonly property string airplayError: empty ? "AirPlay support is not installed (pipewire-zeroconf)" : ""
    readonly property bool airplayScanning: airplayScanState === "scanning"
    readonly property bool airplayStopping: false
    readonly property bool airplaySelecting: false
    readonly property real inputPeak: 0.55
    readonly property bool inputMeterAvailable: state !== "meter-unavailable"
    readonly property bool showPercentage: true
    readonly property bool saving: false
    readonly property string settingsError: ""
    readonly property bool settingsRetryable: false
    // Settings → Troubleshooting, opened by openHelp below: a command for
    // the speakers, the same with recorded rules, no speakers, and a failed
    // lookup.
    readonly property bool helpEmpty: state === "settings-help-empty"
    readonly property bool helpEarlier: state === "settings-help-earlier"
    readonly property bool helpError: state === "settings-help-error"
    readonly property string firewallHelpState: helpError ? "error" : helpEmpty ? "nopeers" : "ok"
    // With a recorded rule for the same network the command has its comment.
    readonly property string helpCommand: "sudo ufw allow in on wlan0 proto udp from 192.168.1.0/24 to any port 6001:6002 comment 'Foamy Audio AirPlay" + (helpEarlier ? " uid 1000" : "") + "'"
    readonly property var firewallHelpCommands: helpEmpty || helpError ? [] : [helpCommand]
    readonly property string firewallRecordState: helpEarlier ? "rules" : "none"
    readonly property var firewallRecordCommands: helpEarlier ? ["sudo ufw delete allow in on wlan0 proto udp from 192.168.1.0/24 to any port 6001:6002 comment 'Foamy Audio AirPlay uid 1000'", "sudo ufw delete allow in on enp0s13f0u1u4u3 proto udp from 2001:db8:85a3:8d3:1319:8a2e::/96 to any port 6001:6002 comment 'Foamy Audio AirPlay'"] : []
    readonly property string firewallRecordPath: ""
    readonly property string firewallRecordRecoveryPath: ""
    readonly property bool firewallHelpBusy: false
    readonly property bool firewallForgetting: false
    readonly property bool firewallForgetFailed: false
    readonly property string copiedText: helpEarlier ? helpCommand : ""
    readonly property bool copyFailed: false
    function nodeFor(row) {
      for (var i = 0; row && i < preview.allNodes.length; i++)
        if (preview.allNodes[i].id === row.id)
          return preview.allNodes[i]
      return null
    }
    function rowLabel(kind, n) {
      return n ? n.label : ""
    }
    function rowIcon(kind, n) {
      return kind === "source" ? "mic" : kind === "stream" ? (n && n.audio.muted ? "volume-x" : "app-window") : kind === "wireless" ? "airplay" : n && n.id === 2 ? "headphones" : "speaker"
    }
    function streamIconSource(n) {
      return ""
    }
    function isSelected(kind, n) {
      if (!n)
        return false
      return kind === "sink" ? n.id === 1 && !wireless : kind === "source" ? n.id === 4 : kind === "wireless" ? n.id === 8 : false
    }
    function volumeTarget(kind, n) {
      return n
    }
    function nodeHasVolume(n) {
      return !!(n && n.audio)
    }
    function nodeVolume(n) {
      return n && n.audio ? n.audio.volume : 0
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

  // The cursor-volume shot puts the panel cursor on the header slider; the
  // settings-help shots open the troubleshooting entry.
  onPreviewStateChanged: if (previewState === "cursor-volume")
    placeCursor.start()
  else if (previewState.indexOf("settings-help") === 0)
    openHelp.start()
  function named(item, name) {
    if (!item || item.objectName === name)
      return item
    for (let i = 0; i < item.children.length; i++) {
      const hit = named(item.children[i], name)
      if (hit)
        return hit
    }
    return null
  }
  Timer {
    id: openHelp
    interval: 300
    onTriggered: {
      var help = preview.named(preview.popup.bodyItem, "audioFirewallHelp")
      if (!help)
        return
      help.expanded = true
      // Show a focus ring: the row's, the first Copy button's, or Retry's.
      var button = preview.named(help, preview.previewState === "settings-help-error" ? "audioFirewallRetry" : "audioFirewallCopy")
      var focused = preview.previewState !== "settings-help-earlier" && preview.previewState !== "settings-help-empty" && button ? button : help.row
      focused.forceActiveFocus()
    }
  }
  Timer {
    id: placeCursor
    interval: 300
    onTriggered: if (preview.popup.bodyItem)
      preview.popup.bodyItem.hover("volume")
  }

  FoamyPopup {
    id: previewPopup
    anchorItem: preview.anchorItem
    bar: preview.bar
    open: true
    body: Component {
      Audio.AudioView {
        audio: mock
      }
    }
  }
}
