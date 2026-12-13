# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The desk speaker's volume rule and the module that reads its hardware level. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
#
# The WirePlumber rule makes the EMEET OfficeCore M0 Plus do its volume in software (its USB mixer
# reports a bogus dB range, so any sink volume under 100 % set the hardware level to 0). The
# installer never restarts WirePlumber: it carries every audio stream, and the listener drops
# with it. iris_speaker.py is the module the relay, iris-notify and iris-deploy-check read the
# card's mixer with; the relay and notify components install the same file to the same place.
summary="the EMEET speaker's soft-volume WirePlumber rule and iris_speaker.py (reads the card's hardware level)"
files=(
  "0644 deploy/voice/wireplumber/51-emeet-soft-volume.conf wireplumber/51-emeet-soft-volume.conf"
  "0644 services/iris-voice-relay/iris_speaker.py bin/iris_speaker.py"
)

next_steps() {
  cat <<'NEXT'
  Speaker volume rule (once, for an EMEET OfficeCore M0 Plus; see "Speaker" in docs/voice/operations.md):
    systemctl --user restart wireplumber
  WirePlumber reads the rule only when it starts. The restart drops every audio stream, so the
  listener (iris-listen) exits and systemd brings it back by itself within about 30 s. Do it when
  nobody is talking to her. Check afterwards: wpctl inspect <the EMEET card's device id> shows
  api.alsa.soft-mixer = "true", and iris-deploy-check reports the speaker as passing.
NEXT
}
