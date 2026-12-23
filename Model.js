function isPlaybackStream(node) {
  if (!node || !node.isStream) return false
  if (node.isSink === true) return true

  var mediaClass = String(node.type || "")
  return mediaClass.indexOf("Stream/Output/Audio") !== -1
    || mediaClass.indexOf("AudioOutStream") !== -1
    || mediaClass.indexOf("Output") !== -1
}

function isAudioSource(node) {
  if (!node) return false
  if (node.audio) return true

  var mediaClass = String(node.type || "")
  return mediaClass.indexOf("Audio/Source") !== -1
    || mediaClass.indexOf("AudioSource") !== -1
    || mediaClass.indexOf("Source") !== -1
}

// Repeaters get rows of primitives, never live PwNode objects: PipeWire can
// remove a node while Quickshell is dispatching the removal, and a delegate
// still holding it dereferences a dead QObject (the 4.5 first-party fix).
function nodeRow(node) {
  if (!node || node.id === undefined || node.id === null) return null
  return { id: node.id, name: String(node.name || "") }
}

function rowSnapshot(list) {
  var values = list && list.length ? list : []
  var rows = []
  for (var i = 0; i < values.length; i++) {
    var row = nodeRow(values[i])
    if (row) rows.push(row)
  }
  return rows
}

// A row resolves to the live node with the same id and name, or null.
function nodeFor(row, nodes) {
  if (!row) return null
  var list = nodes || []
  for (var i = 0; i < list.length; i++) {
    var n = list[i]
    if (n && n.id === row.id && String(n.name || "") === row.name) return n
  }
  return null
}

// A virtual source (Audio/Source/Virtual) has no PwNode.audio in Quickshell;
// `omarchy-audio-sink-availability sources` still lists it.
function isUntypedSource(node, sourceAvailability) {
  if (!node || node.audio || node.isStream || node.isSink) return false
  var name = String(node.name || "")
  return name !== "" && !!sourceAvailability && Object.prototype.hasOwnProperty.call(sourceAvailability, name)
}

// Only a confirmed unplugged device is hidden. Keep the current input
// selectable even if PipeWire omits it or reports its port unplugged.
function availableDevices(candidates, availability, current) {
  var list = []
  for (var i = 0; i < candidates.length; i++) {
    var name = candidates[i] && candidates[i].name
    if (!name || availability[String(name)] !== false) list.push(candidates[i])
  }
  if (current && list.indexOf(current) < 0) list.unshift(current)
  return list
}

// The meter helper's argv after its tool name. A PipeWire node name is chosen
// by whichever client created the node and may start with "-"; after "--" the
// helper takes it as the capture target, never as one of its own options.
function microphonePeakArgs(target, channelMap, passive) {
  var args = ["microphone-peak"]
  if (passive) args.push("--passive")
  return args.concat(["--", String(target), String(channelMap)])
}

// `omarchy-audio-input-set-default <id> <name>`, run detached. The host
// script runs wpctl and pactl with no deadline of its own, so a wedged
// pipewire-pulse would leave one hung script (and its children) per click.
// `timeout` signals its whole process group: 10 s, then SIGKILL 1 s later.
function inputDefaultCommand(id, name) {
  return ["timeout", "--kill-after=1s", "10s", "omarchy-audio-input-set-default", String(id), String(name)]
}

function parseSinkAvailability(raw) {
  var next = {}
  var lines = String(raw || "").split("\n")
  for (var i = 0; i < lines.length; i++) {
    var line = lines[i].trim()
    if (!line) continue
    var parts = line.split("\t")
    if (parts.length >= 2) next[parts[0]] = parts[1] !== "0"
  }
  return next
}

// The helper's `firewall-help` replies, checked before Settings shows them.
// A command is text the user copies into a terminal: one bounded line of
// exactly the form the helper documents (native/src/main.rs), nothing else.
// The allow list holds only allow commands and the record only delete
// commands, each for the interface and network its own entry names.
var FIREWALL_RULE = "allow in on ([A-Za-z0-9_.-]{1,15}) proto udp from ([0-9a-f.:]{2,45}/[0-9]{1,3}) to any port 6001:6002 comment '(Foamy Audio AirPlay(?: uid [0-9]{1,10})?)'"
var FIREWALL_ALLOW = "sudo ufw "
var FIREWALL_DELETE = "sudo ufw delete "
var FIREWALL_COMMENT = "Foamy Audio AirPlay"
var FIREWALL_MAX_COMMANDS = 256
var FIREWALL_REVISION = /^[0-9a-f-]{1,40}$/

