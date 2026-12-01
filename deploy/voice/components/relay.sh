# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The voice relay and everything it loads from beside itself. Sourced by deploy/voice/install.sh;
# the format is in deploy/voice/components/README.md.
summary="iris-voice-relay and its Python modules, aliases, morning brief, latency report, Spotify search, their units and timer"
r=services/iris-voice-relay
files=(
  "0755 $r/iris_voice_relay.py bin/iris-voice-relay"
  # The relay loads these from beside itself.
  "0644 $r/iris_intents.py bin/iris_intents.py"
  "0644 $r/aliases.json bin/aliases.json"
  "0644 $r/iris_weather.py bin/iris_weather.py"
  "0644 $r/iris_work.py bin/iris_work.py"
  "0755 $r/iris_morning.py bin/iris-morning"
  "0755 $r/iris_latency.py bin/iris-latency"
  "0755 $r/iris_spotify_search.py bin/iris_spotify_search.py"
  "0644 deploy/voice/iris-voice-relay.service units/iris-voice-relay.service"
  # The weekday morning brief: installed, never enabled here.
  "0644 deploy/voice/iris-morning.service units/iris-morning.service"
  "0644 deploy/voice/iris-morning.timer units/iris-morning.timer"
)
unset r
restart=(iris-voice-relay.service)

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
    install -d -m 0700 ~/.config/iris && cp deploy/voice/iris.env.example ~/.config/iris/env
    (put your place in it; the relay reads the same file for its weather report)
    systemctl --user enable --now iris-morning.timer
    iris-morning --dry-run       (prints today's brief)
NEXT
}
