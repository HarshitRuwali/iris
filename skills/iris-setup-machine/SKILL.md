---
name: iris-setup-machine
description: Checks that a Linux machine can run the Iris voice loop (systemd user services, PipeWire audio, Rust toolchain, Python, tools, disk, memory) and installs what is missing. Use first, before iris-setup-voice, when the person says "set this project up for me".
---
# Set up the machine

This part prepares the machine itself: no Iris file is installed here. When it is done, the
machine has a systemd user manager that keeps running without a login, PipeWire with a
working microphone and speaker chosen, a Rust toolchain that can build the listener and the
speech server, a system Python 3, the small tools the scripts call, and enough disk and
memory for the speech models. It needs no other setup skill first. It is the first core
part: `iris-setup-hermes` needs its Rust toolchain (for `iris-matrix-send`),
`iris-setup-site` writes the two device names it finds into `~/.config/iris/env`, and
`iris-setup-voice` needs all of it. It also owns lingering (step 3): the other skills only
check it and point here.

Follow the ground rules in `skills/iris-setup/RULES.md`.

## Ask the person

Ask these in one round, together with the questions of the other skills.

- **Yes to the root commands** listed under "Needs root" (only the ones the checks show are
  needed). Why: installing packages and a login setting changes the whole machine.
- **Yes to a user-level Rust install** (`rustup`, into `~/.cargo` and `~/.rustup`, no root),
  only when `cargo` is missing or too old. Why: the repo builds with the stable Rust
  toolchain (`rust-toolchain.toml`), which distribution packages often lag behind.
- **Which microphone and which speaker**, only when the listing in step 6 shows more than one
  candidate (a webcam microphone next to a speakerphone, HDMI audio next to a USB speaker).
  Run step 6 before the round of questions so the choice can be offered in it. Show the
  descriptions (`node.description`), not the long node names. Example: "the USB
  speakerphone for both". Stored: `iris-setup-site` writes the two node names into
  `~/.config/iris/env` as `SRC` and `IRIS_SINK`. With exactly one source and one sink, take
  them and say so.
- **Whether the machine should keep the voice loop running while nobody is logged in**
  (the normal case for a desk box). Why: it decides whether user lingering is switched on
  (step 3). Stored: it is a login-manager setting, not a file of the repo. Every user
  timer of the extras (mail, T3 renewal, updates, learning) depends on the same answer.

Not asked here: whether the desk lamp is wanted is one of the extras the person picks in
the entry skill, and its Bluetooth checks belong to `iris-setup-lamp`.

Nothing here is a secret.

## Needs root

Debian and Ubuntu only. Other distributions need their own package names: the repo does not
list any, so find the equivalents of the commands in "Check first" (the C and C++ compiler
and linker, git, curl, ffmpeg, bzip2, Python 3, PipeWire with its command line tools,
WirePlumber) and say in the report that you mapped them yourself.

Run only what the checks show is missing, and only after the person's yes.

```
sudo apt-get update
sudo apt-get install -y build-essential git curl ffmpeg bzip2 python3 pipewire pipewire-bin wireplumber
```

- `build-essential` gives `cc`, `g++` and `make`. The listener and the speech server link
  sherpa-onnx statically, and its build script also links the C++ runtime (`stdc++`), so a
  C++ toolchain is required, not only `cc`.
- `pipewire-bin` is the package that holds `pw-record`, `pw-play` and `pw-dump`;
  `wireplumber` holds `wpctl`. (Verified on a Debian-based system with `dpkg -S`; Ubuntu
  uses the same package names.)
- `tar`, `sha256sum` (coreutils), `install`, `cmp`, `stat`, `sync` and `loginctl` are part of
  every Debian or Ubuntu base system; do not install them separately unless the check says
  a command is missing.

The Bluetooth packages for the lamp are listed in `iris-setup-lamp` under "Needs root", not
here.

Only if the person has no persistent login session and wants the loop to run without one
(step 3). On most systems a user may switch this on for their own account without root; if
the plain command asks for authentication, run it with `sudo`. This is the one place in the
setup that switches lingering on; the other skills only check it:

```
loginctl enable-linger "$(id -un)"
```

Only if `journalctl --user -u iris-listen` later says it could not open any journal file
(this is general systemd behaviour, not something the repo documents):

```
sudo usermod -aG systemd-journal "$(id -un)"
```

(that takes effect at the next login).

## Check first

Run these. Each prints what the machine has; "good" is what lets you skip the step.

Operating system and CPU:

```
. /etc/os-release && echo "$PRETTY_NAME"; uname -m
```

