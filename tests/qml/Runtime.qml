import QtQuick
import Quickshell
import qs.Commons
import qs.Ui
import "harness"
import "plugin" as Audio
import "plugin/kit"

// Foamy Audio under a real host shell, offscreen: three bar instances (as on
// three monitors), one leader, the host's platform helpers, the bar button
// and its one setting, the lazy popup body in its empty state (no audio
// server), the single keyboard cursor, unfolding a section below the fold,
// settings saving through the bar, Esc after the popup closed on Settings,
// translations and RTL mirroring.
ShellRoot {
  id: shell
  readonly property string host: Quickshell.env("FOAMY_HOST")
  readonly property string lang: Quickshell.env("FOAMY_LANG") || "en"
  property int checks: 0
  property int failures: 0

  function check(ok, label) {
    checks++
    if (!ok) {
      failures++
      console.log("FOAMY FAIL " + host + "/" + lang + " " + label)
    }
  }
  function eq(actual, expected, label) {
    check(actual === expected, label + ": got " + JSON.stringify(actual) + ", expected " + JSON.stringify(expected))
  }

  FloatingWindow {
    implicitWidth: 1920
    implicitHeight: 1080
    color: "black"
    ScreenSim {
      id: sim
    }
    Row {
      y: 4
      x: 1200
      spacing: 40
      Repeater {
        id: panels
        model: 3
        Audio.Panel {
          bar: mockBar
          moduleName: "foamy.audio"
          settings: ({
              id: "foamy.audio",
              showPercentage: true,
              extra: "kept"
            })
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

  Component.onCompleted: Qt.callLater(stepOne)

  // The host's textKey call via the kit.
  FoamyCursor {
    id: keys
  }
  function key(view, text) {
    keys.emitTextKey(view, text)
  }
  function findNamed(item, name) {
    if (!item)
      return null
    if (item.objectName === name)
      return item
    var kids = item.children || []
    for (var i = 0; i < kids.length; i++) {
      var hit = findNamed(kids[i], name)
      if (hit)
        return hit
    }
    return null
  }
  function findType(item, test) {
    if (!item)
      return null
    if (test(item))
      return item
    var kids = item.children || []
    for (var i = 0; i < kids.length; i++) {
      var hit = findType(kids[i], test)
      if (hit)
        return hit
    }
    return null
  }

  function leaders() {
    var count = 0
    for (var i = 0; i < 3; i++)
      if (panels.itemAt(i).statusObject().leader)
        count++
    return count
  }

  function stepOne() {
    eq(leaders(), 1, "one leader across three bar instances")
    // The host object the service drives a virtual default input through.
    var untyped = Audio.AudioService.untyped
    check(typeof untyped.setVolume === "function" && typeof untyped.setMuted === "function", "the host's UntypedInput offers setVolume and setMuted")
    check(untyped.active !== undefined && untyped.known !== undefined && untyped.volume !== undefined && untyped.muted !== undefined, "the host's UntypedInput offers active, known, volume and muted")
    check(Audio.AudioService.isShellLevelMeter({
      name: "quickshell-peak-monitor"
    }), "shell level meter filtered")
    eq(Audio.AudioService.platformHides({
      name: "alsa_output.speakers"
    }), false, "no platform hints here")
    // A second resolve while the startup run of omarchy-audio-output-sink is
    // still going (the fake takes 2 s): its answer is stale and must lose to
    // a rerun (checked at the end). If the startup run already ended, the
    // end check would pass without the rerun: fail here instead.
    Audio.AudioService.resolveVolumeSink()
    check(Audio.AudioService.volumeSinkStale, "fixture: the second resolve lands while the startup run is still going")
    var first = panels.itemAt(0)
    // No PipeWire offscreen: the bar shows the no-output glyph, never an empty button.
    eq(first.barGlyph(), "\ueee8", "bar glyph without an output")
    eq(first.popup.bodyItem, null, "popup body is lazy")
    // An app's icon name is text from the app: never a remote image.
    eq(first.appIconSource("https://example.invalid/icon.png"), "", "a stream's icon name never becomes a remote image")
    eq(String(first.appIconSource("/usr/share/icons/x.png")), "file:///usr/share/icons/x.png", "a desktop entry's absolute icon path becomes a file URL")
    // A stream's own icon name never opens a file: a client could name a FIFO.
    var unsafeIcons = ["/tmp/foamy-fifo", "file:///tmp/foamy-fifo", "../../tmp/foamy-fifo"]
    unsafeIcons.forEach(function (icon) {
      eq(String(first.streamIconSource({
        ready: true,
        name: "zz-foamy-no-such-app",
        properties: {
          "application.icon-name": icon
        }
      })), "", "a stream's icon name " + icon + " opens no file")
    })
    // The bar tooltip carries the output's own name: bounded like FoamyText.tooltip.
    var button = findType(first, function (item) {
      return item.tooltipText !== undefined && item.labelVisible !== undefined
    })
    check(button !== null, "bar button found")
    if (button)
      eq(button.tooltipText, FoamyI18n.t("Audio"), "bar tooltip without an output")
    var long = first.barTooltip("Speaker ".repeat(40) + "\n1\n2\n3\n4\n5\n6\n7")
    var lines = long.split("\n")
    eq(lines.length, 6, "a long output name keeps at most six tooltip lines")
    check(lines.every(function (line) {
      return line.length <= 100
    }), "tooltip lines stay within 100 characters: " + JSON.stringify(long))
    check(long.indexOf("…") > 0, "a cut tooltip shows the ellipsis")
    // The one setting: the percentage next to the glyph, never on a vertical bar.
    percent = findType(button, function (item) {
      return item.text === FoamyI18n.t("%1%", 0) && item.textFormat !== undefined
    })
    check(percent !== null, "bar percentage found")
    if (percent) {
      eq(percent.visible, true, "the bar shows the percentage")
      mockBar.position = "left"
      eq(percent.visible, false, "a vertical bar hides the percentage")
      mockBar.position = "top"
    }
    eq(Audio.AudioService.demanded, false, "no demand while closed")
    if (!button) {
      shell.finish()
      return
    }
    barButton = button
    button.pressed(Qt.LeftButton)
    wait.waitFor(function () {
      return first.popup.bodyItem !== null
    }, 10000, stepTwo, "body built on open")
  }
  property var barButton: null
  property var percent: null

  function top(flick, item) {
    return item.mapToItem(flick.contentItem, 0, 0).y
  }
  // The window x of the header button that has the cursor (its centre).
  function headerCursorX(view, band) {
    var item = view.cursorKey === "settings" ? band.settingsButton : findType(band, function (candidate) {
      return candidate.hasCursor === true && candidate.iconName !== undefined && candidate !== band.settingsButton
    })
    if (!item)
      return NaN
    return item.mapToItem(null, item.width / 2, 0).x
  }
  function sectionText(view, name, text) {
    return findType(view.sectionItem(name), function (item) {
      return item.text === text && item.visible && item.textFormat !== undefined
    })
  }
  // Rows of nodes that do not exist: the delegates take the "node is gone" path.
  function fakeRows(base, count) {
    var rows = []
    for (var i = 0; i < count; i++)
      rows.push({
        id: base + i,
        name: "fake.node." + (base + i)
      })
    return rows
  }

  function stepTwo() {
    var first = panels.itemAt(0)
    var view = first.popup.bodyItem
    check(view !== null, "body built on open")
    eq(Audio.AudioService.demanded, true, "open popup raises demand")
    if (!view) {
      shell.finish()
      return
    }
    // What the popup shows without an audio server: the empty state.
    var band = findType(view, function (item) {
      return item.title !== undefined && item.meta !== undefined && item.settingsHasCursor !== undefined
    })
    check(band !== null, "hero band found")
    var shown = {
      en: ["Audio", "No output devices"],
      no: ["Lyd", "Ingen utgangsenheter"],
      ar: ["Audio", "No output devices"]
    }[shell.lang]
    if (band) {
      eq(band.title, shown[0], "the band's title in this language")
      eq(band.meta, shown[1], "the band names the missing output in this language")
    }
    check(findType(view, function (item) {
      return item.text === "—" && item.textFormat !== undefined && item.visible
    }) !== null, "the volume numeral is a dash without an output")
    check(sectionText(view, "output", FoamyI18n.t("No output devices")) !== null, "Output says there are no output devices")
    check(sectionText(view, "input", FoamyI18n.t("No input devices")) !== null, "Input says there are no input devices")
    eq(view.cursorKey, "", "no cursor highlight on open")
    eq(keysLooks(view).length, 0, "nothing draws the keys' border on open")
    view.moveRequested(0, 1)
    eq(view.cursorKey, "volume", "first move lands on the volume slider")
    // Sliders (DESIGN.md "Sliders"): the cursor rings the header slider's
    // thumb; no filled row behind it.
    var slider = findType(view, function (item) {
      return item.hasCursor !== undefined && item.mini !== undefined
    })
    check(slider !== null, "header slider found")
    if (slider) {
      eq(slider.hasCursor, true, "the cursor on the volume rings the slider thumb")
      eq(slider.enabled, false, "the header slider is disabled without an output")
      eq(slider.mirrored, shell.lang === "ar", "the volume slider mirrors in RTL only")
      // Up to the band (its own surface is not a row behind the slider).
      for (var item = slider.parent; item && item !== band; item = item.parent)
        if (item.color !== undefined)
          check(!item.visible || item.color.a === 0, "nothing filled behind the header slider while the cursor is on volume: " + item)
    }
    view.moveRequested(0, -1)
    eq(view.cursorKey, "settings", "up from the slider reaches the header")
    // Real arrow keys through the host's key catcher, which already turns
    // them into reading order in a mirrored panel. Settings sits at the
    // trailing end: the right edge in LTR, the left edge in RTL.
    var ev = Qt.createQmlObject("import QtTest; TestEvent {}", view)
    var startX = headerCursorX(view, band)
    ev.keyClick(Qt.Key_Left, Qt.NoModifier, -1)
    var leftX = headerCursorX(view, band)
    eq(view.cursorKey, FoamyI18n.rightToLeft ? "settings" : "inputMute", "Left moves the header cursor left, or stays at the left edge")
    check(leftX <= startX, "the header cursor never moves right on Left: " + startX + " -> " + leftX)
    ev.keyClick(Qt.Key_Right, Qt.NoModifier, -1)
    var rightX = headerCursorX(view, band)
    eq(view.cursorKey, FoamyI18n.rightToLeft ? "inputMute" : "settings", "Right moves the header cursor right")
    check(rightX > leftX, "the header cursor moves right on Right: " + leftX + " -> " + rightX)
    ev.destroy()
    shell.key(view, "o")
    eq(view.outputExpanded, false, "o folds Output")
    // Enough inputs that Wireless starts below the fold.
    first.displayAudioSources = fakeRows(9000, 40)
    var flick = view.wheel.target
    wait.waitFor(function () {
      return flick.contentHeight > flick.height + 100
    }, 5000, stepTwoScroll, "fixture: the list overflows")
  }

  function stepTwoScroll() {
    var first = panels.itemAt(0)
    var view = first.popup.bodyItem
    var flick = view.wheel.target
    var wireless = view.sectionItem("wireless")
    eq(flick.contentY, 0, "fixture: list at the top")
    check(top(flick, wireless) + wireless.height > flick.contentY + flick.height, "fixture: Wireless starts below the fold")
    // Folded, the section is its header row.
    var header = wireless.height
    shell.key(view, "w")
    eq(view.wirelessExpanded, true, "w unfolds Wireless")
    // The whole unfolded section. It must be taller than its header, so a
    // poll before the section's layout cannot pass on the header row alone.
    wait.waitFor(function () {
      var y = shell.top(flick, wireless)
      return first.displayAudioSources.length === 40 && flick.contentY > 0 && wireless.height > header && y >= flick.contentY - 1 && y + wireless.height <= flick.contentY + flick.height + 1
    }, 5000, stepTwoSettings, "unfolding scrolls Wireless into view")
  }

  // Every item under `item` that passes `test`.
  function findAll(item, test, found) {
    found = found || []
    if (!item)
      return found
    if (test(item))
      found.push(item)
    var kids = item.children || []
    for (var i = 0; i < kids.length; i++)
      findAll(kids[i], test, found)
    return found
  }
  // An element draws the keys' cursor: a row's 1 px accent border, an
  // action's border (the pointer's cursor has neither).
  function keysLook(item) {
    if (item.borderSpec !== undefined)
      return item.hasCursor && item.borderTop >= FoamyStyle.borderWidth && Qt.colorEqual(item.borderSpec.color, item.accent)
    return item.border.width > 0
  }
  function keysLooks(view) {
    return findAll(view, function (item) {
      return item.visible && ((item.byKeys !== undefined && item.borderSpec !== undefined) || (item.cursorByKeys !== undefined && item.border !== undefined)) && shell.keysLook(item)
    })
  }
  // The keys' cursor shows where the keys are: a section and a row draw its
  // accent border; the pointer's cursor draws none. (Mute all, disabled
  // here without an audio server: tests/qml/MutedMic.qml.)
  function keysBorder(view) {
    var ev = Qt.createQmlObject("import QtTest; TestEvent {}", view)
    var surface = function () {
      return findType(view, function (item) {
        return item.byKeys !== undefined && item.borderSpec !== undefined && item.hasCursor === true
      })
    }
    // The pointer off the list, so rows scrolling under it don't take the
    // cursor (the band's title row has no stop).
    ev.mouseMove(view, view.width / 2, 2, -1, Qt.NoButton, Qt.NoModifier)
    // From the header (where the earlier ←/→ left it in this language).
    for (var i = 0; i < 5 && view.cursorKey !== "section:input"; i++)
      ev.keyClick(Qt.Key_Down, Qt.NoModifier, -1)
    eq(view.cursorKey, "section:input", "fixture: ↓ from the header reaches Input (Output folded)")
    var section = surface()
    check(section !== null && section.byKeys && keysLook(section), "↓: the Input section draws the keys' border")
    ev.keyClick(Qt.Key_Down, Qt.NoModifier, -1)
    eq(view.cursorKey, "source:0", "fixture: ↓ reaches the first input")
    var row = surface()
    check(row !== null && row.key === "source:0" && row.byKeys && keysLook(row), "↓: the input row draws the keys' border")
    eq(keysLooks(view).length, 1, "one element draws the keys' border")
    // The pointer onto the next row: its cursor, and no keys' border anywhere.
    var next = findType(view, function (item) {
      return item.key === "source:1" && item.byKeys !== undefined
    })
    check(next !== null, "fixture: the second input row")
    if (next) {
      ev.mouseMove(next, next.width / 2, next.height / 2, -1, Qt.NoButton, Qt.NoModifier)
      eq(view.cursorKey, "source:1", "the pointer moves the cursor to the second input")
      eq(keysLooks(view).length, 0, "after the pointer moved, nothing draws the keys' border")
      inlineVolumeClicks(ev, next)
    }
    // The pointer back off the list, so later steps keep their cursor when
    // the list moves.
    ev.mouseMove(view, view.width / 2, 2, -1, Qt.NoButton, Qt.NoModifier)
    ev.destroy()
  }

  // Clicking anywhere inside a revealed inline DeviceVolume (the slider, the
  // percentage label, the gap between them, or when volume is unavailable)
  // must never fall through to AudioRow.activated().
  function inlineVolumeClicks(ev, row) {
    var vol = findType(row, function (item) {
      return item.revealed !== undefined && item.available !== undefined
    })
    var slider = findType(vol, function (item) {
      return item.mini === true
    })
    var rowPercent = findType(vol, function (item) {
      return item.textFormat !== undefined
    })
    var rowLabel = findType(row, function (item) {
      return item.elide === Text.ElideRight
    })
    check(vol !== null && slider !== null && rowPercent !== null && rowLabel !== null, "fixture: inline volume parts found")
    if (!vol || !slider || !rowPercent || !rowLabel)
      return
    var activations = 0
    var moved = []
    row.activated.connect(function () {
      activations++
    })
    row.volumeMoved.connect(function (value) {
      moved.push(value)
    })
    eq(vol.revealed, true, "fixture: hovered row reveals DeviceVolume")
    eq(row.volumeAvailable, false, "fixture: fake row starts without volume")
    ev.mouseClick(slider, slider.width / 2, slider.height / 2, Qt.LeftButton, Qt.NoModifier, -1)
    eq(activations, 0, "clicking an unavailable inline slider does not activate the row")
    ev.mouseClick(rowPercent, rowPercent.width / 2, rowPercent.height / 2, Qt.LeftButton, Qt.NoModifier, -1)
    eq(activations, 0, "clicking an unavailable inline percentage does not activate the row")
    row.volumeAvailable = true
    row.volume = 0.5
    eq(slider.enabled, true, "fixture: available revealed inline slider is enabled")
    ev.mouseClick(slider, slider.width * 0.8, slider.height / 2, Qt.LeftButton, Qt.NoModifier, -1)
    eq(moved.length, 1, "clicking the inline slider moves the row volume")
    eq(activations, 0, "clicking the inline slider does not activate the row")
    ev.mouseClick(rowPercent, rowPercent.width / 2, rowPercent.height / 2, Qt.LeftButton, Qt.NoModifier, -1)
    eq(activations, 0, "clicking the inline percentage label does not activate the row")
    var gapX = slider.x < rowPercent.x ? slider.x + slider.width + FoamyStyle.gap / 2 : rowPercent.x + rowPercent.width + FoamyStyle.gap / 2
    ev.mouseClick(vol, gapX, vol.height / 2, Qt.LeftButton, Qt.NoModifier, -1)
    eq(activations, 0, "clicking the inline volume gap does not activate the row")
    ev.mouseClick(rowLabel, 4, rowLabel.height / 2, Qt.LeftButton, Qt.NoModifier, -1)
    eq(activations, 1, "clicking the row label activates the row")
  }

  function stepTwoSettings() {
    var first = panels.itemAt(0)
    var view = first.popup.bodyItem
    shell.keysBorder(view)
    eq(view.LayoutMirroring.enabled, shell.lang === "ar", "popup body mirrors in RTL only")
    keys.emitTextKey(view, "s", Qt.AltModifier)
    eq(first.editingSettings, false, "Alt+S does not open Settings")
    keys.emitTextKey(view, "o", Qt.AltModifier)
    eq(view.outputExpanded, false, "Alt+O does not toggle Output")
    shell.key(view, "s")
    eq(first.editingSettings, true, "s opens Settings")
    eq(view.blocked, true, "settings page owns the keys")
    // Firewall actions are form buttons: Verify, Apply (primary), Remove (destructive).
    var verify = findNamed(view, "audioFirewallVerify")
    var apply = findNamed(view, "audioFirewallApply")
    var remove = findNamed(view, "audioFirewallRemove")
    check(verify !== null && apply !== null && remove !== null, "firewall buttons exist")
    if (verify && apply && remove) {
      eq(verify.kind + "/" + apply.kind + "/" + remove.kind, "secondary/primary/destructive", "firewall button kinds")
      eq(verify.focusable && apply.focusable && remove.focusable, true, "firewall buttons join the Tab chain")
      eq(apply.enabled, false, "Apply waits for speakers")
    }
    first.save("showPercentage", false)
    eq(mockBar.saved.length, 1, "setting saved inline")
    if (mockBar.saved.length === 1) {
      eq(mockBar.saved[0].id, "foamy.audio", "saved to the widget's own entry")
      eq(mockBar.saved[0].settings.showPercentage, false, "saved value")
      eq(mockBar.saved[0].settings.extra, "kept", "unknown keys kept")
    }
    if (percent)
      eq(percent.visible, false, "the saved setting hides the bar percentage at once")
    first.closeSettings()
    eq(view.blocked, false, "back from Settings")
    // Rows in every list right before the close: a closed popup holds none.
    first.displayAudioSources = fakeRows(9000, 40)
    first.displayAudioSinks = fakeRows(9100, 1)
    first.displayAudioStreams = fakeRows(9200, 1)
    first.displayWirelessAudioSinks = fakeRows(9300, 1)
    eq([first.displayAudioSources.length, first.displayAudioSinks.length, first.displayAudioStreams.length, first.displayWirelessAudioSinks.length].join(","), "40,1,1,1", "fixture: rows present while open")
    barButton.pressed(Qt.LeftButton)
    eq(first.opened, false, "the bar button closes the popup")
    eq(Audio.AudioService.demanded, false, "closing releases demand")
    wait.waitFor(function () {
      return !Audio.AudioService.wanted
    }, 10000, stepThree, "discovery released after the delay")
  }

  function stepThree() {
    var first = panels.itemAt(0)
    eq([first.displayAudioSources.length, first.displayAudioSinks.length, first.displayAudioStreams.length, first.displayWirelessAudioSinks.length].join(","), "0,0,0,0", "rows dropped while closed")
    wait.waitFor(function () {
      return !Audio.AudioService.airplayScanning
    }, 30000, airplaySettled, "discovery settles")
  }

  // tests/runtime.py puts fakes in front of pactl and the other audio tools:
  // the discovery the popup started must have failed on the fake (the last
  // line of its stderr), never on a real pactl reaching a server.
  function airplaySettled() {
    eq(Audio.AudioService.airplayScanState, "error", "discovery failed without an audio server")
    eq(Audio.AudioService.airplayError, Quickshell.env("FOAMY_FAKE_ERROR"), "discovery ran the fake pactl")
    shell.floodMeter()
  }

  // The microphone meter's helper runs as long as the popup is open: a helper
  // (or pw-record) that floods stderr must not grow the shell. Its Process
  // gets a 32 MiB stderr writer; only the first stderrLimit characters stay.
  property var meter: null
  property var meterProc: null
  function floodMeter() {
    meter = findType(panels.itemAt(0), function (item) {
      return item.stderrLimit !== undefined && item.fallbackPeak !== undefined
    })
    check(meter !== null, "microphone meter found")
    var kids = meter ? meter.resources : []
    for (var i = 0; i < kids.length; i++)
      if (kids[i] && kids[i].command !== undefined && kids[i].running !== undefined)
        meterProc = kids[i]
    check(meterProc !== null, "meter process found")
    if (!meter || !meterProc) {
      shell.volumeSink()
      return
    }
    eq(meterProc.running, false, "meter idle while closed")
    meterProc.command = ["bash", "-c", "head -c 33554432 /dev/zero | tr '\\0' x >&2; exit 3"]
    meterProc.running = true
    wait.waitFor(function () {
      return !shell.meterProc.running
    }, 30000, flooded, "flooding helper drained and exited")
  }
  function flooded() {
    eq(shell.meter.stderrHead.length, shell.meter.stderrLimit, "meter keeps only the head of a stderr flood")
    eq(shell.meter.stderrHead.replace(/x/g, ""), "", "kept head is the helper's output")
    eq(shell.meter.failure, "", "a closed meter reports no failure")
    shell.closeOnSettings()
  }

  // The popup closes while Settings shows. Opened again, it shows the list,
  // and the list has the keys: a real Esc closes the popup instead of
  // reaching the hidden settings page.
  function closeOnSettings() {
    var first = panels.itemAt(0)
    barButton.pressed(Qt.LeftButton)
    first.openSettings()
    var page = findType(first.popup.bodyItem, function (item) {
      return item.foamyKeyHome === item && item.retryable !== undefined
    })
    check(page !== null, "settings page found")
    if (!page) {
      shell.volumeSink()
      return
    }
    // The page takes the keys just after it shows.
    wait.waitFor(function () {
      return page.activeFocus
    }, 5000, function () {
      barButton.pressed(Qt.LeftButton)
      eq(first.opened, false, "the bar button closes the popup on Settings")
      eq(first.editingSettings, false, "closing the popup leaves Settings")
      wait.waitFor(function () {
        return !first.popup.visible
      }, 5000, reopenAfterSettings, "the closed popup hides")
    }, "fixture: the settings page has the keys")
  }
  function reopenAfterSettings() {
    var first = panels.itemAt(0)
    var view = first.popup.bodyItem
    barButton.pressed(Qt.LeftButton)
    eq(first.opened, true, "the bar button opens the popup again")
    eq(first.editingSettings, false, "opened again on the list")
    wait.waitFor(function () {
      return view.activeFocus
    }, 5000, function () {
      var ev = Qt.createQmlObject("import QtTest; TestEvent {}", view)
      ev.keyClick(Qt.Key_Escape, Qt.NoModifier, -1)
      ev.destroy()
      eq(first.opened, false, "Esc closes the popup opened again after Settings")
      shell.firewallFailedStart()
    }, "opened again, the list has the keys")
  }

  // Firewall state and process live once on AudioService across all monitor
  // panels, and a command that fails to start settles through onRunningChanged.
  function firewallFailedStart() {
    var proc = Audio.AudioService.firewallProcess
    check(proc !== null && proc !== undefined, "firewall process lives on AudioService singleton")
    if (!proc) {
      shell.volumeSink()
      return
    }
    Audio.AudioService.firewallState = ""
    Audio.AudioService.firewallMessage = ""
    proc.pending = true
    proc.command = ["/nonexistent/foamy-audio-ufw-helper"]
    proc.running = true
    wait.waitFor(function () {
      return !Audio.AudioService.firewallBusy && panels.itemAt(0).firewallState !== ""
    }, 5000, function (ok) {
      if (ok) {
        eq(panels.itemAt(0).firewallState, "error", "failed firewall start settles to error")
        eq(panels.itemAt(1).firewallState, "error", "second monitor panel shares firewallState")
        eq(panels.itemAt(2).statusObject().firewall, "error", "third monitor panel status shares firewallState")
      }
      shell.volumeSink()
    }, "failed firewall start settles")
  }

  // tests/runtime.py compares the name with the number of runs the fake
  // omarchy-audio-output-sink counted: the last run's answer must win.
  function volumeSink() {
    wait.waitFor(function () {
      return Audio.AudioService.volumeSinkName !== ""
    }, 10000, function () {
      console.log("FOAMY VOLUME SINK " + Audio.AudioService.volumeSinkName)
      shell.finish()
    }, "a volume sink resolved")
  }

  // tests/runtime.py calls the IPC handler after FOAMY READY, then stops qs.
  function finish() {
    console.log("FOAMY RESULT " + host + "/" + lang + " " + checks + " checks, " + failures + " failures (a wait that timed out is reported on its own line)")
    console.log("FOAMY DONE")
    console.log("FOAMY READY")
  }
}