// Dotted IPv4: four numbers 0 to 255 without leading zeros.
function firewallIpv4(text) {
  var parts = text.split(".")
  if (parts.length !== 4) return false
  for (var i = 0; i < 4; i++)
    if (!/^(?:0|[1-9][0-9]{0,2})$/.test(parts[i]) || Number(parts[i]) > 255) return false
  return true
}

// IPv6 in lower case: eight groups, or fewer around one "::"; the last two
// groups may be a dotted IPv4 address.
function firewallIpv6(text) {
  var sides = text.split("::")
  if (sides.length > 2) return false
  var groups = 0
  for (var i = 0; i < sides.length; i++) {
    if (sides[i] === "") {
      if (sides.length === 1) return false
      continue
    }
    var fields = sides[i].split(":")
    for (var j = 0; j < fields.length; j++) {
      var last = i === sides.length - 1 && j === fields.length - 1
      if (last && fields[j].indexOf(".") >= 0) {
        if (!firewallIpv4(fields[j])) return false
        groups += 2
      } else if (/^[0-9a-f]{1,4}$/.test(fields[j])) {
        groups++
      } else {
        return false
      }
    }
  }
  return sides.length === 2 ? groups <= 7 : groups === 8
}

// Whether `text` is address/prefix: a well-formed address and a prefix its
// family has, from `least` up (0 is every address).
function firewallNetwork(text, least) {
  var parts = text.split("/")
  if (parts.length !== 2 || !/^(?:0|[1-9][0-9]{0,2})$/.test(parts[1])) return false
  var prefix = Number(parts[1])
  if (prefix < least) return false
  if (firewallIpv4(parts[0])) return prefix <= 32
  return firewallIpv6(parts[0]) && prefix <= 128
}

// The rules of a list of {interface, network, command} entries, each as
// {command, scope, comment}, or null when one entry's command is not `start`
// (FIREWALL_ALLOW or FIREWALL_DELETE) and the rule, and nothing else, or its
// network has a prefix below `least`.
function firewallRules(list, start, least) {
  if (!Array.isArray(list) || list.length > FIREWALL_MAX_COMMANDS) return null
  var form = new RegExp("^" + start + FIREWALL_RULE + "$")
  var rules = []
  for (var i = 0; i < list.length; i++) {
    var entry = list[i]
    var command = entry ? entry.command : null
    var match = typeof command === "string" ? form.exec(command) : null
    if (!match || match[1] !== entry.interface || match[2] !== entry.network || !firewallNetwork(match[2], least)) return null
    rules.push({
      command: command,
      scope: match[1] + " " + match[2],
      comment: match[3]
    })
  }
  return rules
}

function firewallTexts(rules) {
  return rules.map(function (rule) {
    return rule.command
  })
}

function firewallCommentsMatch(allowed, recorded) {
  // An allow command has the comment of the first recorded rule for its
  // interface and network, or the plain comment when the record has no such
  // rule. With another comment UFW would change the comment of the existing
  // rule, and the recorded delete command would no longer match.
  var comments = new Map()
  for (var rule of recorded) {
    if (!comments.has(rule.scope)) comments.set(rule.scope, rule.comment)
  }
  return allowed.every(function (rule) {
    return rule.comment === (comments.has(rule.scope) ? comments.get(rule.scope) : FIREWALL_COMMENT)
  })
}

function firewallRecordMetadata(record) {
  // Forget names the record by its revision: rules without one cannot be forgotten.
  var revision = typeof record.revision === "string" ? record.revision : ""
  if (record.state === "rules" && !FIREWALL_REVISION.test(revision)) return null
  var path = typeof record.path === "string" && record.path.length <= 4096 ? record.path.replace(/[\u0000-\u001f\u007f\u2028\u2029]/g, " ") : ""
  var recovery = record.recoveryPath
  if (recovery !== undefined && (typeof recovery !== "string" || recovery.charAt(0) !== "/" || recovery.length > 4096))
    return null
  return {
    revision: record.state === "rules" ? revision : "",
    path: path,
    recoveryPath: recovery ? recovery.replace(/[\u0000-\u001f\u007f-\u009f\u2028-\u202e\u2066-\u2069]/g, " ") : ""
  }
}

