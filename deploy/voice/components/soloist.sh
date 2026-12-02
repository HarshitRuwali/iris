# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The Spotify Soloist speaker: its key helper, its daily updater (the restart waits while a track
# plays) and its watchdog (restarts it when it stops answering). Sourced by deploy/voice/install.sh;
# the format is in deploy/voice/components/README.md.
summary="Soloist helpers (key, update, watchdog) and the soloist units and timers (installed, never enabled)"
s=deploy/voice/soloist
files=(
  "0755 $s/soloist-set-key.sh bin/soloist-set-key"
  "0755 $s/soloist-update.sh bin/soloist-update"
  "0755 $s/soloist-watchdog.sh bin/soloist-watchdog"
  "0644 $s/soloist.service units/soloist.service"
  "0644 $s/soloist-update.service units/soloist-update.service"
  "0644 $s/soloist-update.timer units/soloist-update.timer"
  "0644 $s/soloist-watchdog.service units/soloist-watchdog.service"
  "0644 $s/soloist-watchdog.timer units/soloist-watchdog.timer"
)
unset s
# No restart set: soloist-update restarts the speaker itself, and only while no track plays.

next_steps() {
  cat <<NEXT
  Music (once; see "Music" in docs/voice/music.md):
    soloist-update               (installs the Soloist binary to $bin_dir/soloist)
    soloist-set-key              (paste the Soloist API key; nothing is shown)
    systemctl --user enable --now soloist soloist-update.timer soloist-watchdog.timer
    then pick "Iris" once in a Spotify app on the same network
    hermes plugins install spotify --enable
    hermes tools enable spotify --platform api_server   (and matrix, cli)
    hermes spotify login --client-id <id>               (id of your Spotify developer app)
NEXT
}
