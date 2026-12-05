# Foamy Audio

Audio outputs, microphones, app volume and AirPlay for the Omarchy bar.

![Foamy Audio screenshot](preview.png)

The stock **Super+Ctrl+A** shortcut opens Foamy Audio when enabled. The plugin declares itself as the `omarchy.audio` replacement, so Omarchy also restores the stock widget when the replacement is removed.

## Install

```sh
omarchy plugin add https://github.com/foamrider/foamy-audio.git --enable
```

Remove the stock audio widget from the bar when replacing it. Requires
Omarchy 4.5 or 4.6.

Requires PipeWire (with `pipewire-pulse` for `pactl`). AirPlay, the firewall
command in Troubleshooting and the microphone meter for non-stereo inputs run a bundled static
helper, `bin/<arch>/foamy-audio-helper`, for x86_64 and aarch64; on other
CPUs they say the helper isn't available.

Optional:

- AirPlay: `pipewire-zeroconf` (RAOP discovery) and `avahi` (`avahi-browse`).
- Microphone level for non-stereo inputs (mono, Pro Audio AUX): `pw-record`,
  part of `pipewire`.
- The firewall command in Troubleshooting: `iproute2` (`ip`) to find the
  speakers' network, and `wl-clipboard` (`wl-copy`) for Copy.

## Use

- Left-click the widget to open the panel; right-click mutes or unmutes
  output and microphone together. Scrolling never changes volume.
- Select a device row to switch to it. The cursor row shows its volume
  slider; expand Apps for per-app volume.
- Expand Wireless and tick one or more AirPlay speakers. Tick a speaker again
  to remove it from the group; removing the last one returns to local audio.
  Each speaker keeps its own level. Foamy ends its scan session when the
  panel closes with no AirPlay output selected or the plugin is removed. A session a crashed shell
  left running is ended after the next start, once the default output is
  known and isn't AirPlay.
- The first search loads PipeWire's AirPlay discovery module
  (`module-raop-discover`) if nothing else has. Foamy Audio never unloads it:
  PipeWire keeps browsing the local network via mDNS until it restarts or
  you log out. Discovered speakers stay available in other output lists. To remove it sooner, run
  `systemctl --user restart pipewire pipewire-pulse`, which interrupts all
  audio. Foamy Audio does not unload it because PipeWire reuses module
  numbers, so an unload could remove another program's module.
- The bar volume and mute follow the physical output behind a speaker tuning
  or EasyEffects, the same sink the volume keys use. It is re-resolved when
  the output, the PipeWire graph or EasyEffects' output changes; nothing polls.
- Nodes a platform's audio processing adds are hidden, and a
  virtual default input (EasyEffects, a platform microphone mapping) gets
  volume and mute through `wpctl`, like the stock panel.

Keyboard: arrows or `hjkl` move the cursor, `h`/`l` change the cursor row's
volume, Enter or Space activates, `m` mutes the cursor target, `o`/`i`/`a`/`w`
fold Output, Input, Apps and Wireless, `s` opens Settings, Tab and Shift-Tab
switch to the next bar panel, Esc closes. Hovering moves the same cursor.
IPC: `omarchy-shell foamy.audio open|close|toggle|settings|status` (`status`
prints JSON).

## Settings

Open the cog (or press `s`).

- **Show percentage in the bar** (on by default). Saved to the widget's entry
  in Omarchy's `shell.json`.
- **Troubleshooting → An AirPlay speaker connects but stays silent.** See
  below.

### An AirPlay speaker connects but stays silent

PipeWire receives timing and control traffic from each speaker on UDP ports
6001–6002. A firewall can allow discovery and selection and still block that
traffic. Foamy Audio does not read or change the firewall and never asks for
administrator rights. If you use UFW, run this in a terminal, once per
network your speakers are on:

```sh
sudo ufw allow in on <interface> proto udp from <network> to any port 6001:6002 comment 'Foamy Audio AirPlay'
```

