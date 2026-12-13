# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-notify (proactive notices), the modules it loads from beside itself, its service and timer
# (installed, never enabled). The alerts-log Hermes plugin it reads is installed by the
# hermes-plugins component (a glob), and enabled by hand. Sourced by deploy/voice/install.sh; the
# format is in deploy/voice/components/README.md.
#
# Beside iris-notify sit the relay's modules it loads rather than copies: iris_morning.py (the
# announce writer, which loads iris_weather.py from beside itself), iris_work.py (the work rules)
# and iris_latency.py (the percentiles). The relay component installs the same files to the same
# places, so whichever runs first installs them and the other finds them unchanged.
summary="iris-notify (proactive notices), its modules, service and timer (installed, never enabled)"
r=services/iris-voice-relay
files=(
  "0755 services/iris-notify/iris_notify.py bin/iris-notify"
  "0644 $r/iris_morning.py bin/iris_morning.py"
  "0644 $r/iris_weather.py bin/iris_weather.py"
  "0644 $r/iris_speaker.py bin/iris_speaker.py"
  "0644 $r/iris_work.py bin/iris_work.py"
  "0644 $r/iris_latency.py bin/iris_latency.py"
  "0644 deploy/voice/iris-notify.service units/iris-notify.service"
  "0644 deploy/voice/iris-notify.timer units/iris-notify.timer"
)
for module in services/iris-notify/iris_notify_*.py; do
  files+=("0644 $module bin/$(basename "$module")")
done
unset r module

next_steps() {
  cat <<'NEXT'
  Notifications (see docs/voice/notifications.md; the timer is installed, not enabled):
    systemctl --user enable --now iris-notify.timer
    iris-notify status           (what is on and where a notice goes now)
    iris-notify dry-run          (prints what a pass would speak or post, writes nothing)
    Matrix-only first: put IRIS_NOTIFY_SPEAK=0 in ~/.config/iris/env, remove it to start speaking
    Alerts (optional): deploy/voice/install.sh hermes-plugins copies the alerts-log plugin; enabling it
    needs a gateway restart, so it is your call: hermes plugins enable alerts-log
NEXT
}
