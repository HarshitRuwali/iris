#!/usr/bin/env bash
# fleet_failover.sh: move Iris's Matrix connection between the desk box and ubuntu-dev.
#
# Runs ON ubuntu-dev (the worker). Since the 2026-10-10 cutover Iris lives on the box
# and ubuntu-dev runs the worker (argus), which also posts as the delivery bot. If the box is down,
# `to-ubuntu-dev` brings Iris up here from a snapshot of the pre-cutover layout;
# `to-box` puts the worker back and restarts Iris on the box. One Matrix adapter for
# @iris at a time, always: each direction stops the other side's gateway first.
#
# Usage:
#   fleet_failover.sh snapshot       save the current worker files as the "worker" snapshot
#   fleet_failover.sh to-ubuntu-dev  rollback: Iris answers from ubuntu-dev (box gateway stopped)
#   fleet_failover.sh to-box         forward: worker back on ubuntu-dev, Iris back on the box
#   fleet_failover.sh status         which side holds @iris's HERMES device right now
#
# Snapshots (owner-only, same user as ~/.hermes/.env):
#   ~/.hermes/failover/iris/{.env,config.yaml,SOUL.md}    Iris-on-ubuntu-dev layout (seeded
#       from the pre-cutover backups; refresh by hand if her identity changes)
#   ~/.hermes/failover/worker/{.env,config.yaml,SOUL.md}  the worker layout (`snapshot`)
#
# Known limit: if the box is unreachable during `to-ubuntu-dev`, its gateway cannot be
# stopped. When the box comes back its gateway starts on boot and two @iris pollers
# exist until `to-box` is run. Run `to-box` as soon as the box is reachable.
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
SNAP="$HERMES_HOME/failover"
BOX_SSH="${BOX_SSH:-sp00f@100.71.146.71}"
BOX_HOME="${BOX_HOME:-/home/sp00f/.hermes}"
PY="$HERMES_HOME/hermes-agent/venv/bin/python"
WATCHDOG="$HERMES_HOME/scripts/matrix_watchdog.py"
FILES=(.env config.yaml SOUL.md)

log() { printf '[failover] %s\n' "$*"; }
die() { log "$*" >&2; exit 1; }

box() { timeout 60 ssh -o BatchMode=yes -o ConnectTimeout=8 "$BOX_SSH" "$@"; }
box_reachable() { timeout 15 ssh -o BatchMode=yes -o ConnectTimeout=8 "$BOX_SSH" true 2>/dev/null; }

save_snapshot() { # name
    local dir="$SNAP/$1"
    mkdir -p "$dir" && chmod 700 "$SNAP" "$dir"
    for f in "${FILES[@]}"; do cp -p "$HERMES_HOME/$f" "$dir/$f"; done
    chmod 600 "$dir"/.env
    log "saved $1 snapshot to $dir"
}

restore_snapshot() { # name
    local dir="$SNAP/$1"
    for f in "${FILES[@]}"; do [ -f "$dir/$f" ] || die "snapshot $1 is missing $f"; done
    local ts; ts=$(date -u +%Y%m%d_%H%M%S)
    for f in "${FILES[@]}"; do
        cp -p "$HERMES_HOME/$f" "$HERMES_HOME/$f.bak.failover-$ts"
        cp -p "$dir/$f" "$HERMES_HOME/$f"
    done
    chmod 600 "$HERMES_HOME/.env" "$HERMES_HOME"/.env.bak.failover-*
    log "restored $1 snapshot (previous files kept as *.bak.failover-$ts)"
}

local_gateway() { # start|stop
    systemctl --user "$1" hermes-matrix-watchdog.timer hermes-gateway.service
    log "ubuntu-dev gateway: $1 -> $(systemctl --user is-active hermes-gateway.service || true)"
}

box_gateway() { # start|stop
    if box_reachable; then
        box "systemctl --user $1 hermes-matrix-watchdog.timer hermes-gateway.service; systemctl --user is-active hermes-gateway.service || true" \
            | sed 's/^/[failover] box gateway: /'
    else
        log "WARNING: box unreachable; could not $1 its gateway (see 'Known limit' in the header)"
        [ "$1" = "start" ] && return 1
    fi
    return 0
}

probe_local() { "$PY" "$WATCHDOG" --dry-run; }
probe_box() { box "HERMES_HOME=$BOX_HOME python3 $BOX_HOME/scripts/matrix_watchdog.py --dry-run"; }

cmd="${1:-}"
case "$cmd" in
snapshot)
    save_snapshot worker ;;
to-ubuntu-dev)
    [ -f "$SNAP/iris/.env" ] || die "no Iris snapshot at $SNAP/iris; seed it first (see header)"
    box_gateway stop || true
    local_gateway stop
    save_snapshot worker
    restore_snapshot iris
    local_gateway start
    sleep 25
    probe_local | sed 's/^/[failover] /'
    log "Iris now answers from ubuntu-dev. Run 'to-box' when the box is back." ;;
to-box)
    [ -f "$SNAP/worker/.env" ] || die "no worker snapshot at $SNAP/worker"
    local_gateway stop
    restore_snapshot worker
    box_gateway start || die "box gateway did not start; ubuntu-dev left stopped with the worker files in place"
    sleep 25
    probe_box | sed 's/^/[failover] box: /'
    local_gateway start
    sleep 20
    probe_local | sed 's/^/[failover] ubuntu-dev: /'
    command -v hermes-fleet >/dev/null && hermes-fleet status | sed 's/^/[failover] /'
    log "Iris back on the box, worker back on ubuntu-dev." ;;
status)
    log "ubuntu-dev: $(grep -E '^MATRIX_USER_ID=' "$HERMES_HOME/.env" | cut -d= -f2) ($(systemctl --user is-active hermes-gateway.service || true))"
    probe_local | sed 's/^/[failover] ubuntu-dev: /' || true
    if box_reachable; then
        log "box: $(box "grep -E '^MATRIX_USER_ID=' $BOX_HOME/.env | cut -d= -f2; systemctl --user is-active hermes-gateway.service || true" | tr '\n' ' ')"
        probe_box | sed 's/^/[failover] box: /' || true
    else
        log "box: unreachable"
    fi ;;
*)
    sed -n '2,/^set -euo/p' "$0" | grep '^#' | sed 's/^# \{0,1\}//'; exit 64 ;;
esac