**Settings → Troubleshooting** shows the command with the interface and
network of the speakers found, with **Copy**. Foamy refreshes its speaker list while
the panel is open. The network is the most specific local network that holds
the speaker, or the speaker's own address if it is routed. For another
firewall, allow the same traffic with its own tools.

### Upgrading from 1.2.5 or earlier

Versions up to 1.2.5 added UFW rules themselves and asked for administrator
rights. Version 1.3.0 does not.

- The rules stay in UFW until you delete them. A rule that is still there
  still lets the speakers in, so deleting it is optional.
- Troubleshooting lists the recorded rules: one delete command for each rule
  in `$XDG_STATE_HOME/foamy-audio/firewall.json`. The list does not show
  whether a rule is still in UFW. A file with content that the earlier
  versions never wrote, or with more than 256 rules, is reported as not
  valid and is never deleted; open the file to see its rules.
- **Forget** deletes the displayed version of the list. It keeps the lock
  used by earlier versions (`firewall.json.lock`) and checks for edits even
  from programs that ignore that lock. If an editor has the file open for
  writing, finish the edit, close the file and check the list again.
- If an editor saves a second file during recovery, its save stays at
  `firewall.json`. The helper reports the exact path of the retained file
  in `.firewall-forget/` beside that list. An interrupted Forget can also
  leave a file there. After the helper exits, review the
  retained file and move it outside the recovery folder before retrying. Forget needs a filesystem that supports Linux read leases and no-replace renames. Later Forget
  requests preserve that file. The empty lock file can be removed once no
  earlier version is installed.
- For a network that has a recorded rule, the command above carries that
  rule's comment (`Foamy Audio AirPlay uid <uid>`). UFW would otherwise
  change the comment of the existing rule, and the listed delete command
  would no longer match.
- Version 1.0 added one wider rule that is not in the list. Delete it with:

  ```sh
  sudo ufw delete allow 6001:6002/udp comment 'Foamy Audio AirPlay'
  ```

- `omarchy-shell foamy.audio status` no longer has the `firewall` key.

Microphone metering uses Quickshell for stereo inputs. Other channel layouts
use `pw-record` with the input's channel map (8 kHz for inputs with more than
8 channels). Capture runs only while the panel is open; only level numbers
leave the helper and no audio is saved or sent. During AirPlay the meter
captures passively, so opening the panel does not wake the microphone and
disturb the playback clock.

Language follows **Omarchy → Setup → Language** on Omarchy 4.5 (English and
Norwegian catalogs; right-to-left languages mirror the panel).

## Verifying the helper binaries

`bin/x86_64/foamy-audio-helper` and `bin/aarch64/foamy-audio-helper` are compiled from the Rust source in this repository: `native/`, the
shared crate in `kit/rust/`, the dependencies locked in `Cargo.lock` and the
toolchain pinned in `rust-toolchain.toml`, with the build tool in
`kit/native/`. The build is reproducible. `native/native.pin` records the
toolchain, a hash of every build input (`source`) and the SHA-256 of each
binary.

