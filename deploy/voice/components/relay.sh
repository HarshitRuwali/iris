# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The voice relay and everything it loads from beside itself. Sourced by deploy/voice/install.sh;
# the format is in deploy/voice/components/README.md.
summary="iris-voice-relay and its Python modules, aliases, morning brief, latency report, Spotify search, phone endpoint, iris-brain (loaded only with IRIS_BRAIN=1), their units and timer"
r=services/iris-voice-relay
files=(
  "0755 $r/iris_voice_relay.py bin/iris-voice-relay"
  # The relay loads these from beside itself.
  "0644 $r/iris_intents.py bin/iris_intents.py"
  "0644 $r/aliases.json bin/aliases.json"
  "0644 $r/iris_weather.py bin/iris_weather.py"
  "0644 $r/iris_speaker.py bin/iris_speaker.py"
  "0644 $r/iris_work.py bin/iris_work.py"
  "0644 $r/iris_repair.py bin/iris_repair.py"
  "0644 $r/iris_claude.py bin/iris_claude.py"
  "0755 $r/iris_morning.py bin/iris-morning"
  "0755 $r/iris_latency.py bin/iris-latency"
  "0755 $r/iris_spotify_search.py bin/iris_spotify_search.py"
  # The phone endpoint: the relay loads iris_phone.py from beside itself, and iris-phone (the
  # same file, run by name) manages the device tokens.
  "0644 $r/iris_phone.py bin/iris_phone.py"
  "0755 $r/iris_phone.py bin/iris-phone"
  "0644 deploy/voice/iris-voice-relay.service units/iris-voice-relay.service"
  # The weekday morning brief: installed, never enabled here.
  "0644 deploy/voice/iris-morning.service units/iris-morning.service"
  "0644 deploy/voice/iris-morning.timer units/iris-morning.timer"
)
unset r
restart=(iris-voice-relay.service)
# iris-judge matches commands with the same iris_intents.py and aliases.json.
restart_if_active=(iris-judge.service)

# iris-brain: a package the relay loads by path only when IRIS_BRAIN=1 (off by default), so it
# goes to its own folder (IRIS_BRAIN_DIR) and is not a plain `files` copy. A file is copied only
# when it differs, and a skill removed from the checkout is removed from the folder, so a second
# run plans nothing. Nothing is restarted for it: the relay reads it at start.
post() {
  local brain_dir="${IRIS_BRAIN_DIR:-$HOME/.local/share/iris-brain}" f old
  [ -d "$brain_dir/skills" ] || run install -d "$brain_dir" "$brain_dir/skills"
  for f in services/iris-brain/*.py services/iris-brain/skills/*.py; do
    cmp -s "$f" "$brain_dir/${f#services/iris-brain/}" \
      || run install -m 0644 "$f" "$brain_dir/${f#services/iris-brain/}"
  done
  for old in "$brain_dir"/skills/*.py; do
    [ -e "$old" ] || continue
    [ -e "services/iris-brain/skills/$(basename "$old")" ] || run rm -f "$old"
  done
}

next_steps() {
  cat <<NEXT
  Acknowledgement, "on it" and per-tool clips in $data_dir/ack, $data_dir/working and
  $data_dir/progress:
    deploy/voice/make-clips.sh <tts-bin> <kokoro-model-dir>
  The Matrix room id in $data_dir/voice-notes-room (one line, the room id):
    deploy/voice/create-voice-notes-room.py --apply
  Start the services (once; the EMEET firmware hangs on rapid stream open/close):
    systemctl --user enable --now iris-tts iris-listen iris-voice-relay
  Check: systemctl --user status iris-tts iris-listen iris-voice-relay

  Morning brief (weekdays at 09:00; see "Morning brief" in docs/voice/morning-brief.md):
    install -d -m 0700 ~/.config/iris
    [ -e ~/.config/iris/env ] || install -m 0600 deploy/voice/iris.env.example ~/.config/iris/env
    (uncomment IRIS_WEATHER_LATLON and IRIS_PLACE and put your place in them; the relay reads
    the same file for its weather report)
    systemctl --user enable --now iris-morning.timer
    iris-morning --dry-run       (prints today's brief)

  Phone endpoint (127.0.0.1:8651, off with IRIS_PHONE_PORT=0; see docs/voice/phone.md):
    iris-phone add <device-name>    (prints the device's token once; only its hash is kept)
    systemctl --user restart iris-voice-relay    (loads iris_phone.py and starts the recogniser)
NEXT
}