// { state: "ok" | "nopeers" | "error", commands, recordState: "none" |
// "rules" | "invalid", recordCommands, recordRevision, recordPath, details },
// or null for a reply that is not one.
function parseFirewallHelp(raw) {
  var reply
  try {
    reply = JSON.parse(String(raw || ""))
  } catch (error) {
    return null
  }
  var record = reply ? reply.record : null
  if (!record || ["ok", "nopeers", "error"].indexOf(reply.state) < 0 || ["none", "rules", "invalid"].indexOf(record.state) < 0) return null
  // A suggestion never lets every address in. An old record may hold such a
  // rule, and its delete command must still show.
  var allowed = firewallRules(reply.commands, FIREWALL_ALLOW, 1)
  var recorded = firewallRules(record.commands, FIREWALL_DELETE, 0)
  if (!allowed || !recorded) return null
  if ((reply.state === "ok") !== (allowed.length > 0) || (record.state === "rules") !== (recorded.length > 0)) return null
  if (!firewallCommentsMatch(allowed, recorded)) return null
  var metadata = firewallRecordMetadata(record)
  if (!metadata) return null
  var details = [reply.details, record.details].filter(function (text) {
    return typeof text === "string" && text !== ""
  })
  return {
    state: reply.state,
    commands: firewallTexts(allowed),
    recordState: record.state,
    recordCommands: firewallTexts(recorded),
    recordRevision: metadata.revision,
    recordPath: metadata.path,
    recordRecoveryPath: metadata.recoveryPath,
    details: details.join("; ").slice(0, 2000)
  }
}

// What `firewall-help --forget` did: "forgotten" or "none" (no record is
// left), "changed" (the record is not the one shown; it stays), or "" for a
// failure or a reply that is not one.
function firewallForgetResult(raw) {
  try {
    var reply = JSON.parse(String(raw || ""))
    return reply && ["forgotten", "none", "changed"].indexOf(reply.state) >= 0 ? reply.state : ""
  } catch (error) {
    return ""
  }
}

function friendlyDeviceLabel(text) {
  var label = String(text || "").trim()
  label = label.replace(/^sof-soundwire\s+/i, "")
  label = label.replace(/^built-?in audio\s+/i, "")
  label = label.replace(/\s+Output$/i, "")
  label = label.replace(/\s+Input$/i, "")
  label = label.replace(/\bMicrophones\b/g, "Microphone")
  return label
}

function nodeProps(node) {
  return node && node.ready && node.properties ? node.properties : {}
}

function normalizedBluetoothAddress(value) {
  return String(value || "").trim().toLowerCase().replace(/[^0-9a-f]/g, "")
}

function bluetoothSinkMatchesDevice(node, device) {
  if (!node || !device) return false

  var p = nodeProps(node)
  var address = normalizedBluetoothAddress(device.address)
  var propertyAddress = normalizedBluetoothAddress(p["api.bluez5.address"] || p["bluez5.address"] || "")
  var nodeName = normalizedBluetoothAddress(node.name || p["node.name"] || "")
  if (address && (propertyAddress === address || nodeName.indexOf(address) !== -1)) return true

  var label = String(device.deviceName || device.name || "").trim().toLowerCase()
  var nodeLabel = String([
    node.description, node.nickname, node.nick,
    p["node.description"] || "", p["node.nick"] || "",
    p["device.description"] || "", p["device.alias"] || ""
  ].join(" ")).toLowerCase()
  return label !== "" && nodeLabel.indexOf(label) !== -1
}

function bluetoothDeviceForSink(node, devices) {
  var list = devices || []
  for (var i = 0; i < list.length; i++) {
    if (bluetoothSinkMatchesDevice(node, list[i])) return list[i]
  }
  return null
}

