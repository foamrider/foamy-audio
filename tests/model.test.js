const test = require("node:test")
const assert = require("node:assert/strict")
const Model = require("../Model.js")

test("device labels: Game and Chat stay apart, the nickname wins, built-in names are cleaned", () => {
  assert.equal(Model.nodeLabel({
    description: "Astro A50 Game",
    nickname: "USB Audio #1"
  }), "Astro A50 Game")

  assert.equal(Model.nodeLabel({
    description: "Astro A50 Chat",
    nickname: "Astro A50"
  }), "Astro A50 Chat")

  assert.equal(Model.nodeLabel({
    description: "Creative Stage SE Analog Stereo",
    nickname: "Creative Stage SE"
  }), "Creative Stage SE")

  // Built-in prefixes and Output/Input suffixes go; no node at all is "Unknown".
  assert.equal(Model.nodeLabel({ description: "Built-in Audio Analog Stereo" }), "Analog Stereo")
  assert.equal(Model.nodeLabel({ description: "sof-soundwire Speaker Output" }), "Speaker")
  assert.equal(Model.nodeLabel({ name: "alsa_input.pci-0000 Input" }), "alsa_input.pci-0000")
  assert.equal(Model.nodeLabel(null), "Unknown")
})

test("headphones: description suffix, properties, BlueZ device; a Bluetooth speaker stays a speaker", () => {
  const gamingHeadset = {
    ready: true,
    properties: {
      "device.product.name": "Astro A50",
      "device.profile-set": "usb-gaming-headset.conf"
    }
  }

  assert.equal(Model.isHeadphones(gamingHeadset), true)

  const liveGamingSink = {
    description: "Astro A50 Gaming",
    nickname: "USB Audio #1"
  }

  assert.equal(Model.isHeadphones(liveGamingSink), true)

  const trackedGamingSink = {
    ready: true,
    description: "USB Audio #1",
    properties: {
      "node.description": "Astro A50 Game"
    }
  }

  assert.equal(Model.isHeadphones(trackedGamingSink), true)

  // Gaming headsets can expose a generic speaker port on both routes.
  for (const sink of [gamingHeadset, liveGamingSink, trackedGamingSink])
    assert.equal(Model.isHeadphones(sink, [], { headphones: false }), true)

  const jabraSink = {
    name: "bluez_output.02_00_00_00_00_01.1",
    description: "Jabra Evolve3 85",
    nickname: "Jabra Evolve3 85"
  }
  const jabraDevice = {
    address: "02:00:00:00:00:01",
    deviceName: "Jabra Evolve3 85",
    icon: "audio-headset"
  }

  assert.equal(Model.bluetoothSinkMatchesDevice(jabraSink, jabraDevice), true)
  assert.equal(Model.isHeadphones(jabraSink, [jabraDevice]), true)
  assert.equal(Model.isHeadphones({ description: jabraDevice.deviceName }, [jabraDevice], { headphones: false }), true)

  const bluetoothSpeaker = {
    address: "11:22:33:44:55:66",
    deviceName: "Living Room Speaker",
    icon: "audio-speakers"
  }
  const bluetoothSpeakerSink = {
    name: "bluez_output.11_22_33_44_55_66.1",
    description: "Living Room Speaker"
  }

  assert.equal(Model.isHeadphones(bluetoothSpeakerSink, [bluetoothSpeaker]), false)
  assert.equal(Model.bluetoothDeviceForSink(bluetoothSpeakerSink, [bluetoothSpeaker]), bluetoothSpeaker)
})

