#!/usr/bin/env bash
# Install the Iris voice loop on the box from this checkout.
#
# Builds iris-listen and iris-tts, then copies the binaries, the relay, iris-learn, the keywords, hotwords
# and BPE vocabulary files, the Soloist helpers, the systemd user units, the Hermes skills
# (iris-background, t3-code, iris-lamp) and Iris's runbook (the docs/voice/ pages joined) into place and
# reloads systemd. It never starts or restarts a service unless --restart is given (iris-lamp
# only when it is already running), and never enables one (the Iris memory timers included).
# See docs/voice/install.md for the full setup.
set -euo pipefail

usage() {
  cat <<'USAGE'
usage: deploy/voice/install.sh [--dry-run] [--restart] [--help]

  --dry-run   print every command instead of running it
  --restart   restart iris-tts, iris-listen and iris-voice-relay after installing (and
              iris-lamp, when it is running)
  --help      show this text

Installs, for the current user:
  ~/.local/bin/iris-listen             (cargo build --release -p iris-listen)
  ~/.local/bin/iris-corpus             (the same build, bin iris-corpus: the speech corpus collector)
  ~/.local/bin/iris-tts                (cargo build --release -p iris-tts, the Kokoro speech server)
  ~/.local/bin/iris-voice-relay        (services/iris-voice-relay/iris_voice_relay.py)
  ~/.local/bin/iris_intents.py         (services/iris-voice-relay/iris_intents.py, the relay loads it from beside itself)
  ~/.local/bin/iris_weather.py         (services/iris-voice-relay/iris_weather.py, the weather for the relay and the brief)
  ~/.local/bin/iris_work.py            (services/iris-voice-relay/iris_work.py, the work mark's rules; also copied into the iris-background skill)
  ~/.local/bin/iris-morning            (services/iris-voice-relay/iris_morning.py, the weekday morning brief)
  ~/.local/bin/iris-latency            (services/iris-voice-relay/iris_latency.py, the P50 and P95 report of the relay's latency lines)
  ~/.local/bin/iris-memory             (services/iris-memory/iris_memory_cli.py, Iris's own memory: CLI, writer, MCP server)
  ~/.local/bin/iris_memory/            (services/iris-memory/iris_memory/, the package the command and the router import)
  ~/.local/share/iris/memory/           (0700, the store memory.db is created in it on first use)
  ~/.local/bin/iris-lamp               (services/iris-lamp/iris_lamp.py, the desk lamp's command and daemon)
  ~/.local/bin/iris-learn              (tools/iris-learn/iris_learn.py, the weekly job that learns misheard commands)
  ~/.local/share/iris/keywords-iris.txt  (the data dir, voice-samples/ and wake-misses/ are created 0700)
  ~/.local/share/iris/hotwords-iris.txt  (hotword for Parakeet, services/iris-listen/data/hotwords-iris.txt)
  ~/.local/share/iris/parakeet-unified-en-0.6b.bpe.vocab  (BPE vocabulary the hotwords are encoded with, the one the unit's BPE_VOCAB names)
  ~/.local/share/iris/parakeet-tdt-0.6b-v3.bpe.vocab  (the previous model's vocabulary, kept for the rollback)
  ~/.local/bin/aliases.json            (services/iris-voice-relay/aliases.json, the spoken-word corrections iris_intents.py reads from beside itself)
  ~/.config/systemd/user/iris-tts.service
  ~/.config/systemd/user/iris-listen.service
  ~/.config/systemd/user/iris-corpus.service  (installed, never enabled here)
  ~/.config/systemd/user/iris-voiceprint.service  (installed, never enabled here; the relay's voiceprint scorer)
  ~/.config/systemd/user/iris-voice-relay.service
  ~/.config/systemd/user/iris-lamp.service  (installed, never enabled here)
  ~/.config/systemd/user/iris-morning.service, iris-morning.timer  (installed, never enabled here)
  ~/.config/systemd/user/iris-learn.service, iris-learn.timer  (installed, never enabled here)
  ~/.local/bin/soloist-set-key         (deploy/voice/soloist/soloist-set-key.sh)
  ~/.local/bin/soloist-update          (deploy/voice/soloist/soloist-update.sh)
  ~/.config/systemd/user/iris-memory.service, iris-memory.timer,
  iris-memory-summarise.service, iris-memory-summarise.timer  (installed, never enabled here)
  ~/.local/bin/soloist-watchdog        (deploy/voice/soloist/soloist-watchdog.sh)
  ~/.config/systemd/user/soloist.service, soloist-update.service, soloist-update.timer,
                                       soloist-watchdog.service, soloist-watchdog.timer
                                       (installed, never enabled here)
  ~/.hermes/docs/voice-loop.md         (docs/voice/ joined, Iris's runbook)
  ~/.hermes/skills/iris-background/    (hermes/skills/iris-background/: bg_task.py, SKILL.md, NOTICE, and iris_work.py from the relay;
                                       the Hermes skill for background helpers)
  ~/.hermes/skills/t3-code/            (hermes/skills/t3-code/SKILL.md; the Hermes skill that sends
                                       coding work to T3 Code, see docs/hermes-t3code.md)
  ~/.hermes/skills/iris-lamp/          (hermes/skills/iris-lamp/SKILL.md; the Hermes skill for
                                       free-form lamp requests, it runs iris-lamp)
  ~/.local/bin/t3-mcp-login            (deploy/hermes/t3-mcp-login.sh, signs Hermes in to T3 Code)
  ~/.local/bin/t3-links-renew          (deploy/hermes/t3-links-renew.py, renews T3 links to other
                                       machines and the Hermes sign-in before they lapse)
  ~/.config/systemd/user/t3-links-renew.service, t3-links-renew.timer
                                       (installed, never enabled here)
  ~/.hermes/plugins/matrix-outbox/     (hermes/plugins/matrix-outbox/: __init__.py, plugin.yaml; the
                                       gateway plugin that posts to Matrix, enabled by hand)
  ~/.local/bin/iris-matrix-send        (hermes/plugins/matrix-outbox/iris_matrix_send.py, the client
                                       every Matrix post goes through; never `hermes send`)
  ~/.hermes/plugins/work-mark/         (hermes/plugins/work-mark/: __init__.py, plugin.yaml; the plugin
                                       that marks a session as work, so the relay posts it to the
                                       work room; enabled by hand)
USAGE
}

dry=0
restart=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry=1 ;;
    --restart) restart=1 ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

root="$(cd "$(dirname "$0")/../.." && pwd)"
bin_dir="$HOME/.local/bin"
data_dir="$HOME/.local/share/iris"
unit_dir="$HOME/.config/systemd/user"
docs_dir="$HOME/.hermes/docs"
skill_dir="$HOME/.hermes/skills/iris-background"
outbox_dir="${HERMES_HOME:-$HOME/.hermes}/plugins/matrix-outbox"
work_mark_dir="${HERMES_HOME:-$HOME/.hermes}/plugins/work-mark"
t3_skill_dir="$HOME/.hermes/skills/t3-code"
lamp_skill_dir="$HOME/.hermes/skills/iris-lamp"
target_dir="${CARGO_TARGET_DIR:-$root/target}"

# Print the command in --dry-run, run it otherwise.
run() {
  if [ "$dry" -eq 1 ]; then
    echo "+ $*"
  else
    "$@"
  fi
}

need() {
  if [ "$dry" -eq 0 ] && ! command -v "$1" >/dev/null 2>&1; then
    echo "missing required command: $1" >&2
    exit 1
  fi
}

need cargo
need systemctl
need install

# The unit points VAD_MODEL at this file and the listener exits at start without it, so
# say so before anything is installed or restarted.
vad_model="$HOME/Developer/feasibility/models/silero_vad.onnx"
if [ ! -f "$vad_model" ]; then
  echo "warning: $vad_model is missing; iris-listen will not start without it."
  echo "  curl -L -o $vad_model https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
  echo
fi

# The keyword spotter the unit points at is a separate download from the sherpa-onnx release.
# The unit owns the model name and where models live (Environment=M); the sha256 is the one
# GitHub lists for the tarball and is also written in docs/voice/wake.md (a test compares them).
unit="$root/deploy/voice/iris-listen.service"
models_dir="$(sed -n "s|^Environment=M=%h|$HOME|p" "$unit")"
kws_name="$(grep -o 'sherpa-onnx-kws-[A-Za-z0-9._-]*' "$unit" | head -1)"
kws_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/$kws_name.tar.bz2"
kws_sha256="68447f4fbc67e70eee3a93961f36e81e98f47aef73ce7e7ca00885c6cd3616a6"
if [ -n "$models_dir" ] && [ -n "$kws_name" ] && [ ! -d "$models_dir/$kws_name" ]; then
  echo "warning: $models_dir/$kws_name is missing; iris-listen will not start without it."
  echo "  (download steps are under 'Next steps' below)"
  echo
fi

# The recogniser is a separate download too, and its hotword vocabulary has to be installed: the
# listener starts without hotwords when it is missing, which silently drops the name recall. The
# unit names the model directory and BPE_VOCAB; the vocabulary is committed in the repository
# (services/iris-listen/data, written by deploy/voice/make-unified-bpe-vocab.py). The sha256 is
# the one GitHub lists for the tarball and is also written in docs/voice/wake.md (a test compares).
asr_name="$(grep '^ExecStart=' "$unit" | grep -o 'sherpa-onnx-nemo-parakeet-[A-Za-z0-9._-]*' | tail -1)"
asr_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/$asr_name.tar.bz2"
asr_sha256="99f63605b3a85a54c250c0869670a687b7d6598a47bf2421515e1f839a76e150"
bpe_vocab="$(sed -n 's|^Environment=BPE_VOCAB=%h/.local/share/iris/||p' "$unit")"
if [ -z "$bpe_vocab" ] || [ ! -f "$root/services/iris-listen/data/$bpe_vocab" ]; then
  echo "error: the unit's BPE_VOCAB (${bpe_vocab:-not set}) is not in services/iris-listen/data; run deploy/voice/make-unified-bpe-vocab.py"
  exit 1
fi
if [ -n "$models_dir" ] && [ -n "$asr_name" ] && [ ! -d "$models_dir/$asr_name" ]; then
  echo "warning: $models_dir/$asr_name is missing; iris-listen will not start without it."
  echo "  (download steps are under 'Next steps' below)"
  echo
fi

# The unit's Environment=IRIS_TTS_MODEL line is the one place the Kokoro model directory is
# written; iris-tts exits at start without it and systemd keeps retrying, so say so before
# anything is installed or restarted.
tts_model="$(sed -n "s|^Environment=IRIS_TTS_MODEL=%h|$HOME|p" "$root/deploy/voice/iris-tts.service")"
if [ -n "$tts_model" ] && [ ! -d "$tts_model" ]; then
  echo "warning: $tts_model is missing; iris-tts will not start without the Kokoro model."
  echo "  (or point the unit at another copy: systemctl --user edit iris-tts)"
  echo
fi

cd "$root"
run cargo build --release -p iris-listen -p iris-tts
run install -d "$bin_dir" "$unit_dir"
# Recordings of his voice live under the data dir: private to this user.
run install -d -m 0700 "$data_dir" "$data_dir/voice-samples" "$data_dir/wake-misses"
run install -m 0755 "$target_dir/release/iris-listen" "$bin_dir/iris-listen"
run install -m 0755 "$target_dir/release/iris-corpus" "$bin_dir/iris-corpus"
run install -m 0755 "$target_dir/release/iris-tts" "$bin_dir/iris-tts"
run install -m 0755 services/iris-voice-relay/iris_voice_relay.py "$bin_dir/iris-voice-relay"
run install -m 0644 services/iris-voice-relay/iris_intents.py "$bin_dir/iris_intents.py"
run install -m 0644 services/iris-voice-relay/aliases.json "$bin_dir/aliases.json"
run install -m 0644 services/iris-voice-relay/iris_weather.py "$bin_dir/iris_weather.py"
run install -m 0644 services/iris-voice-relay/iris_work.py "$bin_dir/iris_work.py"
run install -m 0755 services/iris-voice-relay/iris_morning.py "$bin_dir/iris-morning"
run install -m 0755 services/iris-voice-relay/iris_latency.py "$bin_dir/iris-latency"
run install -m 0755 services/iris-voice-relay/iris_spotify_search.py "$bin_dir/iris_spotify_search.py"
run install -m 0755 services/iris-lamp/iris_lamp.py "$bin_dir/iris-lamp"
# iris-learn writes aliases.learned.json to the data directory ($data_dir), not beside the
# commands. It is data, not part of the install: nothing here copies or overwrites it, so an
# upgrade keeps what was learned.
run install -m 0755 tools/iris-learn/iris_learn.py "$bin_dir/iris-learn"
run install -m 0644 services/iris-listen/data/keywords-iris.txt "$data_dir/keywords-iris.txt"
run install -m 0644 services/iris-listen/data/hotwords-iris.txt "$data_dir/hotwords-iris.txt"
run install -m 0644 services/iris-listen/data/parakeet-unified-en-0.6b.bpe.vocab "$data_dir/parakeet-unified-en-0.6b.bpe.vocab"
run install -m 0644 services/iris-listen/data/parakeet-tdt-0.6b-v3.bpe.vocab "$data_dir/parakeet-tdt-0.6b-v3.bpe.vocab"
run install -m 0644 deploy/voice/iris-tts.service "$unit_dir/iris-tts.service"
run install -m 0644 deploy/voice/iris-listen.service "$unit_dir/iris-listen.service"
# The speech corpus collector: installed, never enabled here (see "Speech corpus" in docs/voice/corpus-and-eval.md).
run install -m 0644 deploy/voice/iris-corpus.service "$unit_dir/iris-corpus.service"
# The voiceprint scorer the relay asks in a busy room (see "The voiceprint gate").
run install -m 0644 deploy/voice/iris-voiceprint.service "$unit_dir/iris-voiceprint.service"
run install -m 0644 deploy/voice/iris-voice-relay.service "$unit_dir/iris-voice-relay.service"
run install -m 0644 deploy/voice/iris-lamp.service "$unit_dir/iris-lamp.service"
run install -m 0644 deploy/voice/iris-morning.service "$unit_dir/iris-morning.service"
run install -m 0644 deploy/voice/iris-morning.timer "$unit_dir/iris-morning.timer"
# Iris's own memory: the command, its package and the writer and summary units. The store is
# private to this user. The timers are installed, never enabled here (see the next steps).
run install -d "$bin_dir/iris_memory"
run install -d -m 0700 "$data_dir/memory"
run install -m 0755 services/iris-memory/iris_memory_cli.py "$bin_dir/iris-memory"
for f in services/iris-memory/iris_memory/*.py services/iris-memory/iris_memory/seed.json; do
  run install -m 0644 "$f" "$bin_dir/iris_memory/$(basename "$f")"
done
run install -m 0644 deploy/voice/iris-memory.service "$unit_dir/iris-memory.service"
run install -m 0644 deploy/voice/iris-memory.timer "$unit_dir/iris-memory.timer"
run install -m 0644 deploy/voice/iris-memory-summarise.service "$unit_dir/iris-memory-summarise.service"
run install -m 0644 deploy/voice/iris-memory-summarise.timer "$unit_dir/iris-memory-summarise.timer"
run install -m 0644 deploy/voice/iris-learn.service "$unit_dir/iris-learn.service"
run install -m 0644 deploy/voice/iris-learn.timer "$unit_dir/iris-learn.timer"
# Music: the Spotify Soloist speaker, its key helper, its daily updater (the restart waits while a track plays) and its
# watchdog (restarts it when it stops answering). Installed, never
# enabled here; the speaker needs its API key and a one-time pairing first.
run install -m 0755 deploy/voice/soloist/soloist-set-key.sh "$bin_dir/soloist-set-key"
run install -m 0755 deploy/voice/soloist/soloist-update.sh "$bin_dir/soloist-update"
run install -m 0755 deploy/voice/soloist/soloist-watchdog.sh "$bin_dir/soloist-watchdog"
run install -m 0644 deploy/voice/soloist/soloist.service "$unit_dir/soloist.service"
run install -m 0644 deploy/voice/soloist/soloist-update.service "$unit_dir/soloist-update.service"
run install -m 0644 deploy/voice/soloist/soloist-update.timer "$unit_dir/soloist-update.timer"
run install -m 0644 deploy/voice/soloist/soloist-watchdog.service "$unit_dir/soloist-watchdog.service"
run install -m 0644 deploy/voice/soloist/soloist-watchdog.timer "$unit_dir/soloist-watchdog.timer"
# Iris's runbook on the box is this checkout's docs/voice/ pages joined in the order
# docs/voice/index.md links them, never a hand copy that goes stale. Links to another page
# become in-page links, since the pages are one file here. It is written beside the target
# and moved into place, so a reader never sees half of it.
voice_docs_joined() {
  cat docs/voice/index.md
  grep -oE '\]\([a-z/-]+\.md\)' docs/voice/index.md | sed -E 's/^\]\(//; s/\)$//' | while read -r page; do
    echo
    cat "docs/voice/$page"
  done | sed -E 's/\]\(([a-z-]+\/)?[a-z-]+\.md#/](#/g'
}
run install -d "$docs_dir"
if [ "$dry" -eq 1 ]; then
  echo "+ join docs/voice/index.md and the pages it links, in order > $docs_dir/.voice-loop.md.tmp"
else
  voice_docs_joined >"$docs_dir/.voice-loop.md.tmp"
  chmod 0644 "$docs_dir/.voice-loop.md.tmp"
fi
run mv -f "$docs_dir/.voice-loop.md.tmp" "$docs_dir/voice-loop.md"
# The background-helper skill: Hermes reads SKILL.md, and the model runs bg_task.py from this
# directory. NOTICE carries the licence of the code bg_task.py is adapted from.
run install -d "$skill_dir"
run install -m 0755 hermes/skills/iris-background/bg_task.py "$skill_dir/bg_task.py"
run install -m 0644 hermes/skills/iris-background/SKILL.md "$skill_dir/SKILL.md"
run install -m 0644 hermes/skills/iris-background/NOTICE "$skill_dir/NOTICE"
# bg_task.py loads the work mark's rules from beside itself: the relay's own copy of the file.
run install -m 0644 services/iris-voice-relay/iris_work.py "$skill_dir/iris_work.py"
# The T3 Code skill: when and how Hermes starts and follows coding work in T3 Code
# (docs/hermes-t3code.md explains the connection it uses).
run install -d "$t3_skill_dir"
run install -m 0644 hermes/skills/t3-code/SKILL.md "$t3_skill_dir/SKILL.md"
# The lamp skill: free-form lamp requests ("make it look like a sunset") run the iris-lamp
# command installed above.
run install -d "$lamp_skill_dir"
run install -m 0644 hermes/skills/iris-lamp/SKILL.md "$lamp_skill_dir/SKILL.md"
# T3 access lasts 30 days: the sign-in helper and the daily renewal of links and sign-in
# (docs/hermes-t3code.md, "Linked machines" and "Renew"). Installed, never enabled here.
run install -m 0755 deploy/hermes/t3-mcp-login.sh "$bin_dir/t3-mcp-login"
run install -m 0755 deploy/hermes/t3-links-renew.py "$bin_dir/t3-links-renew"
run install -m 0644 deploy/hermes/t3-links-renew.service "$unit_dir/t3-links-renew.service"
run install -m 0644 deploy/hermes/t3-links-renew.timer "$unit_dir/t3-links-renew.timer"
# The Matrix outbox: a gateway plugin that serves a socket, and the client that writes to it.
# One-shot `hermes send` shares the gateway's encryption device and corrupts it (see
# "Matrix sends" in docs/voice/matrix-sends.md). The plugin is not enabled here; see the next steps.
run install -d "$outbox_dir"
run install -m 0644 hermes/plugins/matrix-outbox/__init__.py "$outbox_dir/__init__.py"
run install -m 0644 hermes/plugins/matrix-outbox/plugin.yaml "$outbox_dir/plugin.yaml"
run install -m 0755 hermes/plugins/matrix-outbox/iris_matrix_send.py "$bin_dir/iris-matrix-send"
# The work-mark plugin: writes a marker file when a run uses a work tool, which the relay reads
# to post the session to the work room (see "Work room" in docs/voice/work-room.md). Not enabled
# here; see the next steps.
run install -d "$work_mark_dir"
run install -m 0644 hermes/plugins/work-mark/__init__.py "$work_mark_dir/__init__.py"
run install -m 0644 hermes/plugins/work-mark/plugin.yaml "$work_mark_dir/plugin.yaml"
# A power cut once truncated a freshly copied file: flush before anything starts using them.
run sync
run systemctl --user daemon-reload

echo
if [ "$restart" -eq 1 ]; then
  run systemctl --user restart iris-tts.service iris-listen.service iris-voice-relay.service
  # The lamp daemon is only restarted when it runs: it holds the Bluetooth link, and a
  # restart makes the next command wait for a reconnect (up to about 25 s).
  if systemctl --user is-active --quiet iris-lamp.service 2>/dev/null; then
    run systemctl --user restart iris-lamp.service
  fi
fi
if [ "$dry" -eq 1 ]; then
  echo "Dry run: nothing was changed."
elif [ "$restart" -eq 1 ]; then
  echo "Installed and restarted iris-tts, iris-listen and iris-voice-relay."
else
  echo "Installed. Nothing was started or restarted (--restart does that)."
fi
echo "Runbook for Iris (the docs/voice/ pages joined): $docs_dir/voice-loop.md"

cat <<NEXT
Next steps (the same order as docs/voice/install.md):
  1. The speech models are read from $models_dir (Environment=M in
     iris-listen.service): Parakeet Unified ($asr_name), silero_vad.onnx for VAD_MODEL and the
     keyword spotter $kws_name. Override the directory with:
     systemctl --user edit iris-listen
     The recogniser, if it is not there yet (official sherpa-onnx release, checked against its sha256):
       curl -L -o /tmp/$asr_name.tar.bz2 $asr_url
       echo "$asr_sha256  /tmp/$asr_name.tar.bz2" | sha256sum -c -
       tar -xjf /tmp/$asr_name.tar.bz2 -C $models_dir
     The spotter, if it is not there yet (official sherpa-onnx release, checked against its sha256):
       curl -L -o /tmp/$kws_name.tar.bz2 $kws_url
       echo "$kws_sha256  /tmp/$kws_name.tar.bz2" | sha256sum -c -
       tar -xjf /tmp/$kws_name.tar.bz2 -C $models_dir
     Hotword boosting and KWS_MODE=shadow are on in the unit; see "Wake detection" in
     docs/voice/wake.md for what to read in the journal and when to switch to enforce.
     iris-tts keeps the Kokoro model loaded (Environment=IRIS_TTS_MODEL in
     iris-tts.service); override with: systemctl --user edit iris-tts
  2. Acknowledgement, "on it" and per-tool clips in $data_dir/ack, $data_dir/working and
     $data_dir/progress:
       deploy/voice/make-clips.sh <tts-bin> <kokoro-model-dir>
  3. The Matrix room id in $data_dir/voice-notes-room (one line, the room id):
       deploy/voice/create-voice-notes-room.py --apply
  4. Start the services (once; the EMEET firmware hangs on rapid stream open/close):
       systemctl --user enable --now iris-tts iris-listen iris-voice-relay
  5. Check: systemctl --user status iris-tts iris-listen iris-voice-relay
     and the listener end to end (plays nothing, temporary spool only):
       deploy/voice/smoke-test.sh <tts-bin> <kokoro-model-dir>

Lamp (once; see "Lamp" in docs/voice/lamp.md):
       systemctl --user enable --now iris-lamp       (holds the Bluetooth link; ready in about 25 s)
       iris-lamp status                              (the last commanded state; the lamp cannot report)
       iris-lamp preset warm                         (the lamp itself is the check)

Music (once; see "Music" in docs/voice/music.md):
       soloist-update               (installs the Soloist binary to $bin_dir/soloist)
       soloist-set-key              (paste the Soloist API key; nothing is shown)
       systemctl --user enable --now soloist soloist-update.timer soloist-watchdog.timer
       then pick "Iris" once in a Spotify app on the same network
       hermes plugins install spotify --enable
       hermes tools enable spotify --platform api_server   (and matrix, cli)
       hermes spotify login --client-id <id>               (id of your Spotify developer app)

Work room (optional, once; see "Work room" in docs/voice/work-room.md):
       deploy/hermes/make-work-room.py              (dry run; --apply makes the encrypted room, owner invited)
       deploy/hermes/make-work-room.py --adopt --apply   (or: use the room you made in Element)
       hermes plugins enable work-mark              (marks a run that used a work tool; takes effect
                                                     when the gateway restarts)

Matrix posts (once; see "Matrix sends" in docs/voice/matrix-sends.md):
       hermes plugins enable matrix-outbox
       systemctl --user restart hermes-gateway
       iris-matrix-send -t matrix "test"           (needs the gateway running)

T3 links to other machines (see "Linked machines" in docs/hermes-t3code.md):
       one '<https-url> <ssh-host> [access]' line per machine in ~/.config/iris/t3-links
       t3-links-renew --dry-run --days 31     (shows what it would link or renew)
       t3-links-renew --days 31               (links them now)
       systemctl --user enable --now t3-links-renew.timer

Morning brief (weekdays at 09:00; see "Morning brief" in docs/voice/morning-brief.md):
       install -d -m 0700 ~/.config/iris && cp deploy/voice/iris.env.example ~/.config/iris/env
       (put your place in it; the relay reads the same file for its weather report)
       systemctl --user enable --now iris-morning.timer
       iris-morning --dry-run       (prints today's brief)

Iris memory (once; see "Iris memory" in docs/voice/memory.md and services/iris-memory/README.md):
       iris-memory seed             (the owner-stated facts, a dry run; add --apply to write them)
       iris-memory import-hermes    (Hermes's notes, a dry run; read it before adding --apply)
       iris-memory distill --dry-run   (what the writer would save from recent exchanges)
       systemctl --user enable --now iris-memory.timer iris-memory-summarise.timer

Weekly learning (Fridays at 22:00 Asia/Kolkata; see "Learned aliases" in docs/voice/fast-path.md):
       systemctl --user enable --now iris-learn.timer
       (look first: iris-learn mine --out /tmp/rows.jsonl; iris-learn propose --rows /tmp/rows.jsonl;
        the weekly run applies what it finds, see tools/iris-learn/README.md)

Upgrading later: run this script again with --restart. It restarts the three services
once; never restart iris-listen twice in a row.
NEXT
