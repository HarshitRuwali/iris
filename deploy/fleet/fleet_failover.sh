#!/usr/bin/env bash
# fleet_failover.sh: move Iris's Matrix connection between the desk box and devbox.
#
# Runs ON devbox (the worker). Since the 2026-10-10 cutover Iris lives on the box
# and devbox runs the worker (argus), which also posts as the delivery bot. If the box is down,
# `to-devbox` brings Iris up here from a snapshot of the pre-cutover layout;
# `to-box` puts the worker back and restarts Iris on the box. One Matrix adapter for
# @iris at a time, always: each direction stops the other side's gateway first.
#
# Usage:
#   fleet_failover.sh snapshot       save the current worker files as the "worker" snapshot,
#                                    and pull the box's Matrix crypto store into the Iris snapshot
#   fleet_failover.sh to-devbox      rollback: Iris answers from devbox (box gateway stopped),
#                                    with her Matrix crypto store restored from the Iris snapshot
#   fleet_failover.sh to-box         forward: worker back on devbox, Iris back on the box
#                                    (the box's own crypto store is authoritative, left as is)
#   fleet_failover.sh status         which side holds @iris's HERMES device right now
#
# Settings (environment, no defaults; every subcommand stops with a message when one is unset):
#   BOX_SSH    user@host of the desk box, as `ssh` takes it (for example owner@deskbox)
#   BOX_HOME   the Hermes home on the box (for example /home/owner/.hermes)
#   HERMES_HOME  the Hermes home on devbox (default ~/.hermes)
#
# Snapshots (owner-only, same user as ~/.hermes/.env):
#   ~/.hermes/failover/iris/{.env,config.yaml,SOUL.md}    Iris-on-devbox layout (seeded
#       from the pre-cutover backups; refresh by hand if her identity changes)
#   ~/.hermes/failover/worker/{.env,config.yaml,SOUL.md}  the worker layout (`snapshot`)
#   ~/.hermes/failover/iris/matrix-store/   copy of the box's platforms/matrix/store (device
#       HERMES keys; `snapshot`). Iris runs MATRIX_E2EE_MODE=optional since 2026-10-10, and the
#       adapter refuses E2EE without the keys that match the server, so a failover without this
#       store leaves encrypted rooms silent. Take a fresh `snapshot` while the box is up.
#
# Known limit: if the box is unreachable during `to-devbox`, its gateway cannot be
# stopped. When the box comes back its gateway starts on boot and two @iris pollers
# exist until `to-box` is run. Run `to-box` as soon as the box is reachable.
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
SNAP="$HERMES_HOME/failover"
BOX_SSH="${BOX_SSH:-}"
BOX_HOME="${BOX_HOME:-}"
PY="$HERMES_HOME/hermes-agent/venv/bin/python"
WATCHDOG="$HERMES_HOME/scripts/matrix_watchdog.py"
FILES=(.env config.yaml SOUL.md)
STORE_REL="platforms/matrix/store"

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