test("active output ports change labels and icons without replacing gaming or Bluetooth roles", () => {
  const node = { description: "Built-in Audio Analog Stereo" }
  const headphones = { headphones: true, label: "Headphones" }
  const line = { headphones: false, label: "Line Out" }
  const paired = [{ deviceName: "Studio", icon: "audio-headset" }]
  const wired = { name: "alsa_output.pci", description: "Studio Display" }
  assert.equal(Model.isHeadphones(wired, paired, line), false)
  assert.equal(Model.isHeadphones({ ...wired, description: "Gaming Speakers" }, [], line), false)
  assert.equal(Model.isHeadphones(node, [], headphones), true)
  assert.equal(Model.isHeadphones({ description: "Headphones" }, [], line), false)
  assert.equal(Model.isHeadphones({ description: "Astro A50 Chat" }, [], line), true)
  assert.equal(Model.isHeadphones({ name: "bluez_output.headset" }, [], line), true)
  assert.equal(Model.isHeadphones({ description: "Headphones" }, [], {}), true)
  assert.equal(Model.portLabel("Analog Stereo", line), "Analog Stereo · Line Out")
  assert.equal(Model.portLabel("USB Headphones", headphones), "USB Headphones")
  assert.equal(Model.portLabel("Audio", { label: "junk\nport" }), "Audio")
  assert.equal(Model.portLabel("Audio", { label: "x".repeat(129) }), "Audio")
})

test("the volume icon distinguishes silent headphones from a quiet or muted output", () => {
  assert.equal(Model.outputGlyph(0, false, true), "\ueee8")
  assert.equal(Model.outputGlyph(0.01, false, true), "\u{F02CB}")
  assert.equal(Model.outputGlyph(0.5, true, true), "\ueee8")
  assert.equal(Model.outputGlyph(0.5, false, false), "\uf027")
})

test("AirPlay sinks: raop nodes are detected and named by room", () => {
  const sonosBeam = {
    ready: true,
    name: "raop_sink.020000000002@Stue",
    description: "Stue",
    properties: {
      "device.api": "raop",
      "raop.name": "020000000002@Stue",
      "raop.hostname": "Sonos-020000000002.local",
      "device.model": "Beam"
    }
  }

  assert.equal(Model.isAirplaySink(sonosBeam), true)
  assert.equal(Model.airplayRoomLabel(sonosBeam), "Stue")

  assert.equal(Model.isAirplaySink({
    ready: true,
    name: "alsa_output.usb-Creative",
    properties: { "device.api": "alsa" }
  }), false)

  assert.equal(Model.cleanAirplayLabel("020000000003@Stua.local"), "Stua")
})

test('AirPlay matching does not confuse an IP prefix with another receiver', () => {
  const peers = [
    {name:'Living room',hostname:'Living.local',address:'192.0.2.24',port:7000},
    {name:'Kitchen',hostname:'Kitchen.local',address:'192.0.2.249',port:7000}
  ]
  const kitchen = {name:'raop_sink.Kitchen.local.192.0.2.249.7000'}
  assert.equal(Model.airplayPeerForSink(kitchen, peers), peers[1])
  assert.equal(Model.airplayPeerForSink({name:'raop_sink.Unknown.local.192.0.2.240.7000'}, peers), null)
  assert.deepEqual(Model.uniqueAirplaySinks([kitchen, {...kitchen}, {name:'foamy_airplay_group_123'}],peers,kitchen), [kitchen])
})

test("repeater rows hold primitives and resolve to the live node", () => {
  const live = [{ id: 4, name: "alsa_output.a" }, { id: 7, name: "raop_sink.b" }]
  const rows = Model.rowSnapshot([live[1], null, { name: "no id" }])
  assert.deepEqual(rows, [{ id: 7, name: "raop_sink.b" }])
  assert.equal(Model.nodeFor(rows[0], live), live[1])
  // A recycled id under another name is not the same node.
  assert.equal(Model.nodeFor(rows[0], [{ id: 7, name: "other" }]), null)
  assert.equal(Model.nodeFor(null, live), null)
})

test("untyped sources", () => {
  const availability = { "easyeffects_source": true }
  assert.equal(Model.isUntypedSource({ name: "easyeffects_source", audio: null, isSink: false, isStream: false }, availability), true)
  assert.equal(Model.isUntypedSource({ name: "easyeffects_source", audio: {}, isSink: false, isStream: false }, availability), false)
  assert.equal(Model.isUntypedSource({ name: "easyeffects_source", isSink: true }, availability), false)
  assert.equal(Model.isUntypedSource({ name: "other", isSink: false, isStream: false }, availability), false)
})