**CI.** The [Verify native helpers](https://github.com/foamrider/foamy-audio/actions/workflows/verify-native.yml)
workflow rebuilds both binaries on a GitHub-hosted runner for every push,
compares them byte for byte with `bin/`, and attests the rebuilt files. To
check the committed files against that attestation (GitHub CLI):

```sh
gh attestation verify bin/x86_64/foamy-audio-helper --repo foamrider/foamy-audio \
  --signer-workflow foamrider/foamy-audio/.github/workflows/verify-native.yml \
  --deny-self-hosted-runners
gh attestation verify bin/aarch64/foamy-audio-helper --repo foamrider/foamy-audio \
  --signer-workflow foamrider/foamy-audio/.github/workflows/verify-native.yml \
  --deny-self-hosted-runners
```

Add `--source-digest <commit>` to require a particular commit.

**Yourself.** You need `rustup`, Python 3.11 or newer and `file`. From a
checkout of this repository at the commit you want to check:

```sh
rustup toolchain install "$(awk '$1 == "toolchain" { print $2 }' native/native.pin)" \
  --profile minimal --target x86_64-unknown-linux-musl,aarch64-unknown-linux-musl
kit/native/build-native.sh . --verify
```

It builds both binaries from scratch in `~/.cache/foamy-native/` (nothing is
written to the checkout), compares them byte for byte with `bin/`, checks
that the kit files are unmodified and that `native.pin` matches the source,
and ends with `verify OK (foamy-audio-helper, <toolchain>, both arches reproducible)`.

### Building the helper yourself

To run binaries you built instead of the committed ones, build them in the
installed plugin with the same toolchain, then run `omarchy restart shell`:

```sh
cd ~/.config/omarchy/plugins/foamy.audio
kit/native/build-native.sh .
```

The build is reproducible, so `git status` shows no change when your
binaries match the release, and `omarchy plugin update` still applies.

## Remove

Select a local output (untick all AirPlay speakers), then:

```sh
omarchy plugin remove foamy.audio
```

Restore the stock audio widget through the bar settings if needed. Device
volumes and selections stay as last set, and AirPlay discovery stays loaded
until PipeWire restarts. Removing the plugin does not
uninstall PipeWire, Avahi or other packages, and it does not delete UFW
rules: delete those with the commands under
[An AirPlay speaker connects but stays silent](#an-airplay-speaker-connects-but-stays-silent).

## Development

`kit/` holds shared components copied from [foamy-kit](https://github.com/foamrider/foamy-kit); edit them there and run its `sync.sh`, not here.

```sh
mise install                  # once: the pinned linters and formatters (mise.toml)
tests/validate.sh             # every check, then tests/suite.sh; --ci, --fast, --list
tests/suite.sh                # the tests alone (--ci: node and helper only; --fast: no Quickshell)
node tests/model.test.js && node tests/preferences.test.js && node tests/i18n.test.cjs
python3 -I -m unittest discover -s tests -p 'test_*.py'   # the helper as a process, fake tools (tests/blackbox.py)
FOAMY_HELPER='["bin/aarch64/foamy-audio-helper"]' python3 -I -m unittest discover -s tests -p 'test_*.py'   # via qemu binfmt
bash tests/kit-check.sh
python3 -I tests/runtime.py   # offscreen on the installed 4.5 shell; needs foamy-kit (FOAMY_KIT)
```

The helper is Rust (`native/`, its contract at the top of
`native/src/main.rs`); the committed binaries are built with the build tool in
`kit/native/` and must match `native/native.pin`. After changing it (rustup with the toolchain
in `rust-toolchain.toml`, `file`, and qemu-user binfmt for the aarch64 tests):

```sh
kit/native/build-native.sh . --test   # fmt, clippy, cargo tests
kit/native/build-native.sh .          # both arches, native.pin
kit/native/build-native.sh . --verify # clean rebuild is byte-identical
```

Run cargo yourself only with `CARGO_TARGET_DIR` outside the plugin (e.g.
`~/.cache/foamy-native/foamy-audio`): the shell hot-reloads plugin folders.
The tests only ever run fake `pactl`, `avahi-browse`, `ip`, `pw-record` and
`wl-copy`. The RAOP module directory is replaced by a fake inside a private
user and mount namespace. In the same kind of namespace `pkexec`, `sudo`,
`ufw` and the other elevation and firewall tools are replaced by traps: a
test fails if the helper calls one.

`preview/Preview.qml` holds mock states for the kit's screenshot harness.

## License

Licensed under [MIT](LICENSE). Omarchy and Lucide notices are in
[LICENSE-OMARCHY](LICENSE-OMARCHY) and [LICENSE-LUCIDE](LICENSE-LUCIDE).

Provided **as is**, without warranty or guaranteed support. Use at your own risk.