Good: a systemd-based Linux, and `x86_64` or `aarch64`. The sherpa-onnx build script
downloads a prebuilt static library only for those two on Linux (read in its `build.rs`);
on another CPU the build needs `SHERPA_ONNX_LIB_DIR` pointing at a library you built, which
this skill does not cover: stop and tell the person.

The systemd user manager (the units are user units under `~/.config/systemd/user`, wanted by
`default.target`):

```
systemctl --user show-environment >/dev/null && echo "user manager ok"; echo "${XDG_RUNTIME_DIR:-UNSET}"
```

Good: `user manager ok` and a path like `/run/user/1000`. `XDG_RUNTIME_DIR` matters because
the speech server's socket is `%t/iris-tts.sock`, which is that directory. Over SSH it can be
missing; then `export XDG_RUNTIME_DIR=/run/user/$(id -u)` for your commands and say so in
the report.

Lingering (the three voice units are `WantedBy=default.target`, which for a user without
lingering only starts at login and stops at the last logout; the repo's voice docs do not
say this, its other install scripts do):

```
loginctl show-user "$(id -un)" -p Linger --value
```

Good: `yes`. `no` is fine only when the person is always logged in at that machine.

The audio stack (`iris-listen.service` runs `pw-record`, the replies and the clips run
`pw-play`, and the unit waits for the user units `pipewire.service` and
`wireplumber.service`):

```
systemctl --user is-active pipewire wireplumber; command -v pw-record pw-play wpctl pw-dump
```

Good: `active` twice and four paths. A machine with only PulseAudio is not supported by the
units as written; do not try to adapt them, tell the person.

Build tools:

```
cc --version | head -1; g++ --version | head -1; git --version; command -v ffmpeg curl tar bzip2 sha256sum
```

Good: both compilers print a version, and every command is found. `bzip2` is what
`tar -xjf` calls to unpack the model archives (`deploy/voice/fetch-models.sh`); `curl` and
`sha256sum` fetch and check them; `ffmpeg` renders the clips and runs in the smoke test and
the deploy check.

Rust:

```
command -v cargo rustc rustup; cargo --version; rustc --version
```

Good: `cargo` and `rustc` found and recent. The repo pins only `channel = "stable"` with the
`rustfmt` and `clippy` components (`rust-toolchain.toml`) and declares no minimum version,
so a toolchain from a distribution package may be too old for the dependencies: when in
doubt install with `rustup` (step 4). `rustup` reads `rust-toolchain.toml` itself the first
time `cargo` runs in the checkout.

Python (the relay unit runs exactly `/usr/bin/python3`, so a Python from pyenv or similar
does not count):

```
test -x /usr/bin/python3 && /usr/bin/python3 --version
```

Good: a path exists and the version is 3.11 or newer. The repo states no minimum for the
running programs (the relay uses `functools.cache`, which needs 3.9); 3.11 is the lowest
the repo states anywhere, in `tests/layout-test.sh` (`tomllib`), and CI runs the Python
checks on 3.12 and 3.14 (`.github/workflows/ci.yml`). Everything the voice loop installs
uses only the standard library.

Network (the models, the sherpa-onnx library and the Rust toolchain all come from the
internet):

```
curl -fsSI https://github.com | head -1
```

Good: an `HTTP/` status line (200 or a redirect). A failure means the machine cannot reach
GitHub; say so, since models and the first build both need it (a proxy set in the
environment is honoured by `curl` and by the build script).

Disk and memory:

```
df -h --output=avail,target ~ . | cat; free -m | sed -n 2p; nproc
```

Good: at least these free. They come from `deploy/voice/models.tsv` and from one machine's
measurements; the repo states no minimum.

| Need | Amount | Source |
|---|---|---|
| Model downloads | about 890 MB (502 + 33 + 1 + 350 MB in `deploy/voice/models.tsv`, the four `voice` rows), and the largest archive sits next to the models while it unpacks | table |
| Models installed | about 1.1 GB (measured: recogniser 633 MB, keyword spotter 39 MB, Kokoro 384 MB, VAD about 2 MB) | measured |
| sherpa-onnx static library | about 160 MB inside the checkout's `target/` (157 MB measured) | measured |
| Build output of `iris-listen` and `iris-tts` | not measured for these two; the whole workspace with tests was 5.9 GB. Keep at least 4 GB free in the filesystem of the checkout | assumption |
| Memory while running | measured: the listener about 1.0 GB, the speech server about 0.44 GB, the relay about 1.0 GB (it also loads a second Parakeet for the phone endpoint, which `IRIS_PHONE_PORT=0` turns off and `IRIS_PHONE_IDLE_S=600` unloads while the phone is not used). Keep at least 4 GB total, more if other things run | measured, floor is an assumption |