test("unplugged microphones stay out of the list; the current one, unknown names and an empty snapshot stay", () => {
  const builtin = { name: "alsa_input.builtin" }
  const headset = { name: "alsa_input.headset" }
  const virtual = { name: "easyeffects_source" }
  const nameless = { name: "" }
  const all = [builtin, headset, virtual]
  // [label, candidates, snapshot, current device, expected list]
  for (const [label, candidates, snapshot, current, expected] of [
    ["unplugged headset hidden", all, { "alsa_input.builtin": true, "alsa_input.headset": false }, builtin, [builtin, virtual]],
    ["the current device stays, first, when unplugged", all, { "alsa_input.headset": false }, headset, [headset, builtin, virtual]],
    ["the current device outside the candidates comes first", [builtin, headset], { "alsa_input.headset": false }, virtual, [virtual, builtin]],
    ["a snapshot not loaded yet hides nothing", all, {}, null, all],
    ["names the snapshot does not list stay", all, { other: false }, null, all],
    ["plugged in again: shown again", all, { "alsa_input.headset": true }, null, all],
    ["a nameless node is never hidden", [nameless, headset], { "": false, "alsa_input.headset": false }, null, [nameless]],
    ["the cache, with nothing current: an unplugged device is not offered", [headset, builtin], { "alsa_input.headset": false }, null, [builtin]],
    ["the cache, every device unplugged: nothing offered", [headset], { "alsa_input.headset": false }, null, []],
  ])
    assert.deepEqual(Model.availableDevices(candidates, snapshot, current), expected, label)
})

test("app labels follow the matching media player (Arrays and Quickshell list wrappers)", () => {
  const sp = { identity: "Spotify", desktopEntry: "spotify", isPlaying: true, canPlay: true }
  const ff = { identity: "Mozilla Firefox", desktopEntry: "firefox", isPlaying: true, canPlay: true }
  const gen = { ready: true, properties: { "application.name": "audio-src" } }
  const fx = { ready: true, properties: { "application.name": "Firefox" } }
  // Mpris.players.values and Pipewire.nodes.values are sequence wrappers:
  // Array.isArray is false for them.
  const wrap = list => Object.assign({ length: list.length }, list)
  assert.equal(Model.streamLabel(gen, [sp], [gen]), "Spotify")
  assert.equal(Model.streamLabel(gen, wrap([sp, ff]), wrap([gen, fx])), "Spotify", "a generic stream takes the player no other stream claims")
  assert.equal(Model.streamLabel(fx, wrap([sp, ff]), wrap([gen, fx])), "Mozilla Firefox", "a named stream takes its own player")
  assert.equal(Model.streamLabel(gen, [sp, ff], [gen]), "audio-src", "two candidates: keep the raw label")
  assert.equal(Model.streamLabel(fx, [], [fx]), "Firefox")
  assert.equal(Model.streamLabel(null, [], []), "Stream")
  assert.equal(Model.streamLabel({}, [], []), "Stream")
})

