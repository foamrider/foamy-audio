import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "harness"
import "plugin" as Audio
import "plugin/kit"

// The plugin's side of the helper protocol, in Norwegian, against the
// scripted fake helper of tests/runtime.py (HELPER): AirPlay start, stop and
// select, the troubleshooting entry of Settings (the firewall command, Copy,
// the rules of earlier versions and Forget), replies that are errors or not
// JSON, actions ignored while one runs, and the stop when the popup closes.
// tests/runtime.py checks the helper's argv log. FOAMY_MODE=nohelper runs a
// plugin copy without bin/: the "no helper for this CPU" state.
ShellRoot {
  id: shell
  readonly property string mode: Quickshell.env("FOAMY_MODE") || "helper"
  readonly property var service: Audio.AudioService
  // Two panels (as on two monitors), in a Loader so the last step can remove them.
  readonly property var panel: panelLoader.item ? panelLoader.item.first : null
  readonly property var secondPanel: panelLoader.item ? panelLoader.item.second : null
  readonly property var view: panel ? panel.popup.bodyItem : null
  property int checks: 0
  property int failures: 0
  property bool finished: false
  // The gates this scene released so far (see release()).
  property string released: ""

  function check(ok, label) {
    checks++
    if (!ok) {
      failures++
      console.log("FOAMY FAIL helper " + mode + " " + label)
    }
  }
  function eq(actual, expected, label) {
    check(actual === expected, label + ": got " + JSON.stringify(actual) + ", expected " + JSON.stringify(expected))
  }
  // What the popup shows from this flow must have a Norwegian text.
  function translated(text, label) {
    check(text !== "" && FoamyI18n.t(text) !== text, label + " has a Norwegian text: " + JSON.stringify(text))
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

  // Every Text under `item` whose text is `text`.
  function textsSaying(item, text, found) {
    if (!item)
      return found
    if (item.text === text && item.color !== undefined)
      found.push(item)
    var kids = item.children || []
    for (var i = 0; i < kids.length; i++)
      textsSaying(kids[i], text, found)
    return found
  }

  // The `count` texts saying `text` read on the popup card as drawn.
  // tests/runtime.py runs this scene in a theme whose red reads 2.70:1 on
  // the popup; the first check proves that `raw`, the colour the texts are
  // drawn from, is that dim there.
  function readsOnPopup(text, raw, count, label) {
    var card = panel.popup.cardItem.color
    var rawRatio = FoamyPalette.contrastRatio(raw, card)
    check(rawRatio < 4.5, label + ": the theme's raw colour is under 4.5:1 on the popup: " + raw + ", " + rawRatio.toFixed(2) + ":1")
    var said = textsSaying(view, text, [])
    eq(said.length, count, label + " is shown")
    said.forEach(function (item) {
      var ratio = FoamyPalette.contrastRatio(item.color, card)
      check(ratio >= 4.5, label + " reads on the popup: " + item.color + ", " + ratio.toFixed(2) + ":1")
    })
  }

  FloatingWindow {
    implicitWidth: 1920
    implicitHeight: 1080
    color: "black"
    ScreenSim {
      id: sim
    }
    Loader {
      id: panelLoader
      x: 1200
      y: 4
      sourceComponent: Item {
        property alias first: firstMonitorPanel
        property alias second: secondMonitorPanel
        Audio.Panel {
          id: firstMonitorPanel
          bar: mockBar
          moduleName: "foamy.audio"
          settings: ({
              id: "foamy.audio",
              showPercentage: true
            })
        }
        Audio.Panel {
          id: secondMonitorPanel
          x: 80
          bar: mockBar
          moduleName: "foamy.audio"
          settings: ({
              id: "foamy.audio",
              showPercentage: true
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
  // The fake helper holds the first start, the kitchen choice and verify
  // until the scene writes the gate's name here (hold in tests/runtime.py).
  FileView {
    id: gates
    path: Quickshell.env("FOAMY_OUT") + "/release"
    preload: false
    // A fake reads its mode when it starts: the line must be in the file
    // before the scene's next step starts that fake.
    blockWrites: true
    onSaveFailed: function (error) {
      shell.check(false, "writing the release file failed: " + FileViewError.toString(error))
    }
  }
  FileView {
    id: heldSessionHelp
    path: Quickshell.env("FOAMY_OUT") + "/session-help"
    watchChanges: true
    onFileChanged: reload()
  }
  // Lets a held helper call answer: only after the scene has acted on the
  // state that call shows, so the order never depends on the machine's speed.
  function release(gate) {
    released += gate + "\n"
    gates.setText(released)
  }
  // A wait that timed out has logged its failure: the scene ends there, so
  // no later step acts on a state it never saw.
  function until(condition, timeoutMs, then, label) {
    wait.waitFor(condition, timeoutMs, function (ok) {
      if (ok)
        then()
      else
        finish()
    }, label)
  }

  Component.onCompleted: Qt.callLater(mode === "nohelper" ? noHelper : closeDuringStart)

  // a. A popup closed while its start still runs (the fake holds the first
  // start) must not leave discovery loaded. The service lets go of a closed
  // popup after a short delay: the start ends only once it has.
  function closeDuringStart() {
    panel.open()
    until(function () {
      return shell.service.airplayScanState === "scanning"
    }, 10000, function () {
      panel.close()
      until(function () {
        return !shell.service.wanted && shell.service.airplayBusy
      }, 10000, function () {
        release("start")
        until(function () {
          return !shell.service.wanted && !shell.service.airplayBusy && shell.service.airplayScanState === "idle"
        }, 15000, selectSpeaker, "a start still running at the close ends in a stop")
      }, "the service lets go of the closed popup while its start runs")
    }, "opening starts discovery")
  }

  // b. One speaker choice at a time.
  function selectSpeaker() {
    eq(service.airplayDiscoveryActive, false, "discovery not left active after a close during its start")
    panel.open()
    until(function () {
      return shell.service.airplayPeers.length === 2 && shell.service.airplayDiscoveryActive && view !== null
    }, 10000, function () {
      panel.activate("wireless", {
        name: "raop_sink.kitchen"
      })
      // The fake holds this choice: a second one meanwhile is ignored.
      until(function () {
        return shell.service.airplaySelecting
      }, 5000, function () {
        panel.activate("wireless", {
          name: "raop_sink.hall"
        })
        release("select")
        until(function () {
          return !shell.service.airplaySelecting && shell.service.airplayScanState === "results"
        }, 10000, helpClosed, "the speaker choice ends")
      }, "the speaker choice runs")
    }, "discovery finds two speakers")
  }

  // c. Settings → Troubleshooting. Closed, the entry runs nothing; opened,
  // it shows the helper's command for the speakers found, Copy puts exactly
  // that text on the clipboard (the fake wl-copy of tests/runtime.py), the
  // recorded rules show until Forget, and the other replies show their
  // state. The scene picks each fake's answer with a mode line (answer()).
  // tests/runtime.py checks the helper's calls and the copies.
  readonly property string rule: "in on wlan0 proto udp from 192.0.2.0/24 to any port 6001:6002 comment"
  // With the recorded rule for the same network (deleteCommand) the allow
  // command has that rule's comment.
  readonly property string allowCommand: "sudo ufw allow " + rule + " 'Foamy Audio AirPlay uid 1000'"
  readonly property string otherCommand: "sudo ufw allow in on wlan0 proto udp from 192.0.2.40/32 to any port 6001:6002 comment 'Foamy Audio AirPlay'"
  readonly property string deleteCommand: "sudo ufw delete allow " + rule + " 'Foamy Audio AirPlay uid 1000'"
  readonly property string formCommand: "sudo ufw allow in on <interface> proto udp from <network> to any port 6001:6002 comment 'Foamy Audio AirPlay'"
  readonly property var help: findNamed(view, "audioFirewallHelp")
  // Every list of commands the service showed, in order.
  property var commandHistory: []
  Connections {
    target: shell.service
    function onFirewallHelpCommandsChanged() {
      shell.commandHistory = shell.commandHistory.concat([JSON.stringify(shell.service.firewallHelpCommands)])
    }
  }
  // Every item under `item` with this objectName that shows.
  function shown(item, name, found) {
    if (!item)
      return found
    if (item.objectName === name && item.visible)
      found.push(item)
    var kids = item.children || []
    for (var i = 0; i < kids.length; i++)
      shown(kids[i], name, found)
    return found
  }
  function count(name) {
    return shown(view, name, []).length
  }
  function input(run) {
    var ev = Qt.createQmlObject("import QtTest; TestEvent {}", view)
    run(ev)
    ev.destroy()
  }
  function key(code) {
    input(function (ev) {
      ev.keyClick(code, Qt.NoModifier, -1)
    })
  }
  // Activates a button with the keyboard. A click would race the page: it
  // still scrolls while the opened entry grows (FoamySettingsPage follows
  // it), and a key goes to the focused button wherever it is.
  function press(button, then) {
    button.forceActiveFocus()
    until(function () {
      return button.activeFocus
    }, 5000, function () {
      key(Qt.Key_Space)
      then()
    }, "the button takes the keys: " + button.objectName)
  }
  // Esc on a button of the open entry closes the entry, not Settings, and
  // leaves the keys on the row. Enter then opens the entry again.
  function escapeFrom(button, name, then) {
    button.forceActiveFocus()
    until(function () {
      return button.activeFocus
    }, 5000, function () {
      key(Qt.Key_Escape)
      eq(help.expanded, false, "Esc on " + name + " closes the entry")
      eq(panel.editingSettings, true, "Esc on " + name + " stays in Settings")
      eq(help.row.activeFocus, true, "Esc on " + name + " leaves the keys on the entry's row")
      key(Qt.Key_Return)
      eq(help.expanded, true, "Enter opens the entry again after Esc on " + name)
      then()
    }, name + " takes the keys")
  }
  // The answer the fakes give from now on: "help:<kind>", "forget:<kind>"
  // or "copy:<kind>" (HELPER, WL_COPY and TIMEOUT in tests/runtime.py).
  function answer(line) {
    release(line)
  }
  // The entry's one line of state, as shown.
  function helpStatus() {
    var status = shown(view, "audioFirewallHelpStatus", [])
    return status.length === 1 ? status[0].text : ""
  }
  function helpSettled(state) {
    return !shell.service.firewallHelpBusy && shell.service.firewallHelpState === state
  }
  // Closes and opens the entry: each opening asks the helper again.
  function reopenHelp(state, then, label) {
    help.toggle()
    help.toggle()
    until(function () {
      return shell.helpSettled(state)
    }, 10000, then, label)
  }
  function copyButton(name) {
    var boxes = shown(view, name, [])
    return boxes.length === 1 ? boxes[0].copyButton : null
  }

  property var bothSpeakers: []
  function helpClosed() {
    eq(service.airplayError, "", "no error after the speaker choice")
    eq(JSON.stringify(service.selectedAirplayNames), "[\"raop_sink.kitchen\"]", "the helper's selection is kept")
    panel.openSettings()
    until(function () {
      return shell.help !== null && shell.help.row.visible
    }, 10000, function () {
      eq(help.expanded, false, "the troubleshooting entry is closed by default")
      eq(count("audioFirewallHelpContent"), 0, "closed, the entry shows no content")
      eq(service.firewallHelpState + "/" + service.firewallHelpBusy, "/false", "closed, the entry has not asked the helper")
      // Opened with the keyboard, like every settings row.
      help.row.forceActiveFocus()
      until(function () {
        return shell.help.row.activeFocus
      }, 5000, function () {
        key(Qt.Key_Return)
        eq(help.expanded, true, "Enter opens the troubleshooting entry")
        // The fake holds this first run.
        until(function () {
          return shell.service.firewallHelpBusy
        }, 5000, speakersChange, "opening the entry asks the helper")
      }, "the troubleshooting row takes the keys")
    }, "Settings shows the troubleshooting entry")
  }
  // Other speakers during the first lookup: its reply (allowCommand) is for
  // speakers that are gone and must never show; the next lookup's does.
  function speakersChange() {
    eq(secondPanel.firewallHelpBusy, true, "second monitor panel shares firewallHelpBusy")
    eq(helpStatus(), FoamyI18n.t("Checking…"), "the entry says it is checking")
    translated("Checking…", "the checking text")
    eq(count("audioFirewallCommandForm"), 0, "no command form while checking")
    bothSpeakers = service.airplayPeers.slice()
    answer("help:other")
    service.airplayPeers = [bothSpeakers[1]]
    eq(service.firewallHelpState, "checking", "other speakers: the entry is checking again")
    release("help")
    until(function () {
      return shell.helpSettled("ok")
    }, 10000, function () {
      eq(JSON.stringify(service.firewallHelpCommands), JSON.stringify([otherCommand]), "the command is the one for the speakers found now")
      check(commandHistory.indexOf(JSON.stringify([allowCommand])) < 0, "the reply of the overtaken lookup never showed: " + commandHistory.join(" "))
      answer("help:rules")
      service.airplayPeers = bothSpeakers
      eq(count("audioFirewallCommand"), 0, "other speakers: the old command is gone at once")
      eq(helpStatus(), FoamyI18n.t("Checking…"), "other speakers: checking shows instead of the old command")
      until(function () {
        return shell.helpSettled("ok")
      }, 10000, commandShown, "the lookup for the first speakers ends")
    }, "the lookup for the other speakers ends")
  }
  function commandShown() {
    var boxes = shown(view, "audioFirewallCommand", [])
    eq(boxes.length, 1, "one command for the speakers' network")
    eq(boxes.length ? boxes[0].command : "", allowCommand, "the command the helper computed is shown")
    eq(helpStatus(), "", "no state line with a command")
    eq(count("audioFirewallCommandForm"), 0, "no command form next to a real command")
    eq(count("audioFirewallRetry"), 0, "no Retry without a failure")
    eq(JSON.stringify(secondPanel.firewallHelpCommands), JSON.stringify([allowCommand]), "second monitor panel shares the command")
    var earlier = shown(view, "audioFirewallRecordCommand", [])
    eq(count("audioFirewallRecord"), 1, "the recorded rules show with a record")
    eq(earlier.length ? earlier[0].command : "", deleteCommand, "the recorded rule's delete command is shown")
    translated("Recorded rules", "the recorded-rules heading")
    var forget = shown(view, "audioFirewallForget", [])
    eq(forget.length, 1, "Forget shows with the recorded rules")
    if (boxes.length !== 1 || earlier.length !== 1 || forget.length !== 1) {
      finish()
      return
    }
    eq(boxes[0].copyButton.Accessible.description, allowCommand, "a screen reader hears which command Copy copies")
    eq(forget[0].kind, "destructive", "Forget is a destructive button")
    // Tab walks the entry in reading order: the row, each Copy, Forget.
    help.row.forceActiveFocus()
    until(function () {
      return shell.help.row.activeFocus
    }, 5000, function () {
      key(Qt.Key_Tab)
      eq(boxes[0].copyButton.activeFocus, true, "Tab from the row reaches the command's Copy")
      key(Qt.Key_Tab)
      eq(earlier[0].copyButton.activeFocus, true, "Tab reaches the recorded rule's Copy")
      key(Qt.Key_Tab)
      eq(forget[0].activeFocus, true, "Tab reaches Forget")
      key(Qt.Key_Backtab)
      eq(earlier[0].copyButton.activeFocus, true, "Shift+Tab goes back")
      // Esc on a button closes the entry, not Settings.
      key(Qt.Key_Escape)
      eq(help.expanded, false, "Esc on a button of the entry closes the entry")
      eq(panel.editingSettings, true, "Esc on a button of the entry stays in Settings")
      eq(help.row.activeFocus, true, "Esc on a button leaves the keys on the entry's row")
      key(Qt.Key_Return)
      eq(help.expanded, true, "Enter opens the entry again")
      until(function () {
        return shell.helpSettled("ok")
      }, 10000, function () {
        escapeFrom(forgetButton(), "Forget", function () {
          until(function () {
            return shell.helpSettled("ok")
          }, 10000, copies, "the entry reopened after Esc on Forget has its command")
        })
      }, "the reopened entry has its command")
    }, "the troubleshooting row takes the keys again")
  }
  function copies() {
    var copy = copyButton("audioFirewallCommand")
    var copyEarlier = copyButton("audioFirewallRecordCommand")
    check(copy !== null && copyEarlier !== null, "the reopened entry has both Copy buttons")
    if (!copy || !copyEarlier) {
      finish()
      return
    }
    eq(copy.text, FoamyI18n.t("Copy"), "Copy before the copy")
    translated("Copy", "the Copy label")
    press(copy, function () {
      until(function () {
        return shell.service.copiedText === shell.allowCommand
      }, 10000, function () {
        eq(copy.text, FoamyI18n.t("Copied"), "the button says the command was copied")
        translated("Copied", "the Copied label")
        eq(copyEarlier.text, FoamyI18n.t("Copy"), "only the copied command says so")
        // Three requests that overlap: the first runs (the fake holds it),
        // the second waits and the third replaces it.
        answer("copy:hold")
        press(copy, function () {
          panel.copyText("overtaken")
          panel.copyText(deleteCommand)
          answer("copy:ok")
          release("copy-go")
          until(function () {
            return shell.service.copiedText === shell.deleteCommand
          }, 10000, function () {
            eq(copyEarlier.text, FoamyI18n.t("Copied"), "the last request is the one that says Copied")
            eq(copy.text, FoamyI18n.t("Copy"), "the overtaken request does not say Copied")
            failedCopy("fail", function () {
              failedCopy("missing", function () {
                failedCopy("hang", forgetFails)
              })
            })
          }, "the last of three overlapping copies wins")
        })
      }, "Copy copies the command")
    })
  }
  // A wl-copy that exits 1 ("fail"), is not installed ("missing") or never
  // ends ("hang"): the entry says the copy failed.
  function failedCopy(kind, then) {
    answer("copy:" + kind)
    press(copyButton("audioFirewallCommand"), function () {
      eq(service.copyFailed, false, "a new copy clears the old failure (" + kind + ")")
      until(function () {
        return shell.service.copyFailed
      }, 10000, function () {
        eq(service.copiedText, "", "a failed copy says nothing was copied (" + kind + ")")
        var error = shown(view, "audioFirewallCopyError", [])
        eq(error.length ? error[0].text : "", FoamyI18n.t("Could not copy to the clipboard."), "the entry says the copy failed (" + kind + ")")
        translated("Could not copy to the clipboard.", "the copy error")
        eq(copyButton("audioFirewallCommand").text, FoamyI18n.t("Copy"), "a failed copy does not say Copied (" + kind + ")")
        answer("copy:ok")
        then()
      }, "a copy that fails ends (" + kind + ")")
    })
  }
  function forgetButton() {
    var forget = shown(view, "audioFirewallForget", [])
    return forget.length === 1 ? forget[0] : null
  }
  readonly property string forgetErrorText: "Could not forget the rules. The list was left unchanged."
  function recordError() {
    var error = shown(view, "audioFirewallRecordError", [])
    return error.length === 1 ? error[0].text : ""
  }
  // Forget fails: the entry says so and the rules still show.
  function forgetFails() {
    answer("forget:error")
    press(forgetButton(), function () {
      until(function () {
        return shell.helpSettled("ok") && shell.service.firewallForgetFailed
      }, 10000, function () {
        eq(recordError(), FoamyI18n.t(forgetErrorText), "a failed Forget is reported")
        translated(forgetErrorText, "the forget error")
        eq(count("audioFirewallRecord"), 1, "after a failed Forget the recorded rules still show")
        eq(help.row.activeFocus, true, "Forget leaves the keys on the entry's row")
        // Opening the entry again starts without the old failures.
        reopenHelp("ok", forgetChanged, "the entry reopened after the failures has its command")
      }, "a Forget that fails ends")
    })
  }
  // The record is not the one shown any more: nothing is deleted, the entry
  // shows what the record holds now, and that is no failure.
  function forgetChanged() {
    eq(service.firewallForgetFailed + "/" + service.copyFailed, "false/false", "opening the entry clears the old failures")
    eq(recordError(), "", "the reopened entry shows no old Forget error")
    eq(count("audioFirewallCopyError"), 0, "the reopened entry shows no old copy error")
    answer("forget:changed")
    press(forgetButton(), function () {
      until(function () {
        return shell.helpSettled("ok") && shell.service.firewallRecordState === "rules"
      }, 10000, function () {
        eq(service.firewallForgetFailed, false, "a record that changed is no failure")
        eq(count("audioFirewallRecord"), 1, "a record that changed shows again")
        // A reply that is not one, after rules showed: nothing of them stays.
        answer("help:garbage")
        reopenHelp("error", function () {
          eq(count("audioFirewallRecord") + count("audioFirewallForget") + count("audioFirewallCopy"), 0, "a reply that is not one leaves no command and no record action")
          eq(service.firewallRecordState, "none", "a reply that is not one leaves no record state")
          answer("help:rules")
          reopenHelp("ok", forgetFailsListGone, "the entry shows the recorded rules again")
        }, "a reply that is not JSON, after rules showed, ends")
      }, "a Forget of a changed record ends")
    })
  }
  // Forget fails, but the lookup after it finds no list any more: the text
  // "the list was left unchanged" would be about nothing, so it does not show.
  function forgetFailsListGone() {
    answer("forget:error")
    answer("help:plain")
    press(forgetButton(), function () {
      until(function () {
        return shell.helpSettled("ok")
      }, 10000, function () {
        eq(count("audioFirewallRecord"), 0, "the list is gone after the failed Forget")
        eq(recordError(), "", "no Forget error shows without a list")
        eq(service.firewallForgetFailed, false, "a failed Forget is not kept when no list is left")
        answer("help:rules")
        reopenHelp("ok", forgetRules, "the entry shows the recorded rules once more")
      }, "a Forget that fails with the list gone ends")
    })
  }
  function forgetRules() {
    translated("Forget", "the Forget label")
    answer("forget:ok")
    answer("help:plain")
    press(forgetButton(), function () {
      until(function () {
        return shell.helpSettled("ok")
      }, 10000, function () {
        eq(count("audioFirewallRecord"), 0, "after Forget the recorded rules are gone")
        eq(secondPanel.firewallRecordState, "none", "second monitor panel shares the record state")
        eq(recordError(), "", "Forget reported no error")
        eq(count("audioFirewallCommand"), 1, "the speakers' command stays after Forget")
        answer("help:garbage")
        reopenHelp("error", notJson, "a reply that is not JSON ends")
      }, "Forget ends")
    })
  }
  readonly property string helpErrorText: "Could not work out the command for your speakers."
  function notJson() {
    eq(helpStatus(), FoamyI18n.t(helpErrorText), "a reply that is not JSON is an error")
    translated(helpErrorText, "the help error text")
    readsOnPopup(FoamyI18n.t(helpErrorText), FoamyPalette.error, 1, "the help error text")
    eq(count("audioFirewallCommand"), 0, "an error shows no command")
    eq(count("audioFirewallCopy"), 0, "without a command there is nothing to copy")
    eq(count("audioFirewallCommandForm"), 1, "an error shows the form of the command")
    eq(count("audioFirewallRecord") + count("audioFirewallForget"), 0, "a reply that is not one leaves no record action")
    var retry = shown(view, "audioFirewallRetry", [])
    eq(retry.length, 1, "a failed lookup offers Retry")
    translated("Retry", "the Retry label")
    if (retry.length !== 1) {
      finish()
      return
    }
    escapeFrom(retry[0], "Retry", function () {
      until(function () {
        return shell.helpSettled("error")
      }, 10000, function () {
        answer("help:nopeers")
        press(shown(view, "audioFirewallRetry", [])[0], function () {
          until(function () {
            return shell.helpSettled("nopeers")
          }, 10000, noSpeakers, "Retry asks the helper again")
        })
      }, "the entry reopened after Esc on Retry fails again")
    })
  }
  readonly property string noSpeakersText: "No AirPlay speakers found yet. Speakers are looked for while the panel is open."
  function noSpeakers() {
    eq(help.row.activeFocus, true, "Retry leaves the keys on the entry's row")
    eq(count("audioFirewallRetry"), 0, "no Retry after a lookup that worked")
    eq(helpStatus(), FoamyI18n.t(noSpeakersText), "no speakers: the entry says so")
    translated(noSpeakersText, "the no-speakers text")
    var form = shown(view, "audioFirewallCommandForm", [])
    eq(form.length ? form[0].command : "", FoamyI18n.t(formCommand), "no speakers: the form of the command, with placeholders")
    translated(formCommand, "the command form")
    eq(count("audioFirewallCopy"), 0, "the form is not a command to copy")
    answer("help:retained")
    reopenHelp("ok", retainedRecord, "the new rules and retained record are shown together")
  }
  function retainedRecord() {
    eq(count("audioFirewallRecord"), 1, "the new list of rules remains visible")
    check(recordError().indexOf("/fake/state/.firewall-forget/saved") >= 0, "the recovery notice shows where the retained file is")
    check(!!forgetButton() && !forgetButton().actionEnabled, "Forget waits for manual recovery")
    answer("help:invalid")
    reopenHelp("ok", invalidRecord, "a reply with an invalid record ends")
  }
  function invalidRecord() {
    eq(service.firewallRecordState, "invalid", "the helper reports the invalid record")
    var text = recordError()
    check(text.indexOf("/fake/state/foamy-audio/firewall.json") >= 0 && text.indexOf("%1") < 0, "the report names the record's file: " + text)
    translated("The list of recorded rules isn't valid, so it was left unchanged: %1", "the invalid-record text")
    eq(count("audioFirewallForget"), 0, "an invalid record offers no Forget")
    eq(count("audioFirewallCommand"), 1, "the speakers' command shows next to an invalid record")
    // The helper never answers: the lookup ends at its deadline (the fake
    // timeout of tests/runtime.py shortens it).
    answer("help:hang")
    reopenHelp("error", function () {
      eq(helpStatus(), FoamyI18n.t(helpErrorText), "a lookup that timed out is an error")
      eq(count("audioFirewallRetry"), 1, "a lookup that timed out offers Retry")
      // The helper replies only with exit 0 or 1: what a run that ended
      // another way printed is not a reply.
      answer("help:crash")
      reopenHelp("error", function () {
        eq(count("audioFirewallCommand"), 0, "the output of a helper that crashed is not shown")
        goneDuringLookup()
      }, "a lookup whose helper crashed ends")
    }, "a lookup that never answers ends at its deadline")
  }
  // Other speakers during a lookup that then ends as "no helper for this
  // CPU" (exit 127): that end is of an overtaken lookup and is dropped like
  // any other, and the lookup that waits runs.
  function goneDuringLookup() {
    answer("help:gone")
    help.toggle()
    help.toggle()
    until(function () {
      return shell.service.firewallHelpBusy
    }, 5000, function () {
      service.airplayPeers = [bothSpeakers[0]]
      answer("help:plain")
      release("help3")
      until(function () {
        return !shell.service.firewallHelpBusy && shell.service.firewallHelpState !== "checking"
      }, 10000, function () {
        eq(service.firewallHelpState, "ok", "the lookup that waited ran after the overtaken one ended with exit 127")
        eq(count("audioFirewallCommand"), 1, "the lookup that waited shows its command")
        service.airplayPeers = bothSpeakers
        until(function () {
          return shell.helpSettled("ok")
        }, 10000, closedDuringLookup, "the lookup for all speakers ends")
      }, "the lookups around the exit 127 end")
    }, "the lookup that will end with exit 127 runs")
  }
  // Other speakers during a lookup, then the entry closes: the lookup that
  // waits is for nobody and must not start (tests/runtime.py: no such call).
  function closedDuringLookup() {
    answer("help:held")
    help.toggle()
    help.toggle()
    until(function () {
      return shell.service.firewallHelpBusy
    }, 5000, function () {
      service.airplayPeers = [bothSpeakers[0]]
      help.toggle()
      release("help2")
      until(function () {
        return shell.helpSettled("")
      }, 10000, function () {
        service.airplayPeers = bothSpeakers
        eq(service.firewallHelpState + "/" + service.firewallHelpBusy, "/false", "speakers that change with the entry closed start no lookup")
        answer("help:plain")
        help.toggle()
        until(function () {
          return shell.helpSettled("ok")
        }, 10000, function () {
          failedStatus("failed", () => failedStatus("interrupted", endedDuringLookup))
        }, "the entry opened once more has its command")
      }, "a lookup that waits when the entry closes does not start")
    }, "the held lookup runs")
  }

  function failedStatus(kind, done) {
    answer("status:" + kind)
    service.beginAirplayOperation("observe", ["status"])
    until(() => !service.airplayBusy, 10000, function () {
      eq(service.airplayDiscoveryActive, true, kind + " status preserves the active discovery session")
      eq(service.airplayPeers.length, 2, kind + " status preserves the two peers")
      eq(JSON.stringify(service.selectedAirplayNames), "[\"raop_sink.kitchen\"]", kind + " status preserves the selected speaker")
      eq(count("audioFirewallCommand"), 1, kind + " status preserves the displayed command")
      done()
    }, kind + " status settles")
  }

  function endedDuringLookup() {
    answer("help:session-end")
    answer("status:inactive")
    help.toggle()
    help.toggle()
    commandHistory = []
    until(() => service.firewallHelpBusy && heldSessionHelp.text() === "held\n", 10000, function () {
      service.beginAirplayOperation("observe", ["status"])
      until(() => !service.airplayBusy, 10000, function () {
        eq(service.airplayDiscoveryActive, false, "a successful inactive reply ends the session")
        eq(service.airplayPeers.length, 0, "confirmed inactivity clears the speakers")
        eq(service.selectedAirplayNames.length, 0, "confirmed inactivity clears the selected speaker")
        eq(service.firewallHelpState, "checking", "help is refreshed for the ended session")
        release("session-end")
        until(() => !service.firewallHelpBusy && service.firewallHelpState !== "checking", 10000, reopenAfterEnd, "the held lookup and its replacement settle")
      }, "the inactive status settles while help is held")
    }, "a lookup for the old speakers is held")
  }

  function reopenAfterEnd() {
    eq(service.firewallHelpState, "nopeers", "the replacement lookup has no peers")
    eq(count("audioFirewallCommand"), 0, "no scoped command shows after the session ends")
    eq(count("audioFirewallCommandForm"), 1, "the command form shows without peers")
    check(commandHistory.every(entry => entry === "[]"), "the old lookup's command never returned: " + commandHistory.join(" "))
    answer("help:plain")
    panel.closeSettings()
    eq(help.expanded, false, "leaving Settings closes the troubleshooting entry")
    panel.close()
    until(() => !service.wanted && !service.airplayBusy, 10000, function () {
      panel.open()
      until(() => service.airplayDiscoveryActive && service.airplayPeers.length === 2 && !service.airplayBusy && view !== null, 10000, function () {
        choose("wireless", {
          name: "raop_sink.gone"
        }, "error", speakerGone)
      }, "a reopened panel discovers peers for a new session")
    }, "the panel releases the ended session")
  }

  // d. Replies to a choice: a refusal, a local output, invalid data, a
  // failure after the output changed.
  function choose(kind, node, state, then) {
    panel.activate(kind, node)
    until(function () {
      return !shell.service.airplaySelecting && shell.service.airplayScanState === state
    }, 10000, then, "the " + kind + " choice " + node.name + " ends in " + state)
  }
  function speakerGone() {
    eq(service.airplayError, "An AirPlay speaker is no longer available. Reopen the panel.", "the helper's refusal is shown")
    translated(service.airplayError, "the refusal")
    choose("sink", {
      id: 5,
      name: "alsa_output.usb"
    }, "results", localOutput)
  }
  function localOutput() {
    eq(service.airplayError, "", "a local output clears the error")
    choose("wireless", {
      name: "raop_sink.garbage"
    }, "error", garbage)
  }
  function garbage() {
    eq(service.airplayError, "AirPlay helper returned invalid data", "a reply that is not JSON")
    translated(service.airplayError, "the invalid-data text")
    panel.activate("wireless", {
      name: "raop_sink.half"
    })
    // The choice before ended in an error too: wait for this one's text.
    until(function () {
      return !shell.service.airplaySelecting && shell.service.airplayError === shell.changedText
    }, 10000, outputChanged, "the wireless choice raop_sink.half ends in its error")
  }
  // tests/runtime.py checks that the reply's details reach the log.
  readonly property string changedText: "Output changed, but an earlier AirPlay group could not be removed."
  function outputChanged() {
    eq(service.airplayScanState, "error", "a choice that failed after the output changed is an error")
    translated(service.airplayError, "the text after the output changed")
    eq(JSON.stringify(service.selectedAirplayNames), "[\"raop_sink.half\"]", "the speakers of a choice that failed after the output changed are taken")
    panel.close()
    until(function () {
      return !shell.service.wanted && !shell.service.airplayBusy && !shell.service.airplayDiscoveryActive && shell.service.airplayScanState === "idle"
    }, 10000, removePanel, "closing stops discovery")
  }

  // e. The last panel goes away (plugin disabled or removed) while its popup
  // is open and discovery runs: the service stops discovery itself.
  // tests/runtime.py waits for that stop in the helper log.
  function removePanel() {
    panel.open()
    until(function () {
      return shell.service.airplayDiscoveryActive && shell.service.airplayPeers.length === 2 && view !== null
    }, 10000, function () {
      // The panel also goes away with its troubleshooting entry open: the
      // entry counts as closed, so other speakers start no lookup
      // (tests/runtime.py: no such call).
      panel.openSettings()
      until(function () {
        return shell.help !== null && shell.help.row.visible
      }, 10000, function () {
        help.toggle()
        until(function () {
          return shell.helpSettled("ok")
        }, 10000, function () {
          panelLoader.active = false
          until(function () {
            return !shell.service.airplayDiscoveryActive && shell.service.airplayScanState === "idle"
          }, 10000, function () {
            service.airplayPeers = [service.airplayPeers[0]]
            eq(service.firewallHelpState + "/" + service.firewallHelpBusy, "ok/false", "an entry that went away with its panel asks for no lookup")
            finish()
          }, "removing the last panel ends discovery")
        }, "the entry of the panel that goes away has its command")
      }, "Settings shows the troubleshooting entry before the panel goes away")
    }, "reopening starts discovery again")
  }

  // No bin/ for this CPU: AirPlay and the troubleshooting entry say so, in
  // Norwegian.
  readonly property string unavailableText: "This plugin's helper isn't available for this CPU."
  function noHelper() {
    until(function () {
      return shell.service.airplayHelperUnavailable
    }, 10000, function () {
      panel.open()
      until(function () {
        return shell.service.wanted && shell.service.airplayScanState === "error" && view !== null
      }, 10000, noHelperOpen, "AirPlay reports the missing helper")
    }, "the startup status finds no helper")
  }
  function noHelperOpen() {
    eq(service.airplayError, unavailableText, "AirPlay names the missing helper")
    translated(service.airplayError, "the missing-helper text")
    panel.openSettings()
    until(function () {
      return shell.help !== null && shell.help.row.visible
    }, 10000, function () {
      help.toggle()
      until(function () {
        return shell.helpSettled("unavailable")
      }, 10000, function () {
        eq(service.airplayScanning, false, "an open popup with no helper stops the scanning animation")
        eq(helpStatus(), FoamyI18n.t(shell.unavailableText), "the troubleshooting entry names the missing helper")
        eq(shown(view, "audioFirewallCommandForm", []).length, 1, "without a helper the form of the command still shows")
        // The AirPlay section's error and the entry's state line both say it.
        readsOnPopup(FoamyI18n.t(shell.unavailableText), FoamyPalette.error, 2, "the missing-helper text")
        panel.close()
        shell.finish()
      }, "the firewall help reports the missing helper")
    }, "Settings shows the troubleshooting entry")
  }

  function finish() {
    if (finished)
      return
    finished = true
    console.log("FOAMY RESULT helper " + mode + " " + checks + " checks, " + failures + " failures (a wait that timed out is reported on its own line)")
    console.log("FOAMY DONE")
    Qt.quit()
  }
}