function bluetoothDeviceIsHeadset(device) {
  var icon = String(device ? device.icon : "").toLowerCase()
  return icon.indexOf("headset") !== -1 || icon.indexOf("headphone") !== -1
}

function nodeLabel(node) {
  if (!node) return "Unknown"
  var p = nodeProps(node)
  var description = friendlyDeviceLabel(node.description || p["node.description"] || "")

  // Game and Chat are separate routing endpoints, not cosmetic profile names.
  if (/\s(?:game|chat)$/i.test(description)) return description

  var nickname = friendlyDeviceLabel(node.nickname || node.nick || p["node.nick"] || p["device.profile.description"] || "")
  if (nickname) return nickname
  return description || friendlyDeviceLabel(node.name || "Unknown")
}

function isAirplaySink(node) {
  if (!node) return false
  var p = nodeProps(node)
  var api = String(p["device.api"] || p["node.driver"] || "").toLowerCase()
  var name = String(node.name || p["node.name"] || "").toLowerCase()
  return api === "raop"
    || name.indexOf("foamy_airplay_group_") === 0
    || name.indexOf("raop_sink") !== -1
    || name.indexOf("raop-sink") !== -1
    || String(p["raop.ip"] || "") !== ""
    || String(p["raop.name"] || "") !== ""
}

function airplayPeerForSink(node, peers) {
  if (!node) return null
  var p = nodeProps(node)
  var name = String(node.name || p["node.name"] || "").toLowerCase()
  // Match complete endpoints first: an IP prefix can name a different room.
  for (var i = 0; i < peers.length; i++) {
    var peer = peers[i]
    var endpoint = String(peer.hostname || "") + "." + String(peer.address || "") + "." + String(peer.port || "")
    if (name === "raop_sink." + endpoint.toLowerCase()
        || (peer.address && String(p["raop.ip"] || "") === peer.address)) return peer
  }
  var room = airplayRoomLabel(node).toLowerCase()
  var matches = peers.filter(function(peer) { return String(peer.name || "").toLowerCase() === room })
  return matches.length === 1 ? matches[0] : null
}

function uniqueAirplaySinks(nodes, peers, selected) {
  var result = [], keys = []
  nodes.forEach(function(node) {
    if (String(node.name || "").indexOf("foamy_airplay_group_") === 0) return
    var peer = airplayPeerForSink(node, peers)
    var key = peer ? String(peer.hostname).toLowerCase() + ":" + peer.port : node.name
    var index = keys.indexOf(key)
    if (index < 0) { keys.push(key); result.push(node) }
    // Keep the active endpoint when multiple interfaces expose one receiver.
    else if (selected && node.name === selected.name) result[index] = node
  })
  return result
}

function cleanAirplayLabel(text) {
  var label = String(text || "").trim()
  if (!label) return ""
  label = label.replace(/\\032/g, " ")
  label = label.replace(/^raop[_. -]*sink[_. -]*/i, "")
  label = label.replace(/\.local(?:\..*)?$/i, "")
  label = label.replace(/^[0-9a-f]{12}@/i, "")
  label = label.replace(/^[0-9a-f]{2}(?:[:-]?[0-9a-f]{2}){5}@/i, "")
  label = label.replace(/^airplay\s+(?:to\s+)?/i, "")
  return friendlyDeviceLabel(label)
}

function airplayRoomLabel(node) {
  if (!node) return "AirPlay speaker"
  var p = nodeProps(node)
  var values = [
    p["raop.name"],
    node.nickname,
    p["node.nick"],
    node.description,
    p["node.description"],
    node.name,
    p["node.name"]
  ]
  for (var i = 0; i < values.length; i++) {
    var label = cleanAirplayLabel(values[i])
    if (label && label.toLowerCase() !== "airplay") return label
  }
  return "AirPlay speaker"
}

function portLabel(label, port) {
  if (!port || typeof port.label !== "string" || port.label.length > 128) return label
  var name = port.label.trim()
  if (!name || /[\r\n\t\u2028\u2029]/.test(name) || label.toLowerCase().includes(name.toLowerCase())) return label
  return label + " · " + name
}

