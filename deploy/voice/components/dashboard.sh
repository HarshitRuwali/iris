# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The owner's web dashboard: the program, the modules it loads from beside itself and its unit.
# Sourced by deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="iris-dashboard (the owner's web dashboard) and iris-dashboard.service (installed, never enabled)"
files=("0755 services/iris-dashboard/iris_dashboard.py bin/iris-dashboard")
for f in services/iris-dashboard/iris_dash_*.py; do
  files+=("0644 $f bin/$(basename "$f")")
done
unset f
files+=("0644 deploy/voice/iris-dashboard.service units/iris-dashboard.service")

next_steps() {
  cat <<'NEXT'
  Dashboard (once; see "Dashboard" in docs/voice/dashboard.md):
    iris-dashboard --init        (writes ~/.config/iris/dashboard.json from tailscale status)
    systemctl --user enable --now iris-dashboard
    tailscale serve --bg --set-path /dash http://127.0.0.1:8660
    then open https://<this machine>.<tailnet>.ts.net/dash from any device of yours
NEXT
}
