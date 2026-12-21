pragma Singleton
pragma ComponentBehavior: Bound
import QtQuick
import Quickshell
import Quickshell.Bluetooth
import Quickshell.Io
import Quickshell.Services.Mpris
import Quickshell.Services.Pipewire
import qs.Commons
import "kit"
import "Model.js" as Model
import "kit/FoamyNative.js" as FoamyNative

// Audio state shared by every Foamy Audio bar instance (4.5 draws one bar per
// monitor): the PipeWire device model, the volume sink behind any DSP sink,
// platform node hiding and untyped inputs, the AirPlay discovery session and
// the firewall help of Settings. Panels join FoamyMember scope "audio"; an open
// popup raises demand, which starts AirPlay discovery and the availability
// refresh.
Singleton {
  id: root

  readonly property bool demanded: FoamyShared.demandCount("audio") > 0
  readonly property int members: FoamyShared.memberCount("audio")
  // Demand held through a short release delay, so moving the popup between
  // monitors or panels does not stop and restart discovery.
  property bool wanted: false

  // The host's Commons singletons.
  readonly property var platform: AudioNodes   // platformHides(), isShellLevelMeter()
  readonly property var untyped: UntypedInput  // wpctl volume/mute for a virtual default input

  // AirPlay runs the native helper, bin/<arch>/foamy-audio-helper airplay ….
  readonly property string pluginDir: FoamyNative.localPath(Qt.resolvedUrl("."))
  // No helper for this CPU (exit 126/127): AirPlay shows why and is not retried.
  property bool airplayHelperUnavailable: false

  function airplayCommand(args) {
    return FoamyNative.command(pluginDir, "foamy-audio-helper", ["airplay"].concat(args))
  }

  function airplayExited(code) {
    if (!FoamyNative.unavailable(code))
      return
    airplayHelperUnavailable = true
    airplaySession = "idle"
    airplayScanRequested = false
    airplayScanTimeout.stop()
    airplayError = FoamyNative.UNAVAILABLE_TEXT
    airplayScanState = "error"
  }

  property var sink: Pipewire.defaultAudioSink
  readonly property var readySink: sink && sink.ready === true && sink.name ? sink : null
  readonly property var source: Pipewire.defaultAudioSource
  readonly property var nodes: Pipewire.nodes ? Pipewire.nodes.values : []
  readonly property var bluetoothDevices: Bluetooth.devices ? Bluetooth.devices.values : []
  readonly property var mprisPlayers: Mpris.players ? Mpris.players.values : []

  readonly property var nodeNames: {
    var names = []
    for (var i = 0; i < nodes.length; i++)
      if (nodes[i] && nodes[i].name)
        names.push(String(nodes[i].name))
    return names
  }

  // Nodes of a platform's audio processing (4.5 /usr/share/omarchy-platform/audio.json)
  // are neither devices nor apps. Most machines have none.
  function platformHides(node) {
    return !!node && platform.platformHides(node.name, nodeNames)
  }

  function isShellLevelMeter(node) {
    var name = node ? node.name : ""
    return platform.isShellLevelMeter(name)
  }

  readonly property var candidateSinks: {
    var list = []
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i]
      if (n && n.isSink && !n.isStream && !platformHides(n))
        list.push(n)
    }
    return list
  }

  readonly property var candidateSources: {
    var list = []
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i]
      if (!n || n.isSink || n.isStream)
        continue
      if (!Model.isAudioSource(n) && !Model.isUntypedSource(n, sourceAvailability))
        continue
      if (isShellLevelMeter(n) || platformHides(n))
        continue
      list.push(n)
    }
    return list
  }

  readonly property var candidateStreams: {
    var list = []
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i]
      if (!n || !n.isStream || !Model.isPlaybackStream(n))
        continue
      // Tuning and AirPlay group outputs route audio internally; they are not apps.
      var name = String(n.name || "")
      if (name.indexOf("omarchy_speaker_tuning") === 0 || name.indexOf("output.foamy_airplay_group_") === 0 || platformHides(n))
        continue
      list.push(n)
    }
    return list
  }

  property var sinkAvailability: ({})
  property bool sinkAvailabilityLoaded: false
  property var sourceAvailability: ({})

  function sinkAvailable(node) {
    if (!node || !node.name || !sinkAvailabilityLoaded)
      return true
    return sinkAvailability[String(node.name)] !== false
  }

  property var cachedAudioSinks: []
  property var cachedAudioSources: []

  readonly property var rawAudioSinks: {
    var list = []
    for (var i = 0; i < candidateSinks.length; i++) {
      var candidate = candidateSinks[i]
      if (sinkAvailable(candidate) && !Model.isAirplaySink(candidate))
        list.push(candidate)
    }
    if (sink && !Model.isAirplaySink(sink) && list.indexOf(sink) < 0)
      list.unshift(sink)
    return list
  }

  readonly property var rawWirelessAudioSinks: {
    var list = []
    for (var i = 0; i < candidateSinks.length; i++) {
      var candidate = candidateSinks[i]
      if (sinkAvailable(candidate) && Model.isAirplaySink(candidate))
        list.push(candidate)
    }
    if (sink && Model.isAirplaySink(sink) && list.indexOf(sink) < 0)
      list.unshift(sink)
    return list
  }

  readonly property var rawAudioSources: Model.availableDevices(candidateSources, sourceAvailability, source)

  readonly property var audioSinks: rawAudioSinks.length > 0 ? rawAudioSinks : cachedAudioSinks
  // The cache bridges PipeWire churn; a device the newest snapshot reports
  // unplugged is not offered from it.
  readonly property var audioSources: rawAudioSources.length > 0 ? rawAudioSources : Model.availableDevices(cachedAudioSources, sourceAvailability, null)
  readonly property var audioStreams: {
    var list = []
    for (var i = 0; i < candidateStreams.length; i++)
      if (candidateStreams[i].audio)
        list.push(candidateStreams[i])
    return list
  }

  onRawAudioSinksChanged: if (rawAudioSinks.length > 0)
    cachedAudioSinks = rawAudioSinks
  onRawAudioSourcesChanged: if (rawAudioSources.length > 0)
    cachedAudioSources = rawAudioSources

  // Bind what the bar needs (the output, the default input) always; the
  // rest only while a popup shows it.
  PwObjectTracker {
    objects: root.candidateSinks
  }
  PwObjectTracker {
    objects: root.demanded ? root.candidateSources : (root.source ? [root.source] : [])
  }
  PwObjectTracker {
    objects: root.demanded ? root.audioStreams : []
  }

  // ---- Volume sink -------------------------------------------------------
  // A DSP sink (a speaker tuning, EasyEffects) can be the default output
  // without being where loudness lives. omarchy-audio-output-sink resolves the
  // default through it to the physical sink, the same definition the volume
  // keys use. Event-driven like the 4.5 first-party panel: the default
  // changing, nodes or links changing (500 ms debounce) and EasyEffects'
  // configured output changing; never polled.
  property string volumeSinkName: ""
  property bool volumeSinkStale: false
  // Bumped by every resolve, so an older script answer cannot overwrite a
  // newer one (the hardware fast path's included).
  property int volumeSinkGeneration: 0
  property int volumeSinkRequest: -1

  readonly property var volumeSink: {
    if (volumeSinkName === "" || !sink)
      return sink
    if (volumeSinkName === String(sink.name))
      return sink
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i]
      if (n && n.isSink && !n.isStream && String(n.name) === volumeSinkName && n.audio)
        return n
    }
    return sink
  }

  function resolveVolumeSink() {
    volumeSinkGeneration++
    // A hardware output is its own volume sink; only a DSP sink needs the script.
    if (sink && String(sink.name).indexOf("alsa_output.") === 0) {
      volumeSinkName = String(sink.name)
      return
    }
    if (volumeSinkProc.running) {
      volumeSinkStale = true
      return
    }
    volumeSinkRequest = volumeSinkGeneration
    volumeSinkProc.running = true
  }

  onSinkChanged: {
    resolveVolumeSink()
    if (!sink && airplayOperation === "stop")
      airplayOperation = "stopWithOutputChange"
    if (!sink)
      stopUnwantedDiscovery(null)
  }
  // PipeWire publishes a default object before its name and RAOP properties.
  // Route once the current binding has both its name and ready properties.
  onReadySinkChanged: {
    // A recheck may finish after the new default has already bound.
    if (airplayOperation === "observe" && airplaySession === "active")
      airplayOperation = "observeWithOutputChange"
    else if (airplayOperation === "follow")
      airplayOperation = "followWithOutputChange"
    else if (airplayOperation === "stop")
      airplayOperation = "stopWithOutputChange"
    // A failed speaker selection must leave a concurrent local switch for cleanup.
    if (airplaySelectProc.running && airplaySession === "active" && readySink && !Model.isAirplaySink(readySink))
      airplayMovePending = true
    routeReadySink()
  }
  function routeReadySink() {
    if (!readySink || !airplayDiscoveryActive || airplayBusy)
      return
    if (airplaySession === "leftover") {
      // The output is known now: the session is an ordinary one.
      airplaySession = "active"
      stopUnwantedDiscovery(readySink)
      return
    }
    if (Model.isAirplaySink(readySink))
      return
    airplayMovePending = true
    if (wanted) {
      // Observing another client's switch must never set the default.
      airplayError = ""
      beginAirplayOperation("follow", ["select", "--follow-default"])
    } else
      stopAirplayDiscovery()
  }
  onNodesChanged: volumeSinkResolveTimer.restart()

  Connections {
    target: Pipewire.linkGroups
    ignoreUnknownSignals: true
    function onValuesChanged() {
      volumeSinkResolveTimer.restart()
    }
  }

  FileView {
    // An idle EasyEffects resolves through its configured output, which
    // changes without touching the PipeWire graph.
    path: (Quickshell.env("XDG_CONFIG_HOME") || (Quickshell.env("HOME") + "/.config")) + "/easyeffects/db/easyeffectsrc"
    watchChanges: true
    printErrors: false
    onFileChanged: volumeSinkResolveTimer.restart()
  }

  Timer {
    id: volumeSinkResolveTimer
    interval: 500
    onTriggered: root.resolveVolumeSink()
  }

  // The pactl calls behind these scripts get a deadline: a wedged
  // pipewire-pulse must not hold the process (and every later run) forever.
  // `timeout` signals its whole process group, so pactl goes too.
  readonly property var pactlDeadline: ["timeout", "--kill-after=1s", "5s"]

  Process {
    id: volumeSinkProc
    command: root.pactlDeadline.concat(["omarchy-audio-output-sink"])
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: if (root.volumeSinkRequest === root.volumeSinkGeneration)
        root.volumeSinkName = String(text).trim()
    }
    // The one end of a run: exited, timed out, or never started (then
    // Quickshell emits no exited(), only running -> false).
    onRunningChanged: {
      if (running || !root.volumeSinkStale)
        return
      root.volumeSinkStale = false
      // Deferred: out of the process's own signal handler.
      Qt.callLater(root.resolveVolumeSink)
    }
  }

  // ---- Levels --------------------------------------------------------------
  // A virtual default input has no PwNode.audio; its volume and mute go
  // through UntypedInput (wpctl), once for the whole shell.
  readonly property bool inputViaWpctl: untyped.active === true
  readonly property real outputVolume: volumeSink && volumeSink.audio ? volumeSink.audio.volume : 0
  readonly property bool outputMuted: volumeSink && volumeSink.audio ? volumeSink.audio.muted : false
  readonly property real inputVolume: inputViaWpctl ? untyped.volume : (source && source.audio ? source.audio.volume : 0)
  readonly property bool inputMuted: inputViaWpctl ? untyped.muted : (source && source.audio ? source.audio.muted : false)
  readonly property bool hasOutput: !!(volumeSink && volumeSink.audio)
  readonly property bool hasInput: !!(source && source.audio) || (inputViaWpctl && untyped.known === true)
  // Only existing channels vote, so a missing microphone cannot block unmuting.
  readonly property bool anyAudible: (hasOutput && !outputMuted) || (hasInput && !inputMuted)
  readonly property bool airplayActive: Model.isAirplaySink(sink)

  function untypedNode(node) {
    return inputViaWpctl && !!node && !!source && node.id === source.id
  }
  function nodeHasVolume(node) {
    return !!(node && node.audio) || (untypedNode(node) && untyped.known === true)
  }
  function nodeVolume(node) {
    return untypedNode(node) ? untyped.volume : node && node.audio ? node.audio.volume : 0
  }
  function nodeMuted(node) {
    return untypedNode(node) ? untyped.muted : node && node.audio ? node.audio.muted : false
  }
  function setNodeVolume(node, value, maximum) {
    var volume = Math.max(0, Math.min(maximum || 1, value))
    if (untypedNode(node))
      untyped.setVolume(volume)
    else if (node && node.audio)
      node.audio.volume = volume
  }
  function toggleNodeMute(node) {
    if (untypedNode(node))
      untyped.setMuted(!untyped.muted)
    else if (node && node.audio)
      node.audio.muted = !node.audio.muted
  }

  function setOutputVolume(value) {
    if (hasOutput)
      setNodeVolume(volumeSink, value, 1)
  }
  function toggleOutputMute() {
    if (hasOutput)
      toggleNodeMute(volumeSink)
  }
  function toggleInputMute() {
    if (hasInput)
      toggleNodeMute(source)
  }
  function toggleAllMuted() {
    var mute = anyAudible
    if (hasOutput && outputMuted !== mute)
      toggleNodeMute(volumeSink)
    if (hasInput && inputMuted !== mute)
      toggleNodeMute(source)
  }

  function setDefaultSink(node) {
    if (!node)
      return
    Pipewire.preferredDefaultAudioSink = node
    if (node.id !== undefined && node.name)
      Quickshell.execDetached(["omarchy-audio-output-set-default", String(node.id), String(node.name)])
  }

  function setDefaultSource(node) {
    if (!node)
      return
    Pipewire.preferredDefaultAudioSource = node
    if (node.id !== undefined && node.name)
      Quickshell.execDetached(Model.inputDefaultCommand(node.id, node.name))
  }

  // ---- Availability (only while a popup is open) -------------------------
  Timer {
    interval: 5000
    running: root.demanded
    repeat: true
    triggeredOnStart: true
    onTriggered: {
      if (!sinkAvailabilityProc.running)
        sinkAvailabilityProc.running = true
      if (!sourceAvailabilityProc.running)
        sourceAvailabilityProc.running = true
    }
  }

  component AvailabilityProcess: Process {
    required property bool sources
    command: root.pactlDeadline.concat(["/usr/bin/bash", "-o", "pipefail", "-c", '"$@" | { /usr/bin/head -c 65536 && { /usr/bin/cmp -s -n 1 - /dev/null || exit 42; }; }', "audio-availability", "omarchy-audio-sink-availability"]).concat(sources ? ["sources"] : [])
    stdout: StdioCollector {
      id: availabilityOutput
      waitForEnd: true
    }
    onExited: function (code) {
      // A valid-looking prefix of an oversized or failed reply is not a snapshot.
      if (code !== 0) {
        if (code === 42)
          console.warn("Foamy Audio: availability reply exceeded 65536 bytes", sources ? "sources" : "sinks")
        return
      }
      var snapshot = Model.parseSinkAvailability(availabilityOutput.text)
      if (sources) {
        root.sourceAvailability = snapshot
      } else {
        root.sinkAvailability = snapshot
        root.sinkAvailabilityLoaded = true
      }
    }
  }
  AvailabilityProcess {
    id: sinkAvailabilityProc
    sources: false
  }
  AvailabilityProcess {
    id: sourceAvailabilityProc
    sources: true
  }

  // ---- AirPlay discovery -------------------------------------------------
  // The popup owns the scan session. A selected AirPlay output keeps it
  // alive after the last popup closes.
  //
  // One owner: the helper calls that read or change the session (status,
  // start, stop) run one at a time in airplaySessionProc, and each reply
  // settles in settleAirplayOperation(). Popup demand (wanted) and the
  // default output (sink) are separate inputs, read when a decision is made:
  // advanceAirplaySession() picks the next step once nothing runs.
  //
  // airplaySession, what the helper last reported:
  //   "idle"      no session (or none reported yet)
  //   "active"    a session this shell ends when no popup wants it and the
  //               output is not AirPlay; no output at all counts as local
  //   "leftover"  a session seen with no popup and no bound output, as a
  //               crashed shell leaves it: ended only under a bound output
  //               that is not AirPlay, never while the output is unknown
  // airplayOperation, the helper call that runs:
  //   ""           none
  //   "observe"    status at startup, or when a popup opens on an active session
  //   "observeWithOutputChange"  recheck after the default changed; settle using the current output
  //   "follow"     remember a local switch made outside the panel
  //   "followWithOutputChange"  a later switch needs one fresh observation
  //   "start"      a scan
  //   "reconcile"  status after a start that ended without saying whether
  //                it left a session
  //   "stop"       end the session and release Foamy's discovery module
  //   "stopWithOutputChange"  recheck a retained session against the new output
  property string airplaySession: "idle"
  property string airplayOperation: ""
  readonly property bool airplayDiscoveryActive: airplaySession !== "idle"
  // An opened popup wants one scan, or the results of the session that runs.
  // Cleared when a start begins or a session serves the popup, and on
  // release: a failed scan is not retried until a popup opens again.
  property bool airplayScanRequested: false
  // Teardown starts a detached stop. Ignore observations from before that stop.
  property int airplaySessionGeneration: 0
  property string airplayScanState: "idle"
  property string airplayError: ""
  property string airplayStopResultState: "idle"
  // A switch outside the panel may have no saved speaker names. Keep the
  // move pending until routing succeeds or the session ends.
  property bool airplayMovePending: false
  readonly property string airplayStopMode: airplayMovePending ? "--follow-default" : "--skip-restore"
  property var airplayPeers: []
  property var selectedAirplayNames: []
  readonly property bool airplayBusy: airplayOperation !== "" || airplaySelectProc.running
  readonly property bool airplayStopping: airplayOperation === "stop" || airplayOperation === "stopWithOutputChange" || airplayScanState === "stopping"
  readonly property bool airplayFollowing: airplayOperation === "follow" || airplayOperation === "followWithOutputChange"
  readonly property bool airplaySelecting: airplaySelectProc.running || airplayStopping || airplayFollowing
  readonly property bool waitingForReceivers: airplayScanState === "scanning" || airplayScanState === "expired"
  readonly property bool airplayScanning: airplayOperation === "start" || waitingForReceivers || (wanted && airplayScanRequested && !airplayStopping)

  onDemandedChanged: {
    if (demanded) {
      releaseTimer.stop()
      if (!wanted) {
        wanted = true
        acquire()
      }
    } else {
      releaseTimer.restart()
    }
  }

  Timer {
    id: releaseTimer
    interval: 400
    onTriggered: {
      if (root.demanded)
        return
      root.wanted = false
      root.release()
    }
  }

  function acquire() {
    // A start that still runs serves this popup too.
    airplayScanRequested = airplayOperation !== "start"
    // A popup that wants the session decides its end from now on.
    if (airplaySession === "leftover")
      airplaySession = "active"
    if (airplayOperation !== "")
      return
    // Re-check a session we think is running: another shell generation may have ended it.
    if (airplaySession === "active")
      beginAirplayOperation("observe", ["status"])
    else
      Qt.callLater(advanceAirplaySession)
  }

  function release() {
    airplayScanRequested = false
    airplayScanTimeout.stop()
    // The search and its empty-scan deadline belong to the popup: once it
    // has closed, an output that is still binding keeps the session.
    if (waitingForReceivers && airplayOperation !== "start")
      airplayScanState = "idle"
    advanceAirplaySession()
  }

  // The last panel is going away (plugin disabled or removed, shell exit):
  // end its unused session and keep any selected AirPlay output playing.
  function teardown() {
    airplayScanRequested = false
    if (airplaySession !== "active" || airplayStopping || (sink && !readySink) || airplayActive)
      return
    // Detached: the shell may be quitting. A status reply on its way now
    // describes the session before this stop.
    airplaySessionGeneration++
    Quickshell.execDetached(airplayCommand(["stop", airplayStopMode]))
    airplayMovePending = false
    airplaySession = "idle"
    airplayScanTimeout.stop()
    airplayScanState = "idle"
  }

  // The next step once no helper call runs. A popup that asked for a scan
  // gets one, or the results of the session that runs; without a popup the
  // session ends where stopUnwantedDiscovery() allows.
  function advanceAirplaySession() {
    if (airplayOperation !== "")
      return
    if (!wanted) {
      stopUnwantedDiscovery(sink)
      return
    }
    if (!airplayScanRequested)
      return
    if (airplaySession === "idle") {
      startAirplayScan()
      return
    }
    airplayScanRequested = false
    showAirplayScan()
  }

  // The speakers found so far, or a search until the empty-scan deadline.
  function showAirplayScan() {
    if (rawWirelessAudioSinks.length > 0) {
      airplayScanTimeout.stop()
      airplayScanState = "results"
    } else {
      airplayScanState = "scanning"
      airplayScanTimeout.restart()
    }
  }

  // Ends a session no popup wants, the way release() does, under `output`
  // (the default output, or one to check). A leftover session needs a bound
  // output that is not AirPlay: at startup the sink can still be null or
  // unbound, and `stop` would cut an AirPlay output that is playing. A
  // session this shell used also ends with no output at all. Returns
  // whether a stop started.
  function stopUnwantedDiscovery(output) {
    if (airplaySession === "idle" || wanted || airplayBusy || airplayStopping || airplayHelperUnavailable)
      return false
    if (output ? output.ready !== true || !output.name : airplaySession === "leftover")
      return false
    if (Model.isAirplaySink(output))
      return false
    stopAirplayDiscovery()
    return true
  }

  function parseAirplayPayload(raw) {
    try {
      var payload = JSON.parse(String(raw || "").trim())
      return payload && typeof payload === "object" ? payload : ({})
    } catch (error) {
      return ({
          ok: false,
          error: "AirPlay helper returned invalid data"
        })
    }
  }

  function preferredLocalSink() {
    if (sink && !Model.isAirplaySink(sink))
      return sink
    for (var i = 0; i < audioSinks.length; i++)
      if (audioSinks[i] && !Model.isAirplaySink(audioSinks[i]))
        return audioSinks[i]
    return null
  }

  function beginAirplayOperation(operation, args) {
    airplayOperation = operation
    airplaySessionProc.generation = airplaySessionGeneration
    airplaySessionProc.begin(args)
  }

  // The one end of every session call: exited, timed out or never started.
  function settleAirplayOperation(code, raw, generation) {
    var operation = airplayOperation
    airplayOperation = ""
    if (airplayHelperUnavailable)
      return
    if (operation === "start")
      applyAirplayStart(code, raw)
    else if (operation === "stop" || operation === "stopWithOutputChange")
      applyAirplayStop(code, raw, operation === "stopWithOutputChange")
    else if (generation !== airplaySessionGeneration)
      advanceAirplaySession()
    else if (operation === "follow" || operation === "followWithOutputChange")
      applyAirplayFollow(code, raw, operation === "followWithOutputChange")
    else if (operation === "reconcile")
      applyAirplayRecovery(code, raw)
    else
      applyAirplayStatus(code, raw, operation === "observeWithOutputChange")
  }

  function startAirplayScan() {
    if (airplayOperation !== "" || !wanted)
      return
    airplayScanRequested = false
    if (airplayHelperUnavailable) {
      airplayError = FoamyNative.UNAVAILABLE_TEXT
      airplayScanState = "error"
      return
    }
    var restore = preferredLocalSink()
    airplayError = ""
    airplayScanState = "scanning"
    beginAirplayOperation("start", ["start", "--restore-id", restore && restore.id !== undefined ? String(restore.id) : "", "--restore-name", restore && restore.name ? String(restore.name) : ""])
  }

  function applyAirplayStart(code, raw) {
    var payload = raw ? parseAirplayPayload(raw) : ({})
    if (code !== 0 || payload.ok !== true) {
      // A failed scan can still leave a session. release() must be able to
      // end it, even when the popup closed before this answer.
      airplaySession = payload.active === true ? "active" : "idle"
      airplayScanState = "error"
      airplayError = String(payload.error || "Could not start AirPlay discovery")
      // An interrupted helper may have persisted the session before scanning.
      if (typeof payload.active !== "boolean")
        beginAirplayOperation("reconcile", ["status"])
      else
        advanceAirplaySession()
      return
    }
    airplaySession = "active"
    airplayPeers = payload.peers && payload.peers.slice ? payload.peers.slice() : []
    selectedAirplayNames = payload.selectedNames || []
    if (wanted)
      showAirplayScan()
    else
      airplayScanState = rawWirelessAudioSinks.length > 0 ? "results" : "idle"
    advanceAirplaySession()
  }

  // The status after an interrupted start. A session it reports stays
  // behind the start's error; the popup's scan is not repeated.
  function applyAirplayRecovery(code, raw) {
    var payload = parseAirplayPayload(raw)
    if (code === 0 && payload.ok === true) {
      if (payload.active === true) {
        airplaySession = "active"
        airplayPeers = payload.peers && payload.peers.slice ? payload.peers.slice() : []
        selectedAirplayNames = payload.selectedNames || []
      } else if (payload.active === false) {
        clearAirplaySession()
      }
    }
    advanceAirplaySession()
  }

  function stopAirplayDiscovery(resultState = "idle") {
    if (airplayOperation !== "" || airplayHelperUnavailable)
      return
    airplayScanTimeout.stop()
    airplayStopResultState = resultState
    airplayScanState = "stopping"
    beginAirplayOperation("stop", ["stop", airplayStopMode])
  }

  function applyAirplayStop(code, raw, outputChanged) {
    var payload = raw ? parseAirplayPayload(raw) : ({})
    if (code !== 0 || payload.ok !== true) {
      // The session may remain; the next release tries again, nothing earlier.
      airplayScanRequested = false
      airplayScanState = "error"
      airplayError = String(payload.error || "Could not stop AirPlay")
      return
    }
    airplayError = ""
    // Replay a change that arrived during cleanup once. Without a change,
    // wait for a new output event to avoid repeatedly stopping playback.
    if (payload.active === true) {
      airplaySession = "active"
      airplayScanState = "results"
      if (outputChanged)
        routeReadySink()
      if (wanted || outputChanged)
        advanceAirplaySession()
      return
    }
    clearAirplaySession()
    airplayScanState = airplayStopResultState
    // A popup opened during the stop gets its scan now.
    advanceAirplaySession()
  }

  function clearAirplaySession() {
    airplaySession = "idle"
    airplayMovePending = false
    selectedAirplayNames = []
    // Changing the peer list also invalidates Firewall Help for the old peers.
    airplayPeers = []
  }

  // A status reply: at startup, when a popup opens on an active session, or
  // from a test. A failed status keeps what was known.
  function applyAirplayStatus(code, raw, outputChanged = false) {
    var payload = parseAirplayPayload(raw)
    if (code === 0 && payload.ok === true) {
      if (payload.active === true) {
        airplaySession = airplaySession !== "active" && !wanted && !readySink ? "leftover" : "active"
        airplayPeers = payload.peers && payload.peers.slice ? payload.peers.slice() : []
        selectedAirplayNames = payload.selectedNames || []
        // Only popup demand owns an empty-scan deadline (advanceAirplaySession).
        airplayScanState = rawWirelessAudioSinks.length > 0 ? "results" : "idle"
      } else if (payload.active === false) {
        clearAirplaySession()
      }
    }
    if (outputChanged)
      routeReadySink()
    advanceAirplaySession()
  }

  function airplaySelected(node) {
    if (!node || !airplayActive)
      return false
    return sink.name === node.name || (String(sink.name).indexOf("foamy_airplay_group_") === 0 && selectedAirplayNames.indexOf(String(node.name)) >= 0)
  }

  function selectAirplaySink(node) {
    if (!node || !airplayDiscoveryActive || airplaySelecting)
      return
    // An external output switch can leave the saved group membership stale.
    var names = !airplayActive ? [] : String(sink.name).indexOf("foamy_airplay_group_") === 0 ? selectedAirplayNames.slice() : [String(sink.name)]
    var index = names.indexOf(String(node.name))
    if (index < 0)
      names.push(String(node.name))
    else
      names.splice(index, 1)
    airplayError = ""
    // "--": a sink name that starts with "-" stays a name, never an option.
    airplaySelectProc.command = airplayCommand(["select", "--"].concat(names))
    airplaySelectProc.running = true
  }

  function selectLocalSink(node) {
    if (!node || airplaySelecting)
      return
    if (!airplayDiscoveryActive) {
      setDefaultSink(node)
      return
    }
    // Disconnect receivers without unloading discovery while the list is in use.
    airplayError = ""
    airplaySelectProc.command = airplayCommand(["select", "--local-name", String(node.name)])
    airplaySelectProc.running = true
  }

  onRawWirelessAudioSinksChanged: {
    if (rawWirelessAudioSinks.length > 0 && airplayDiscoveryActive) {
      airplayScanTimeout.stop()
      if (waitingForReceivers)
        airplayScanState = "results"
    }
  }

  component DiscoveryProcess: Process {
    property bool pending: false
    signal settled(int code, string output)

    function begin(args) {
      pending = true
      command = ["timeout", "--kill-after=1s", "125s"].concat(root.airplayCommand(args))
      running = true
    }

    function finish(code, output) {
      if (!pending)
        return
      pending = false
      root.airplayExited(code)
      settled(code, output)
    }
    stdout: StdioCollector {
      id: discoveryOutput
      waitForEnd: true
    }
    onExited: function (code, status) {
      finish(status === 0 ? code : -1, discoveryOutput.text)
    }
    // A wrapper that failed to launch only changes running to false.
    onRunningChanged: if (!running)
      finish(-1, "")
  }

  // Serialize observations of the default with session changes.
  DiscoveryProcess {
    id: airplaySessionProc
    // airplaySessionGeneration when the call began.
    property int generation: 0
    onSettled: (code, output) => root.settleAirplayOperation(code, output, generation)
  }

  // A selection reply describes its own route. The default may already
  // have changed again while the helper was moving the app streams.
  function reconcileClosedSelection() {
    if (wanted)
      return
    if (readySink && selectedAirplayNames.length)
      routeReadySink()
    else
      advanceAirplaySession()
  }

  function applyAirplayFollow(code, raw, outputChanged) {
    // Following a local output does not complete the popup's receiver scan.
    var scan = airplayScanState
    applyAirplaySelection(code, raw)
    var failed = airplayScanState === "error"
    if (failed)
      airplayScanRequested = false
    if (scan === "expired" && wanted && rawWirelessAudioSinks.length === 0) {
      if (outputChanged)
        airplayMovePending = true
      stopAirplayDiscovery("empty")
      return
    }
    if (scan === "scanning" && !failed)
      airplayScanState = "scanning"
    if (outputChanged)
      routeReadySink()
    if (wanted)
      advanceAirplaySession()
    else
      reconcileClosedSelection()
  }

  function applyAirplaySelection(code, raw) {
    var payload = parseAirplayPayload(raw)
    if (code !== 0 || payload.ok !== true) {
      airplayError = String(payload.error || "Could not change output.")
      airplayScanState = "error"
      // A select that failed after the output changed names the speakers
      // that play now: the next tick in a group builds on them.
      if (Array.isArray(payload.selectedNames))
        selectedAirplayNames = payload.selectedNames
      // The shown text is a fixed catalog text; its cause goes to the log.
      if (typeof payload.details === "string" && payload.details !== "")
        console.warn("Foamy Audio AirPlay:", payload.details)
      return
    }
    airplayMovePending = false
    selectedAirplayNames = payload.selectedNames || []
    airplayScanState = "results"
  }

  Process {
    id: airplaySelectProc
    stdout: StdioCollector {
      id: airplaySelectOutput
      waitForEnd: true
    }
    onExited: function (code) {
      root.airplayExited(code)
      if (root.airplayHelperUnavailable)
        return
      root.applyAirplaySelection(code, airplaySelectOutput.text)
      if (!root.wanted)
        Qt.callLater(root.reconcileClosedSelection)
    }
  }

  function expireAirplayScan() {
    if (!wanted || !airplayDiscoveryActive || rawWirelessAudioSinks.length > 0)
      return
    // A one-shot deadline can fire while the session helper is busy.
    if (airplayFollowing)
      airplayScanState = "expired"
    else
      stopAirplayDiscovery("empty")
  }

  Timer {
    id: airplayScanTimeout
    interval: 8000
    onTriggered: root.expireAirplayScan()
  }

  // ---- Firewall help (Settings → Troubleshooting) -------------------------
  // The helper's `firewall-help` computes, as text, the UFW command that lets
  // the speakers found reach this computer, and the delete commands of rules
  // earlier versions recorded. The user copies and runs them: nothing here
  // runs with privileges or reads the firewall. The helper runs only while a
  // Settings page has the entry open (openFirewallHelp), never by itself.
  //
  // Every lookup has a number. Asking for one clears what is shown at once,
  // so no command of an earlier lookup can be copied while it runs, and a
  // reply counts only for the newest number.
  property string firewallHelpState: "" // "", "checking", "ok", "nopeers", "error", "unavailable"
  property var firewallHelpCommands: []
  property string firewallRecordState: "none" // "none", "rules", "invalid"
  property var firewallRecordCommands: []
  // Names the record whose rules show: Forget deletes only that one.
  property string firewallRecordRevision: ""
  property string firewallRecordPath: ""
  property string firewallRecordRecoveryPath: ""
  property bool firewallForgetFailed: false
  // The entries that are open (one Settings page per monitor panel).
  property int firewallHelpViewers: 0
  property int firewallHelpRequest: 0
  readonly property bool firewallHelpBusy: firewallHelpProc.running
  readonly property bool firewallForgetting: firewallHelpProc.running && firewallHelpProc.forget
  // The speakers the command is for.
  readonly property var firewallPeers: {
    const addresses = []
    for (let i = 0; i < airplayPeers.length; i++)
      if (airplayPeers[i] && airplayPeers[i].address)
        addresses.push(String(airplayPeers[i].address))
    return addresses
  }
  readonly property string firewallPeersKey: firewallPeers.join(" ")
  // Other speakers while an entry is open: the command shown is not theirs.
  onFirewallPeersKeyChanged: if (firewallHelpViewers > 0)
    requestFirewallHelp()

  function openFirewallHelp() {
    firewallHelpViewers++
    copyFailed = false
    firewallForgetFailed = false
    requestFirewallHelp()
  }
  function closeFirewallHelp() {
    if (firewallHelpViewers > 0)
      firewallHelpViewers--
  }
  // Retry after a failed lookup.
  function retryFirewallHelp() {
    if (firewallHelpViewers > 0)
      requestFirewallHelp()
  }

  function showFirewallHelp(state, help) {
    firewallHelpState = state
    firewallHelpCommands = help ? help.commands : []
    firewallRecordState = help ? help.recordState : "none"
    firewallRecordCommands = help ? help.recordCommands : []
    firewallRecordRevision = help ? help.recordRevision : ""
    firewallRecordPath = help ? help.recordPath : ""
    firewallRecordRecoveryPath = help ? help.recordRecoveryPath : ""
  }

  function requestFirewallHelp() {
    firewallHelpRequest++
    showFirewallHelp("checking", null)
    startFirewallHelp()
  }

  // One run at a time: a run that ends starts the lookup asked for meanwhile.
  function startFirewallHelp() {
    if (firewallHelpProc.running || firewallHelpState !== "checking")
      return
    if (firewallHelpViewers === 0) {
      // Every entry closed before the lookup could start: nobody waits for it.
      showFirewallHelp("", null)
      return
    }
    const args = ["firewall-help"]
    for (let i = 0; i < firewallPeers.length; i++)
      args.push("--peer", firewallPeers[i])
    firewallHelpProc.begin(args, false, firewallHelpRequest)
  }

  // After the user deleted the recorded rules: drop the record that shows.
  function forgetFirewallRules() {
    if (firewallHelpProc.running || firewallRecordState !== "rules" || firewallRecordRecoveryPath !== "" || firewallRecordRevision === "")
      return
    firewallForgetFailed = false
    firewallHelpProc.begin(["firewall-help", "--forget", "--revision", firewallRecordRevision], true, firewallHelpRequest)
  }

  function finishFirewallHelp(code, output, forget, request) {
    if (forget) {
      // "changed" is no failure: the record is another one now, and the
      // lookup below shows it. Without a helper for this CPU the lookup
      // says so.
      firewallForgetFailed = code !== 0 || Model.firewallForgetResult(output) === ""
      if (firewallForgetFailed)
        console.warn("Foamy Audio firewall help: could not forget the recorded rules:", String(output).trim().slice(0, 2000))
      firewallHelpRequest++
      showFirewallHelp("checking", null)
    } else if (request === firewallHelpRequest) {
      // Only the newest lookup's end counts, whatever its exit code.
      if (firewallHelpViewers === 0) {
        showFirewallHelp("", null)
      } else if (FoamyNative.unavailable(code)) {
        // No helper for this CPU: say so. A reopened entry asks again.
        showFirewallHelp("unavailable", null)
      } else {
        // The helper replies with exit 0, or 1 for an error it reports
        // (native/src/main.rs). Any other end (its deadline, a crash, a
        // command that never started) has no reply to read.
        const help = code === 0 || code === 1 ? Model.parseFirewallHelp(output) : null
        showFirewallHelp(help ? help.state : "error", help)
        // No list is left: "the list was left unchanged" would be about
        // nothing. A lookup that failed says nothing about the list.
        if (help && help.recordState === "none")
          firewallForgetFailed = false
        if (!help)
          console.warn("Foamy Audio firewall help: the helper failed or sent an invalid reply, exit", code)
        else if (help.details !== "")
          console.warn("Foamy Audio firewall help:", help.details)
      }
      return
    }
    // The end of an older lookup is dropped; the newest one runs now.
    // Deferred: out of the process's own signal handler.
    Qt.callLater(startFirewallHelp)
  }

  Process {
    id: firewallHelpProc
    property bool pending: false
    property bool forget: false
    property int request: 0

    function begin(args, forgetting, number) {
      pending = true
      forget = forgetting
      request = number
      // The helper gives itself 25 s (native/src/firewall.rs, RUN_BUDGET).
      command = ["timeout", "--kill-after=1s", "30s"].concat(FoamyNative.command(root.pluginDir, "foamy-audio-helper", args))
      running = true
    }
    // The one end of a run: exited, or never started (then Quickshell emits
    // no exited(), only running -> false).
    function finish(code, output) {
      if (!pending)
        return
      pending = false
      root.finishFirewallHelp(code, output, forget, request)
    }
    stdout: StdioCollector {
      id: firewallHelpOutput
      waitForEnd: true
    }
    onExited: function (code, status) {
      finish(status === 0 ? code : -1, firewallHelpOutput.text)
    }
    onRunningChanged: if (!running)
      finish(-1, "")
  }

  // ---- Copy (the commands of the firewall help) --------------------------
  // The text goes to wl-copy on standard input, never into an argument. One
  // copy runs at a time and the last request wins: a request made during a
  // run replaces the one that waited, and only it runs next.
  property string copiedText: ""
  property bool copyFailed: false

  function copyText(text) {
    copyProc.next = String(text)
    copyProc.waiting = true
    drainCopy()
  }

  function drainCopy() {
    // `running` too: Quickshell reports the exit before it clears `running`,
    // and a start in between would be lost.
    if (copyProc.pending || copyProc.running || !copyProc.waiting)
      return
    copyProc.waiting = false
    copyProc.text = copyProc.next
    copyProc.next = ""
    copyFailed = false
    copyProc.pending = true
    copyProc.stdinEnabled = true
    copyProc.running = true
  }

  function finishCopy(ok) {
    if (!copyProc.pending)
      return
    copyProc.pending = false
    copyProc.stdinEnabled = false
    // With a newer request waiting, its outcome is the one to show.
    if (!copyProc.waiting) {
      copiedText = ok ? copyProc.text : ""
      copyFailed = !ok
      if (ok)
        copiedTimer.restart()
    }
    copyProc.text = ""
    // Deferred: out of the process's own signal handler. A request made
    // before it runs starts at once and this call then finds nothing to do.
    if (copyProc.waiting)
      Qt.callLater(drainCopy)
  }

  Process {
    id: copyProc
    property string text: ""
    property string next: ""
    property bool waiting: false
    property bool pending: false
    // Under timeout, so a stuck wl-copy cannot hold back later copies.
    command: ["timeout", "--kill-after=1s", "5s", "wl-copy"]
    onStarted: {
      write(copyProc.text)
      // Closes standard input: wl-copy reads to its end.
      copyProc.stdinEnabled = false
    }
    onExited: function (code, status) {
      root.finishCopy(status === 0 && code === 0)
    }
    onRunningChanged: if (!running) {
      root.finishCopy(false)
      // A request that waited for `running` to clear starts now.
      if (copyProc.waiting)
        Qt.callLater(root.drainCopy)
    }
  }

  // How long a Copy button says "Copied".
  Timer {
    id: copiedTimer
    interval: 2000
    onTriggered: root.copiedText = ""
  }

  Component.onCompleted: {
    resolveVolumeSink()
    beginAirplayOperation("observe", ["status"])
  }
  Component.onDestruction: teardown()
}