# Iris's Matrix crypto store, pulled from the box into the Iris snapshot. crypto.db is a live
# SQLite file in WAL mode, so the box makes the copy with `sqlite3 .backup` (a consistent
# image) instead of us copying files that may be mid-write. Replaced as a whole or not at all.
save_box_store() {
    local dir="$SNAP/iris/matrix-store" tmp
    box_reachable || die "box unreachable; matrix-store snapshot not refreshed"
    mkdir -p "$SNAP/iris" && chmod 700 "$SNAP" "$SNAP/iris"
    tmp=$(mktemp -d "$SNAP/iris/.matrix-store.XXXXXX")
    box bash -s "$BOX_HOME/$STORE_REL" <<'REMOTE' | tar -C "$tmp" -xf - || { rm -rf "$tmp"; die "could not copy the box's matrix store"; }
set -euo pipefail
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
for f in "$1"/*; do
    case "$f" in
    *-wal | *-shm) ;;
    *.db) sqlite3 "$f" ".backup '$out/$(basename "$f")'" ;;
    *) cp -p "$f" "$out/" ;;
    esac
done
tar -C "$out" -cf - .
REMOTE
    [ -s "$tmp/crypto.db" ] || { rm -rf "$tmp"; die "box matrix store has no crypto.db"; }
    head -c 15 "$tmp/crypto.db" | grep -q 'SQLite format 3' || { rm -rf "$tmp"; die "box crypto.db is not a SQLite file"; }
    chmod 700 "$tmp" && find "$tmp" -type f -exec chmod 600 {} +
    rm -rf "$dir" && mv "$tmp" "$dir"
    log "saved box matrix store to $dir"
}

# Put the snapshot's crypto store where devbox's Hermes expects it. A non-empty store already
# there is kept aside. Only `to-devbox` calls this; `to-box` leaves the restored store alone.
restore_store() {
    local src="$SNAP/iris/matrix-store" dst="$HERMES_HOME/$STORE_REL" ts
    if [ ! -s "$src/crypto.db" ]; then
        log "WARNING: no matrix-store snapshot at $src; Iris starts without her crypto keys and encrypted rooms stay silent (run 'snapshot' while the box is up)"
        return 0
    fi
    ts=$(date -u +%Y%m%d_%H%M%S)
    mkdir -p "$(dirname "$dst")"
    if [ -n "$(ls -A "$dst" 2>/dev/null)" ]; then mv "$dst" "$dst.bak.failover-$ts"; fi
    mkdir -p "$dst" && cp -r "$src/." "$dst/"
    chmod 700 "$dst" && find "$dst" -type f -exec chmod 600 {} +
    log "restored Iris's matrix store into $dst (a previous non-empty store is kept as store.bak.failover-$ts)"
}

local_gateway() { # start|stop
    systemctl --user "$1" hermes-matrix-watchdog.timer hermes-gateway.service
    log "devbox gateway: $1 -> $(systemctl --user is-active hermes-gateway.service || true)"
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
snapshot | to-devbox | to-box | status)
    [ -n "$BOX_SSH" ] || die "BOX_SSH is not set (user@host of the desk box, for example owner@deskbox)"
    [ -n "$BOX_HOME" ] || die "BOX_HOME is not set (the box's Hermes home, for example /home/owner/.hermes)" ;;
esac
case "$cmd" in
snapshot)
    save_snapshot worker
    save_box_store ;;
to-devbox)
    [ -f "$SNAP/iris/.env" ] || die "no Iris snapshot at $SNAP/iris; seed it first (see header)"
    grep -Eq '^MATRIX_E2EE_MODE=(optional|required)$' "$SNAP/iris/.env" \
        || log "WARNING: $SNAP/iris/.env has no MATRIX_E2EE_MODE=optional; Element's encrypted DMs would be dropped silently"
    box_gateway stop || true
    local_gateway stop
    save_snapshot worker
    restore_snapshot iris
    restore_store
    local_gateway start
    sleep 25
    probe_local | sed 's/^/[failover] /'
    log "Iris now answers from devbox. Run 'to-box' when the box is back." ;;
to-box)
    [ -f "$SNAP/worker/.env" ] || die "no worker snapshot at $SNAP/worker"
    local_gateway stop
    restore_snapshot worker
    box_gateway start || die "box gateway did not start; devbox left stopped with the worker files in place"
    sleep 25
    probe_box | sed 's/^/[failover] box: /'
    local_gateway start
    sleep 20
    probe_local | sed 's/^/[failover] devbox: /'
    command -v hermes-fleet >/dev/null && hermes-fleet status | sed 's/^/[failover] /'
    log "Iris back on the box, worker back on devbox." ;;
status)
    log "devbox: $(grep -E '^MATRIX_USER_ID=' "$HERMES_HOME/.env" | cut -d= -f2) ($(systemctl --user is-active hermes-gateway.service || true))"
    probe_local | sed 's/^/[failover] devbox: /' || true
    if box_reachable; then
        log "box: $(box "grep -E '^MATRIX_USER_ID=' $BOX_HOME/.env | cut -d= -f2; systemctl --user is-active hermes-gateway.service || true" | tr '\n' ' ')"
        probe_box | sed 's/^/[failover] box: /' || true
    else
        log "box: unreachable"
    fi ;;
*)
    sed -n '2,/^set -euo/p' "$0" | grep '^#' | sed 's/^# \{0,1\}//'; exit 64 ;;
esac
