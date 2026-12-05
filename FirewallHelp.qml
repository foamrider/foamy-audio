pragma ComponentBehavior: Bound
import QtQuick
import qs.Commons as Commons
import "kit"

// Settings → Troubleshooting: why an AirPlay speaker connects but stays
// silent, and the UFW command that fixes it, to copy and run in a terminal.
// Closed until the user opens it; only while it is open does the service
// ask the helper for the command of the speakers found
// (`audio.openFirewallHelp()` / `closeFirewallHelp()`). Nothing here runs
// with privileges.
//
// Keyboard: the row and every button join the settings page's Tab chain;
// Enter or Space opens and closes the row. Esc on the open row or on one of
// its buttons closes the entry and leaves the keys on the row; on the closed
// row it leaves Settings, as on every other row.
Column {
  id: root

  required property var audio
  property bool expanded: false
  readonly property alias row: header
  objectName: "audioFirewallHelp"
  readonly property string helpState: audio.firewallHelpState
  // Without a command for the speakers the form of the command shows.
  readonly property bool showsForm: helpState === "nopeers" || helpState === "error" || helpState === "unavailable"

  spacing: FoamyStyle.gap

  function toggle() {
    expanded = !expanded
  }
  function collapse() {
    expanded = false
    header.forceActiveFocus()
  }
  // A button that is about to hide hands the keys to the row, so they are
  // not lost with it.
  function keepKeys(button) {
    if (button.activeFocus)
      header.forceActiveFocus()
  }
  onExpandedChanged: {
    if (expanded) {
      audio.openFirewallHelp()
      revealTimer.start()
    } else {
      audio.closeFirewallHelp()
    }
  }
  Component.onDestruction: if (expanded && audio)
    audio.closeFirewallHelp()
  // The buttons forward their keys here first: Esc closes the entry
  // instead of leaving Settings.
  Item {
    id: escapeKeys
    Keys.onEscapePressed: root.collapse()
  }
  // Sent after the opened content is laid out, for the page to scroll it
  // into view (a child Timer dies with the entry, unlike Qt.callLater).
  signal revealRequested
  Timer {
    id: revealTimer
    interval: 0
    onTriggered: root.revealRequested()
  }

  // The disclosure row: a plain settings row, like FoamyToggle, with a
  // chevron where the toggle has its switch.
  Item {
    id: header
    objectName: "audioFirewallHelpRow"
    width: parent.width
    implicitHeight: Math.max(FoamyStyle.rowHeight + FoamyStyle.gapSmall, headerLabel.implicitHeight + FoamyStyle.gap * 2)

    activeFocusOnTab: true
    Keys.onReturnPressed: root.toggle()
    Keys.onEnterPressed: root.toggle()
    Keys.onSpacePressed: root.toggle()
    Keys.onEscapePressed: function (event) {
      // Closed, Esc leaves Settings (the page handles it).
      event.accepted = root.expanded
      root.expanded = false
    }
    Accessible.role: Accessible.Button
    Accessible.name: headerLabel.text
    Accessible.checkable: true
    Accessible.checked: root.expanded
    Accessible.onPressAction: root.toggle()
    Accessible.onToggleAction: root.toggle()

    Rectangle {
      x: -FoamyStyle.gap
      width: parent.width + FoamyStyle.gap * 2
      height: parent.height
      radius: FoamyStyle.radius
      color: headerMouse.containsMouse || header.activeFocus ? FoamyPalette.hoverFill : "transparent"
      border.width: header.activeFocus ? 1 : 0
      border.color: Commons.Color.accent
      Behavior on color {
        ColorAnimation {
          duration: FoamyMotion.hover
        }
      }
    }
    Text {
      id: headerLabel
      anchors.left: parent.left
      anchors.right: chevron.left
      anchors.rightMargin: FoamyStyle.gapLarge
      anchors.verticalCenter: parent.verticalCenter
      text: FoamyI18n.t("An AirPlay speaker connects but stays silent")
      textFormat: Text.PlainText
      horizontalAlignment: Text.AlignLeft
      wrapMode: Text.WordWrap
      color: FoamyPalette.text
      font.family: FoamyStyle.fontFamily
      font.pixelSize: FoamyStyle.font.subtitle
    }
    FoamyIcon {
      id: chevron
      anchors.right: parent.right
      anchors.verticalCenter: parent.verticalCenter
      width: FoamyStyle.iconSize
      height: FoamyStyle.iconSize
      name: root.expanded ? "chevron-up" : "chevron-down"
      color: FoamyPalette.secondaryText
    }
    MouseArea {
      id: headerMouse
      anchors.fill: parent
      hoverEnabled: true
      cursorShape: Qt.PointingHandCursor
      onClicked: root.toggle()
    }
  }

  Column {
    id: content
    objectName: "audioFirewallHelpContent"
    visible: root.expanded
    width: parent.width
    spacing: FoamyStyle.gap

    Note {
      text: FoamyI18n.t("AirPlay speakers send timing and control traffic to this computer on UDP ports 6001–6002. A firewall can block it: the speaker connects but stays silent. If you use UFW, run the command below in a terminal. It allows only the network your speakers are on.")
    }

    // One line of state: looking, no helper, an error, or no speakers.
    Note {
      objectName: "audioFirewallHelpStatus"
      readonly property bool failed: root.helpState === "unavailable" || root.helpState === "error"
      visible: text !== ""
      text: {
        if (root.helpState === "checking")
          return FoamyI18n.t("Checking…")
        if (root.helpState === "unavailable")
          return FoamyI18n.t("This plugin's helper isn't available for this CPU.")
        if (root.helpState === "error")
          return FoamyI18n.t("Could not work out the command for your speakers.")
        if (root.helpState === "nopeers")
          return FoamyI18n.t("No AirPlay speakers found yet. Speakers are looked for while the panel is open.")
        return ""
      }
      color: failed ? FoamyPalette.onSurface(FoamyPalette.error) : FoamyPalette.mutedText
      Accessible.role: failed ? Accessible.AlertMessage : Accessible.StaticText
    }

    FoamyButton {
      objectName: "audioFirewallRetry"
      visible: root.helpState === "error"
      focusable: true
      keyTarget: escapeKeys
      text: FoamyI18n.t("Retry")
      onClicked: {
        root.keepKeys(this)
        root.audio.retryFirewallHelp()
      }
    }

    Repeater {
      model: root.audio.firewallHelpCommands
      Command {
        required property string modelData
        objectName: "audioFirewallCommand"
        command: modelData
      }
    }

    // Without a command for the speakers: the form of the command, with
    // placeholders. It is not a command, so it has no Copy.
    Note {
      visible: root.showsForm
      text: FoamyI18n.t("The command has this form:")
    }
    Command {
      objectName: "audioFirewallCommandForm"
      visible: root.showsForm
      copyable: false
      command: FoamyI18n.t("sudo ufw allow in on <interface> proto udp from <network> to any port 6001:6002 comment 'Foamy Audio AirPlay'")
    }

    // Rules the earlier versions added and recorded: their delete commands.
    // The record does not say whether a rule is still in the firewall.
    Column {
      objectName: "audioFirewallRecord"
      visible: root.audio.firewallRecordState === "rules"
      width: parent.width
      topPadding: FoamyStyle.gapSmall
      spacing: FoamyStyle.gap
      Text {
        width: parent.width
        text: FoamyI18n.t("Recorded rules")
        textFormat: Text.PlainText
        horizontalAlignment: Text.AlignLeft
        wrapMode: Text.WordWrap
        color: FoamyPalette.secondaryText
        font.family: FoamyStyle.fontFamily
        font.pixelSize: FoamyStyle.font.bodySmall
        font.weight: Font.DemiBold
        Accessible.role: Accessible.Heading
      }
      Note {
        text: FoamyI18n.t("Earlier versions of Foamy Audio added UFW rules and recorded these. A rule that is still in UFW still lets the speakers in, so deleting it is optional. To delete a rule, run its command.")
      }
      Repeater {
        model: root.audio.firewallRecordCommands
        Command {
          required property string modelData
          objectName: "audioFirewallRecordCommand"
          command: modelData
        }
      }
      FoamyButton {
        objectName: "audioFirewallForget"
        focusable: true
        keyTarget: escapeKeys
        kind: "destructive"
        text: FoamyI18n.t("Forget")
        busy: root.audio.firewallForgetting === true
        actionEnabled: !root.audio.firewallHelpBusy && !root.audio.firewallRecordRecoveryPath
        onClicked: {
          root.keepKeys(this)
          root.audio.forgetFirewallRules()
        }
      }
    }
    Note {
      objectName: "audioFirewallRecordError"
      visible: text !== ""
      text: root.audio.firewallRecordRecoveryPath ? FoamyI18n.t("Review the retained firewall record at %1 and move it out of the recovery folder. Then reopen Firewall Help to enable Forget.", [root.audio.firewallRecordRecoveryPath]) : root.audio.firewallRecordState === "invalid" ? FoamyI18n.t("The list of recorded rules isn't valid, so it was left unchanged: %1", [root.audio.firewallRecordPath]) : root.audio.firewallForgetFailed ? FoamyI18n.t("Could not forget the rules. The list was left unchanged.") : ""
      wrapMode: Text.Wrap
      color: FoamyPalette.onSurface(FoamyPalette.error)
      Accessible.role: Accessible.AlertMessage
    }
    Note {
      objectName: "audioFirewallCopyError"
      visible: root.audio.copyFailed === true
      text: FoamyI18n.t("Could not copy to the clipboard.")
      color: FoamyPalette.onSurface(FoamyPalette.error)
      Accessible.role: Accessible.AlertMessage
    }
  }

  // ---- Building blocks ---------------------------------------------------
  component Note: Text {
    width: parent ? parent.width : 0
    textFormat: Text.PlainText
    horizontalAlignment: Text.AlignLeft
    wrapMode: Text.WordWrap
    lineHeight: 1.15
    color: FoamyPalette.secondaryText
    font.family: FoamyStyle.fontFamily
    font.pixelSize: FoamyStyle.font.bodySmall
  }

  // A command as text, in the mono font so it reads as one, with Copy.
  component Command: Rectangle {
    id: box
    property string command: ""
    property bool copyable: true
    readonly property bool copied: copyable && root.audio.copiedText === command
    readonly property alias copyButton: copyButton
    width: parent ? parent.width : 0
    implicitHeight: boxColumn.implicitHeight + FoamyStyle.rowPadding * 2
    radius: FoamyStyle.radius
    color: FoamyPalette.noteFill
    border.width: FoamyStyle.borderWidth
    border.color: FoamyPalette.divider
    Column {
      id: boxColumn
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.top: parent.top
      anchors.margins: FoamyStyle.rowPadding
      anchors.leftMargin: FoamyStyle.gapLarge
      anchors.rightMargin: FoamyStyle.gapLarge
      spacing: FoamyStyle.gap
      Text {
        width: parent.width
        text: box.command
        textFormat: Text.PlainText
        // A command reads left to right in every language.
        horizontalAlignment: Text.AlignLeft
        LayoutMirroring.enabled: false
        wrapMode: Text.Wrap
        lineHeight: 1.15
        color: FoamyPalette.text
        font.family: FoamyStyle.monoFamily
        font.pixelSize: FoamyStyle.font.bodySmall
        Accessible.role: Accessible.StaticText
        Accessible.name: box.command
      }
      FoamyButton {
        id: copyButton
        objectName: "audioFirewallCopy"
        visible: box.copyable
        anchors.right: parent.right
        focusable: true
        keyTarget: escapeKeys
        text: FoamyI18n.t(box.copied ? "Copied" : "Copy")
        // A screen reader hears which command this button copies.
        Accessible.description: box.command
        iconName: box.copied ? "check" : ""
        onClicked: root.audio.copyText(box.command)
      }
    }
  }
}