function outputGlyph(volume, muted, headphones) {
  if (muted || !(volume > 0)) return "\ueee8"
  if (headphones) return "\u{F02CB}"
  if (volume >= 0.67) return "\uf028"
  if (volume >= 0.34) return "\uf027"
  return "\uf026"
}

function wiredSink(node, props) {
  return /^alsa_output[.]/.test(node.name || props["node.name"] || "") || props["device.api"] === "alsa"
}

function isHeadphones(node, bluetoothDevices, port) {
  if (!node) return false
  var p = nodeProps(node)
  var hasPort = port && typeof port.headphones === "boolean"
  if (hasPort) {
    // Game/Chat routes can report a speaker port. A product name alone is ambiguous.
    var role = /(?:^|\s)(?:game|gaming|chat)$/i
    if (role.test(node.description) || role.test(p["node.description"])
      || p["device.profile-set"] === "usb-gaming-headset.conf") return true
    // A paired device name can be a substring of an unrelated ALSA sink.
    if (wiredSink(node, p)) return port.headphones
  }
  var device = bluetoothDeviceForSink(node, bluetoothDevices)
  var bluetooth = device || /^bluez[._]/.test(node.name || "") || p["device.api"] === "bluez5"
    || p["api.bluez5.address"] || p["bluez5.address"]
  if (hasPort && !bluetooth) return port.headphones

  var blob = String([
    node.name, node.description, node.nickname,
    p["device.icon-name"],
    p["device.product.name"],
    p["device.profile-set"],
    p["device.profile.name"],
    p["device.profile.description"],
    p["node.description"],
    p["node.nick"]
  ].join(" ")).toLowerCase()
  if (/headphone|headset|earbud|earphone|airpod|\b(?:game|gaming|chat)\b/.test(blob)) return true

  // PipeWire often labels a Bluetooth headset only by product name. Match its
  // BlueZ address and use the semantic icon instead of guessing from branding.
  return bluetoothDeviceIsHeadset(device)
}

function friendlyStreamLabel(label) {
  label = String(label || "").trim()
  if (!label) return ""

  var known = {
    "spotify": "Spotify"
  }
  var normalized = label.toLowerCase()
  return known[normalized] || label
}

function streamLabelKey(label) {
  return String(label || "").trim().toLowerCase()
}

function streamLabelIsGeneric(label) {
  return streamLabelKey(label) === "audio-src"
}

function rawStreamLabel(node) {
  if (!node) return ""
  var p = nodeProps(node)
  return p["application.name"]
    || node.description
    || p["media.name"]
    || p["node.name"]
    || node.name
}

function mprisPlayerLabel(player) {
  if (!player) return ""
  return friendlyStreamLabel(player.identity || player.desktopEntry || "")
}

function mprisPlayerIsProxy(player) {
  var dbusName = String(player && player.dbusName || "").toLowerCase()
  var desktopEntry = String(player && player.desktopEntry || "").toLowerCase()
  return dbusName.indexOf("playerctld") !== -1 || desktopEntry === "playerctld"
}

function streamRepresentsMprisPlayer(streamLabel, playerLabel) {
  var streamKey = streamLabelKey(friendlyStreamLabel(streamLabel))
  var playerKey = streamLabelKey(playerLabel)
  if (!streamKey || !playerKey) return false
  return streamKey === playerKey
    || streamKey.indexOf(playerKey) !== -1
    || playerKey.indexOf(streamKey) !== -1
}

// Quickshell lists (Mpris.players.values, Pipewire.nodes.values) are
// sequence wrappers, not Arrays: Array.isArray is false for them.
function listOf(value) {
  return value !== null && typeof value === "object" && typeof value.length === "number" ? value : []
}