The deploy check loads one more copy of the recogniser for a few seconds.

If the person chose the lamp, run the Bluetooth check of `iris-setup-lamp` ("Check first")
now as well, so that its root commands can go into the one list and a missing `busctl`,
`bluetoothctl` or Bluetooth service is known before the round of questions ends.

## Steps

1. Run every command under "Check first". Write down what is missing. Stop at "unsupported"
   findings (a CPU other than `x86_64` or `aarch64`, no systemd user manager, no PipeWire).
2. List the missing root work to the person once, as the exact commands from "Needs root"
   that apply, and wait for the yes. Then run them. Re-run the checks that failed.
3. Lingering: if the check said `no` and the person wants the loop without a login, run
   `loginctl enable-linger "$(id -un)"` (listed under "Needs root"), then re-run
   `loginctl show-user "$(id -un)" -p Linger --value`; it must print `yes`.
4. Rust: if `cargo` is missing or fails on the repo, and the person said yes, install it for
   the user (no root; this is the official installer from rustup.rs, it edits `~/.cargo`,
   `~/.rustup` and the shell profile):

   ```
   curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable
   . "$HOME/.cargo/env"; cargo --version; rustc --version
   ```

   Good: two version lines. Later commands that need `cargo` (the installer in
   `iris-setup-hermes`, for `iris-matrix-send`, and in `iris-setup-voice` and some extras)
   must run in a shell that has `~/.cargo/bin` on `PATH`: start each such call with
   `. "$HOME/.cargo/env"` when `command -v cargo` finds nothing.
5. `~/.local/bin` must be on `PATH` for the commands the installer drops there:

   ```
   case ":$PATH:" in *":$HOME/.local/bin:"*) echo "on PATH" ;; *) echo "NOT on PATH" ;; esac
   ```

   If it is not, `iris-setup-voice` uses full paths (`~/.local/bin/iris-deploy-check`); say
   in the report that the person's shell needs `~/.local/bin` on `PATH` to use the commands
   by name. Do not edit their shell profile unasked.
6. Pick the microphone and the speaker. List every PipeWire source and sink with the exact
   name the units need (`node.name`), its description and its numeric id:

   ```
   pw-dump | python3 -I -c '
   import json, sys
   for o in json.load(sys.stdin):
       p = (o.get("info") or {}).get("props") or {}
       if o.get("type") == "PipeWire:Interface:Node" and p.get("media.class") in ("Audio/Source", "Audio/Sink"):
           print(o["id"], p["media.class"], p.get("node.name"), "|", p.get("node.description"))
   '
   ```

   Good: at least one `Audio/Source` line (the microphone) and one `Audio/Sink` line (the
   speaker). A monitor of a sink is not a microphone: take only `Audio/Source`. `wpctl
   status` shows the same devices as a tree, and marks the default with `*`.

   How the units use them (read from `deploy/voice/iris-listen.service`,
   `deploy/voice/iris-voice-relay.service`, `docs/voice/config/iris-listen.md` and
   `docs/voice/config/iris-voice-relay.md`). Both are settings in `~/.config/iris/env`, which
   the units load:

   - `SRC`, the microphone's `node.name`: the listener records with
     `pw-record --target "$SRC"` (the speech collector `iris-corpus` too); unset, the
     default source is recorded;
   - `IRIS_SINK`, the speaker's `node.name`: the relay plays every spoken reply on it, and
     the listener plays its acknowledgement clip after a bare "Iris" on it (`ACK_SINK`
     takes the value of `IRIS_SINK`); unset, replies play on the default sink and no
     acknowledgement clip is played at all. A speakerphone whose mixer reports a bogus dB range
     (the EMEET OfficeCore M0 Plus) is silent at any volume under 100 % until
     `deploy/voice/install.sh speaker` has installed its WirePlumber rule and `systemctl --user
     restart wireplumber` was run once (ask first: the listener drops and returns by itself within
     about 30 s); `iris-deploy-check` warns when it is missing;
   - `iris-tts` plays nothing: it only writes WAV files.

   This step only decides the two node names. `iris-setup-site` writes them (step 3 of that
   skill), always both, even when they are today's defaults. If the person has to choose,
   ask using the descriptions. Keep the two node names and the source's numeric id (for
   step 7) for the next skills.
