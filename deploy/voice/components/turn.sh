# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-turn (the end-of-turn scorer the listener asks at a pause) and its unit (installed, never
# enabled). Sourced by deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="iris-turn (end-of-turn scorer for the listener) and iris-turn.service (installed, never enabled)"
files=(
  "0755 services/iris-turn/iris_turn.py bin/iris-turn"
  "0644 deploy/voice/iris-turn.service units/iris-turn.service"
)
# It is installed but may be stopped on purpose: a restart touches it only when it is running.
restart_if_active=(iris-turn.service)

next_steps() {
  cat <<'NEXT'
  End-of-turn check (see docs/voice/turn.md):
    deploy/voice/fetch-models.sh smartturn      (the model, checked against its sha256)
    uv run --no-project --python 3.12 --with numpy==2.5.5 --with onnxruntime==1.32.0 python -c pass   (once: caches the two wheels the unit starts with --offline)
    systemctl --user enable --now iris-turn
    then set TURN=1 in iris-listen's environment and restart iris-listen (the check is off unless TURN is set)
NEXT
}