test("the meter reaches pw-record with any node name, a leading dash too", () => {
  // The real helper (FoamyNative's bash launch) with a fake pw-record on a
  // PATH that holds nothing else, so no microphone is opened.
  const fs = require("node:fs")
  const os = require("node:os")
  const path = require("node:path")
  const { spawnSync } = require("node:child_process")
  const FoamyNative = require("../kit/node-loader.cjs").load("FoamyNative")
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "foamy-audio-meter-argv-"))
  try {
    const log = path.join(dir, "argv.json")
    fs.writeFileSync(path.join(dir, "pw-record"),
      "#!/bin/bash\nprintf '%s\\0' \"$@\" > " + JSON.stringify(log) + "\nexit 1\n", { mode: 0o755 })
    for (const [name, passive] of [["--help", false], ["-mic", true], ["alsa_input.usb mic", false]]) {
      fs.rmSync(log, { force: true })
      const argv = FoamyNative.command(path.join(__dirname, ".."), "foamy-audio-helper",
        Model.microphonePeakArgs(name, "MONO", passive))
      const result = spawnSync("/bin/bash", argv.slice(1), { env: { PATH: dir }, encoding: "utf8", timeout: 10000 })
      assert.equal(result.status, 1, name + ": " + result.stderr)
      const seen = fs.readFileSync(log, "utf8").split("\0").slice(0, -1)
      assert.equal(seen[seen.indexOf("--target") + 1], name)
      assert.equal(seen.some(arg => arg.includes("node.passive=true")), passive, name)
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test("a hung input switch ends at its deadline", () => {
  // A fake omarchy-audio-input-set-default that ignores SIGTERM and never
  // returns, like the host script stuck on a wedged pipewire-pulse. The
  // production deadline is bounded here and the same argv runs with a short
  // one, so the test proves the SIGTERM, then SIGKILL chain in about 1.5 s.
  const fs = require("node:fs")
  const os = require("node:os")
  const path = require("node:path")
  const { spawnSync } = require("node:child_process")
  const argv = Model.inputDefaultCommand(57, "-usb mic")
  const deadline = argv.findIndex(arg => /^\d+(\.\d+)?s$/.test(arg))
  assert.ok(deadline > 0, "the switch runs under a deadline: " + JSON.stringify(argv))
  assert.ok(parseFloat(argv[deadline]) <= 15, "deadline at most 15 s: " + argv[deadline])
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "foamy-audio-input-switch-"))
  try {
    const log = path.join(dir, "argv")
    fs.writeFileSync(path.join(dir, "omarchy-audio-input-set-default"),
      "#!/bin/bash\nprintf '%s\\0' \"$@\" > " + JSON.stringify(log) + "\ntrap '' TERM\nexec sleep 60\n", { mode: 0o755 })
    const short = argv.slice()
    short[deadline] = "0.3s"
    const started = Date.now()
    const result = spawnSync(short[0], short.slice(1), { env: { PATH: dir + ":/usr/bin:/bin" }, encoding: "utf8", timeout: 10000, killSignal: "SIGKILL" })
    const elapsed = Date.now() - started
    assert.equal(result.error, undefined, "the switch ended on its own deadline")
    // timeout's SIGKILL goes to its whole process group, itself included.
    assert.equal(result.signal, "SIGKILL", "SIGKILL after the ignored SIGTERM")
    assert.ok(elapsed >= 1000 && elapsed < 8000, "ended after " + elapsed + " ms (the 1 s kill-after ran)")
    assert.deepEqual(fs.readFileSync(log, "utf8").split("\0").slice(0, -1), ["57", "-usb mic"])
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test("sink availability: one name and flag per line; a failed script hides nothing", () => {
  for (const [raw, expected] of [
    ["alsa_output.a\t1\nalsa_output.b\t0\n", { "alsa_output.a": true, "alsa_output.b": false }],
    ["\n \nno-tab-line\nname\t1\r\nother\t0\r\n", { name: true, other: false }],
    ["y\t0\textra\nz\t00\nw\tno\n", { y: false, z: true, w: true }],
    ["", {}],
    [null, {}],
    [undefined, {}],
  ])
    assert.deepEqual(Model.parseSinkAvailability(raw), expected, JSON.stringify(raw))
})

test("a stream's icon name is a theme name only, never a path or URL", () => {
  for (const name of ["firefox", "org.gnome.Rhythmbox3", "spotify-client", "audio_x", "gtk+3"])
    assert.equal(Model.isThemeIconName(name), true, name)
  for (const value of [
    "/tmp/fifo", "file:///tmp/fifo", "file:/tmp/fifo", "~/icon.png", "../../tmp/fifo", "icons/x", "a\\b",
    "https://example.invalid/icon.png", "image://icon/x", ".hidden", "-x", "", " firefox", "fire fox",
    "x\n", "a".repeat(256), null, undefined, 42, ["firefox"],
  ])
    assert.equal(Model.isThemeIconName(value), false, JSON.stringify(value))
  assert.equal(Model.isThemeIconName("a".repeat(255)), true, "the longest name")
})

test("firewall help: a reply is taken only when every command has the documented form", () => {
  const rule = (scope, comment) => `allow in on ${scope.interface} proto udp from ${scope.network} to any port 6001:6002 comment '${comment}'`
  const plain = "Foamy Audio AirPlay"
  const tagged = "Foamy Audio AirPlay uid 1000"
  const lan = { interface: "wlan0", network: "192.0.2.0/24" }
  const v6 = { interface: "eth0", network: "2001:db8::/64" }
  const allow = (scope, comment) => Object.assign({ command: "sudo ufw " + rule(scope, comment || plain) }, scope)
  const remove = (scope, comment) => Object.assign({ command: "sudo ufw delete " + rule(scope, comment || plain) }, scope)
  const reply = (state, commands, record) => JSON.stringify({
    state, details: "", commands,
    record: Object.assign({ state: "none", path: "/state/firewall.json", details: "", revision: "", commands: [] }, record)
  })
  const rules = commands => ({ state: "rules", revision: "2a-00ff", commands })
  // An entry with other command text than its interface and network give.
  const text = (entry, command) => Object.assign({}, entry, { command })

  assert.deepEqual(Model.parseFirewallHelp(reply("ok", [allow(lan)], rules([remove(v6, tagged)]))), {
    state: "ok", commands: [allow(lan).command], recordState: "rules", recordCommands: [remove(v6, tagged).command],
    recordRevision: "2a-00ff", recordPath: "/state/firewall.json", recordRecoveryPath: "", details: ""
  })
  assert.deepEqual(Model.parseFirewallHelp(reply("nopeers", [], {})), {
    state: "nopeers", commands: [], recordState: "none", recordCommands: [],
    recordRevision: "", recordPath: "/state/firewall.json", recordRecoveryPath: "", details: ""
  })
  // Two recorded rules for one scope: the first one's comment.
  assert.deepEqual(Model.parseFirewallHelp(reply("ok", [allow(lan)], rules([remove(lan), remove(lan, tagged)]))).commands, [allow(lan).command])
  // The allow command for a scope the record holds carries that rule's comment.
  assert.deepEqual(Model.parseFirewallHelp(reply("ok", [allow(lan, tagged), allow(v6)], rules([remove(lan, tagged)]))).commands,
    [allow(lan, tagged).command, allow(v6).command])
  // Both ends of each family's prefixes and the forms of an IPv6 address.
  for (const network of ["192.0.2.39/32", "10.0.0.0/8", "128.0.0.0/1", "255.255.255.255/32", "2001:db8::7/128", "::ffff:192.0.2.0/120", "8000::/1", "::1/128", "1:2:3:4:5:6:7::/112", "1:2:3:4:5:6:7:8/128", "64:ff9b::192.0.2.0/120"]) {
    const scope = { interface: "wlan0", network }
    assert.deepEqual(Model.parseFirewallHelp(reply("ok", [allow(scope)], {})).commands, [allow(scope).command], network)
  }
  // Both details reach the log line; a path's control characters do not reach the text.
  const invalid = Model.parseFirewallHelp(JSON.stringify({
    state: "error", details: "no route", commands: [],
    record: { state: "invalid", path: "/state/fire\nwall.json", details: "not a record", revision: "", commands: [] }
  }))
  assert.equal(invalid.state + "/" + invalid.recordState, "error/invalid")
  assert.equal(invalid.details, "no route; not a record")
  assert.equal(invalid.recordPath, "/state/fire wall.json")
  // An old record may hold a rule for every address: its delete command shows.
  for (const network of ["0.0.0.0/0", "::/0"]) {
    const every = { interface: "wlan0", network }
    assert.deepEqual(Model.parseFirewallHelp(reply("nopeers", [], rules([remove(every)]))).recordCommands, [remove(every).command], network)
  }
  // The path is kept up to 4096 characters and the details up to 2000.
  const sized = (path, details) => Model.parseFirewallHelp(JSON.stringify({
    state: "error", details, commands: [],
    record: { state: "invalid", path, details: "", revision: "", commands: [] }
  }))
  assert.equal(sized("/" + "p".repeat(4095), "").recordPath.length, 4096)
  assert.equal(sized("/" + "p".repeat(4096), "").recordPath, "")
  assert.equal(sized("", "d".repeat(2000)).details, "d".repeat(2000))
  assert.equal(sized("", "d".repeat(2001)).details, "d".repeat(2000))
  // An invalid record leaves the speakers' command usable.
  assert.deepEqual(Model.parseFirewallHelp(reply("ok", [allow(lan)], { state: "invalid" })).commands, [allow(lan).command])

  const good = allow(lan).command
  const rejected = [
    ["not JSON", "oops"],
    ["empty", ""],
    ["null", "null"],
    ["no record", JSON.stringify({ state: "nopeers", commands: [] })],
    ["unknown state", reply("open", [], {})],
    ["unknown record state", reply("ok", [allow(lan)], { state: "wide" })],
    ["ok without a command", reply("ok", [], {})],
    ["nopeers with a command", reply("nopeers", [allow(lan)], {})],
    ["rules without a command", reply("ok", [allow(lan)], { state: "rules", revision: "2a-00ff" })],
    ["text before the command", reply("ok", [text(lan, "id; " + good)], {})],
    ["a line before the command", reply("ok", [text(lan, "\n" + good)], {})],
    ["a line end after the command", reply("ok", [text(lan, good + "\n")], {})],
    ["a second command on the line", reply("ok", [text(lan, good + "; id")], {})],
    ["a second line", reply("ok", [text(lan, good + "\nid")], {})],
    ["another command", reply("ok", [text(lan, "sudo ufw disable")], {})],
    ["a wider rule", reply("ok", [text(lan, "sudo ufw allow 6001:6002/udp comment 'Foamy Audio AirPlay'")], {})],
    ["a quote in the interface", reply("ok", [allow({ interface: "wl'an0", network: lan.network })], {})],
    ["a shell expansion as network", reply("ok", [allow({ interface: "wlan0", network: "$(id)/24" })], {})],
    ["another comment", reply("ok", [text(lan, good + " && id")], {})],
    ["a command that is not text", reply("ok", [text(lan, 42)], {})],
    ["an entry that is null", reply("ok", [null], {})],
    ["commands not a list", JSON.stringify({ state: "ok", commands: "x", record: { state: "none", commands: [] } })],
    ["too many commands", reply("ok", Array.from({ length: 257 }, () => allow(lan)), {})],
    ["too many recorded rules", reply("ok", [allow(lan)], rules(Array.from({ length: 257 }, () => remove(lan))))],
    // Each list holds its own kind of command only.
    ["a delete command among the allow commands", reply("ok", [remove(lan)], {})],
    ["an allow command among the recorded rules", reply("ok", [allow(lan)], rules([allow(v6)]))],
    // A prefix the address family does not have.
    ["an IPv4 prefix above 32", reply("ok", [allow({ interface: "wlan0", network: "192.0.2.0/33" })], {})],
    ["an IPv6 prefix above 128", reply("ok", [allow({ interface: "eth0", network: "2001:db8::/129" })], {})],
    ["a prefix with a leading zero", reply("ok", [allow({ interface: "wlan0", network: "192.0.2.0/024" })], {})],
    ["a network that is no address", reply("ok", [allow({ interface: "wlan0", network: "12345/24" })], {})],
    // A suggestion for every address.
    ["an IPv4 allow for every address", reply("ok", [allow({ interface: "wlan0", network: "0.0.0.0/0" })], {})],
    ["an IPv6 allow for every address", reply("ok", [allow({ interface: "wlan0", network: "::/0" })], {})],
    // Addresses that are not well formed, in both lists.
    ...["999.999.999.999/24", "256.0.0.0/8", "1.2.3/24", "1.2.3.4.5/24", "01.2.3.4/24", "1.2.3.4:5/24", ":::/24", "1::2::3/64", "1::2::3:4:5:6:7:8/64",
      "1:2:3:4:5:6:7/64", "1:2:3:4:5:6:7:8:9/64", "1:2:3:4:5:6:7:8::/64", "12345::/64", "2001:DB8::/64", "::1.2.3/64", "1.2.3.4::/64", ":/64", "1:/64", "/24"].flatMap(network => {
      const scope = { interface: "wlan0", network }
      return [["an allow for " + network, reply("ok", [allow(scope)], {})], ["a recorded rule for " + network, reply("nopeers", [], rules([remove(scope)]))]]
    }),
    // The command is for another interface or network than its entry names.
    ["another interface than the entry's", reply("ok", [text({ interface: "eth0", network: lan.network }, good)], {})],
    ["another network than the entry's", reply("ok", [text({ interface: "wlan0", network: "192.0.2.0/25" }, good)], {})],
    ["an entry without interface and network", reply("ok", [{ command: good }], {})],
    ["text before a recorded rule's command", reply("nopeers", [], rules([text(lan, "id; " + remove(lan).command)]))],
    ["a line end after a recorded rule's command", reply("nopeers", [], rules([text(lan, remove(lan).command + "\n")]))],
    ["text after a recorded rule's command", reply("nopeers", [], rules([text(lan, remove(lan).command + "; id")]))],
    ["a recorded rule for another interface than its entry's", reply("nopeers", [], rules([text(v6, remove(lan).command)]))],
    // The allow command has the comment of the first recorded rule for its scope.
    ["a plain allow, the record has a tagged rule for the scope", reply("ok", [allow(lan)], rules([remove(lan, tagged)]))],
    ["a tagged allow, the first recorded rule for the scope is plain", reply("ok", [allow(lan, tagged)], rules([remove(lan), remove(lan, tagged)]))],
    ["a plain allow, the first recorded rule for the scope is tagged", reply("ok", [allow(lan)], rules([remove(lan, tagged), remove(lan)]))],
    // A tagged comment on an allow command needs that rule in the record.
    ["a tagged allow without a record", reply("ok", [allow(lan, tagged)], {})],
    ["a tagged allow, the record has another network", reply("ok", [allow(lan, tagged)], rules([remove(v6, tagged)]))],
    ["a tagged allow, the record has another interface", reply("ok", [allow(lan, tagged)], rules([remove({ interface: "eth0", network: lan.network }, tagged)]))],
    ["a tagged allow, the record has the plain comment", reply("ok", [allow(lan, tagged)], rules([remove(lan)]))],
    ["a tagged allow, the record has another user's comment", reply("ok", [allow(lan, tagged)], rules([remove(lan, "Foamy Audio AirPlay uid 1001")]))],
    // Forget names the record by its revision.
    ["rules without a revision", reply("nopeers", [], { state: "rules", commands: [remove(lan)] })],
    ["rules with a revision that is no revision", reply("nopeers", [], { state: "rules", revision: "1-a; id", commands: [remove(lan)] })],
    ["rules with a revision that is no text", reply("nopeers", [], { state: "rules", revision: 7, commands: [remove(lan)] })],
  ]
  for (const [label, raw] of rejected)
    assert.equal(Model.parseFirewallHelp(raw), null, label)

  for (const state of ["forgotten", "none", "changed"])
    assert.equal(Model.firewallForgetResult(JSON.stringify({ state, details: "" })), state)
  for (const raw of ["", "oops", "null", JSON.stringify({ state: "error", details: "x" }), JSON.stringify({ state: "busy", details: "x" }), JSON.stringify({ state: "ok" }), JSON.stringify({ state: ["forgotten"] })])
    assert.equal(Model.firewallForgetResult(raw), "", raw)
})