7. Check the chosen microphone is not muted, without changing anything (the id is the first
   column of step 6's listing):

   ```
   wpctl get-volume <source id>
   ```

   Good: `Volume: 1.00` or similar, with no `[MUTED]` after it. If it says `[MUTED]`, do not
   unmute it (the listener never does either, `MIC_UNMUTE_CMD` is deliberately unset): tell
   the person to unmute it and re-run the command. Two limits: a speakerphone's own mute
   button mutes in hardware and shows up here as a normal volume, and only as digital silence
   once the listener runs (it then logs `MIC SILENT` after `MIC_SILENT_S` seconds); and do
   not open a test recording on a speakerphone to check it, because some of them hang when a
   stream is opened and closed quickly (see the rule in `skills/iris-setup/RULES.md`).

## Verify

This fails (exit status 1 and a line per problem) when the machine is not ready. It changes
nothing.

```
fail=0
need() { command -v "$1" >/dev/null 2>&1 || { echo "MISSING command: $1"; fail=1; }; }
for c in git curl tar bzip2 sha256sum ffmpeg cc g++ cargo rustc python3 pw-record pw-play wpctl pw-dump systemctl loginctl install cmp stat sync; do need "$c"; done
[ -x /usr/bin/python3 ] || { echo "MISSING /usr/bin/python3 (the relay unit runs it by this path)"; fail=1; }
/usr/bin/python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || { echo "python3 is older than 3.11"; fail=1; }
case "$(uname -m)" in x86_64 | aarch64) ;; *) echo "unsupported CPU $(uname -m)"; fail=1 ;; esac
systemctl --user show-environment >/dev/null 2>&1 || { echo "no systemd user manager"; fail=1; }
for u in pipewire wireplumber; do systemctl --user is-active --quiet "$u" || { echo "$u is not active"; fail=1; }; done
[ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" = yes ] || echo "WARN: linger is off (fine only if the person is always logged in)"
if [ "$fail" -eq 0 ]; then echo "machine ready"; else echo "machine NOT ready"; false; fi
```

Done when it prints `machine ready` (a linger warning is allowed when the person said so),
the disk and memory table is satisfied, and a microphone and a speaker are chosen and the
microphone is not muted.

## Tell the person

- What was already fine and what you installed (list the packages and whether Rust came
  from `rustup`).
- The microphone and the speaker chosen, by description.
- Whether lingering is on, and what that means for them (the voice loop runs without a
  login, or only while they are logged in).
- Anything skipped, with the reason, and any distribution-specific package you had to guess.
- Whether the microphone is muted right now (and that they have to unmute it themselves).

## When it goes wrong

- **`cargo` builds fail later with a linker error mentioning `stdc++` or `cannot find -lstdc++`**:
  the C++ toolchain is missing. Install `build-essential` (it brings `g++`).
- **`Failed to download sherpa-onnx archive` during the build**: the machine cannot reach
  `https://github.com/k2-fsa/sherpa-onnx/releases/download`. Fix the network or proxy; the
  archive is cached under the checkout's `target/sherpa-onnx-prebuilt` once downloaded, so a
  rebuild does not download it again.
- **`systemctl --user` says `Failed to connect to bus`**: no user session is reachable from
  your shell (common over SSH or in a container). Set `XDG_RUNTIME_DIR=/run/user/$(id -u)`
  and, if needed, `DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus`; if there is no
  user manager at all (`loginctl show-user` fails), lingering must be enabled first.
- **`pipewire` or `wireplumber` is not active**: start the user units
  (`systemctl --user enable --now pipewire wireplumber`) only after telling the person; on a
  desktop session they are normally already running. If they do not exist at all, the audio
  stack is missing: install the packages above.
- **No `Audio/Source` in the listing**: the microphone is not connected, is claimed by
  another session, or WirePlumber has not seen it yet. Do not guess a name: ask the person
  to plug it in, then list again.
- **`wpctl get-volume` prints `[MUTED]`**: the person unmutes it; you never do.
- **`python3` is older than 3.11**: the voice programs may still run (3.9 or newer, read from
  the code, not tested), but the repo's own checks (`tests/layout-test.sh`) will not. Tell the
  person which version they have.
- **Not enough memory**: turn off the relay's phone recogniser later with `IRIS_PHONE_PORT=0`
  in `~/.config/iris/env` (`docs/voice/config/iris-voice-relay.md`; set with the helper of
  `iris-setup-site`, then one relay restart), which saves about one recogniser. For a person who
  uses the phone now and then, `IRIS_PHONE_IDLE_S=600` instead saves it while the phone is quiet.