function mprisLabelsFor(players, predicate) {
  var values = listOf(players)
  var playingCandidates = []
  var candidates = []
  var playingProxyCandidates = []
  var proxyCandidates = []

  for (var i = 0; i < values.length; i++) {
    var player = values[i]
    if (!player) continue
    if (!player.isPlaying && !player.canPlay) continue

    var playerLabel = mprisPlayerLabel(player)
    if (!playerLabel || !predicate(playerLabel)) continue

    if (mprisPlayerIsProxy(player)) {
      if (player.isPlaying) playingProxyCandidates.push(playerLabel)
      proxyCandidates.push(playerLabel)
    } else {
      if (player.isPlaying) playingCandidates.push(playerLabel)
      candidates.push(playerLabel)
    }
  }

  if (playingCandidates.length === 1) return playingCandidates[0]
  if (playingCandidates.length === 0 && playingProxyCandidates.length === 1) return playingProxyCandidates[0]
  if (candidates.length === 1) return candidates[0]
  if (candidates.length === 0 && proxyCandidates.length === 1) return proxyCandidates[0]
  return ""
}

function matchingMprisStreamLabel(label, players) {
  if (streamLabelIsGeneric(label)) return ""
  return mprisLabelsFor(players, function(playerLabel) {
    return streamRepresentsMprisPlayer(label, playerLabel)
  })
}

function unmatchedMprisStreamLabel(label, players, streams) {
  if (!streamLabelIsGeneric(label)) return ""

  return mprisLabelsFor(players, function(playerLabel) {
    var values = listOf(streams)
    for (var i = 0; i < values.length; i++) {
      var stream = values[i]
      var streamLabel = rawStreamLabel(stream)
      if (!streamLabelIsGeneric(streamLabel) && streamRepresentsMprisPlayer(streamLabel, playerLabel))
        return false
    }
    return true
  })
}

function streamLabel(node, players, streams) {
  if (!node) return "Stream"
  var label = rawStreamLabel(node)
  return friendlyStreamLabel(matchingMprisStreamLabel(label, players)
    || unmatchedMprisStreamLabel(label, players, streams)
    || label) || "Stream"
}

// A stream's application.icon-name comes from the client: it may only name
// an icon in the theme. A path or URL could point Qt's shared image loader at
// a FIFO or other special file, so anything but a plain name is refused.
function isThemeIconName(value) {
  return typeof value === "string" && value.length <= 255 && /^[A-Za-z0-9_][A-Za-z0-9._+-]*$/.test(value)
}

if (typeof module !== "undefined") {
  module.exports = {
    isPlaybackStream: isPlaybackStream,
    isAudioSource: isAudioSource,
    nodeRow: nodeRow,
    rowSnapshot: rowSnapshot,
    nodeFor: nodeFor,
    isUntypedSource: isUntypedSource,
    availableDevices: availableDevices,
    microphonePeakArgs: microphonePeakArgs,
    inputDefaultCommand: inputDefaultCommand,
    parseSinkAvailability: parseSinkAvailability,
    parseFirewallHelp: parseFirewallHelp,
    firewallForgetResult: firewallForgetResult,
    friendlyDeviceLabel: friendlyDeviceLabel,
    nodeProps: nodeProps,
    normalizedBluetoothAddress: normalizedBluetoothAddress,
    bluetoothSinkMatchesDevice: bluetoothSinkMatchesDevice,
    bluetoothDeviceForSink: bluetoothDeviceForSink,
    bluetoothDeviceIsHeadset: bluetoothDeviceIsHeadset,
    nodeLabel: nodeLabel,
    isAirplaySink: isAirplaySink,
    airplayPeerForSink: airplayPeerForSink,
    uniqueAirplaySinks: uniqueAirplaySinks,
    cleanAirplayLabel: cleanAirplayLabel,
    airplayRoomLabel: airplayRoomLabel,
    portLabel: portLabel,
    outputGlyph: outputGlyph,
    isHeadphones: isHeadphones,
    friendlyStreamLabel: friendlyStreamLabel,
    streamLabelKey: streamLabelKey,
    streamLabelIsGeneric: streamLabelIsGeneric,
    rawStreamLabel: rawStreamLabel,
    mprisPlayerLabel: mprisPlayerLabel,
    mprisPlayerIsProxy: mprisPlayerIsProxy,
    streamRepresentsMprisPlayer: streamRepresentsMprisPlayer,
    mprisLabelsFor: mprisLabelsFor,
    matchingMprisStreamLabel: matchingMprisStreamLabel,
    unmatchedMprisStreamLabel: unmatchedMprisStreamLabel,
    streamLabel: streamLabel,
    isThemeIconName: isThemeIconName
  }
}
