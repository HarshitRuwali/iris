# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-autodeploy (deploys origin/master once CI is green and the voice loop is idle), its
# service and timer (installed, never enabled). Sourced by deploy/voice/install.sh; the format is
# in deploy/voice/components/README.md.
#
# It runs commands from this component's siblings (iris-deploy-check, iris-matrix-send), which
# `install.sh all` installs. The timer is never restarted by an install.
summary="iris-autodeploy (deploys origin/master after CI is green, when the voice loop is idle), its service and timer (installed, never enabled)"
cargo=(iris-autodeploy)
files=(
  "0755 @target/release/iris-autodeploy bin/iris-autodeploy"
  "0644 deploy/voice/iris-autodeploy.service units/iris-autodeploy.service"
  "0644 deploy/voice/iris-autodeploy.timer units/iris-autodeploy.timer"
)

next_steps() {
  cat <<'NEXT'
  Auto-deploy (a tick every 5 minutes; see docs/voice/autodeploy.md):
    git worktree add <path> master     (the deploy checkout: its own clean worktree on master, never edited by hand)
    add IRIS_DEPLOY_CHECKOUT=<path> to ~/.config/iris/env
    iris-autodeploy status             (what is deployed, what origin/master is, what CI says)
    iris-autodeploy tick --dry-run     (decides and says what it would do; changes nothing)
    systemctl --user enable --now iris-autodeploy.timer
    iris-autodeploy pause              (stops deploys until "iris-autodeploy resume")
NEXT
}
