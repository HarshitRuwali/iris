#!/usr/bin/env bash
# Drives deploy/fleet/hermes-autoupdate/hermes-autoupdate against stub commands
# (hermes, systemctl, journalctl, curl, df, sudo, hermes-fleet) in a throwaway
# HOME, so every branch of the update flow runs without touching a live host:
# no update, a successful update, each way an update or a post-check can fail,
# the disk precondition, --dry-run, the lock, --send-test and the flag errors.
# Set HERMES_AUTOUPDATE_SCRIPT to test a modified copy (mutation testing).
set -u
cd "$(dirname "$0")/.." || exit 1
SCRIPT="${HERMES_AUTOUPDATE_SCRIPT:-$PWD/deploy/fleet/hermes-autoupdate/hermes-autoupdate}"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
export T
# Never reach this machine's real matrix-outbox socket: with it (and the real client on PATH)
# the script would post every test report to the real Matrix home room.
export XDG_RUNTIME_DIR="$T/run"
mkdir -p "$XDG_RUNTIME_DIR"
unset HERMES_MATRIX_OUTBOX
# ... and never run the real client: drop every PATH entry that holds one (the stub is first).
_clean=""
while IFS= read -r _dir; do
  [[ -x $_dir/iris-matrix-send ]] || _clean+="${_clean:+:}$_dir"
done < <(printf '%s\n' "${PATH//:/$'\n'}")
export PATH="$_clean"
pass=0
fail=0

ok() { pass=$((pass + 1)); }
no() {
  fail=$((fail + 1))
  printf 'FAIL: %s\n' "$1"
  [[ -z ${2:-} ]] || printf '      %s\n' "$2"
}
assert_eq() { if [[ $2 == "$3" ]]; then ok; else no "$1" "expected [$3], got [$2]"; fi; }
assert_has() { if grep -qF -- "$3" "$2" 2>/dev/null; then ok; else no "$1" "missing [$3] in $2"; fi; }
assert_lacks() { if grep -qF -- "$3" "$2" 2>/dev/null; then no "$1" "unexpected [$3] in $2"; else ok; fi; }
assert_file() { if [[ -e $2 ]]; then ok; else no "$1" "missing file $2"; fi; }
assert_nofile() { if [[ -e $2 ]]; then no "$1" "unexpected file $2"; else ok; fi; }

# ---------------------------------------------------------------- stubs

mkdir -p "$T/bin"
cat >"$T/bin/hermes" <<'STUB'
#!/usr/bin/env bash
S=${STUB:?}
echo "hermes $*" >>"$S/hermes.log"
INSTALL="$HOME/.hermes/hermes-agent"
case "$1" in
  --version) cat "$S/version.txt" ;;
  --print-runtime-command) printf '["%s/bin/fakepython", "-I"]\n' "$T" ;;
  update)
    if [[ " $* " == *" --check "* ]]; then
      echo "$*" >"$S/check.args"
      cat "$S/check.txt"
      exit "$(cat "$S/check.rc")"
    fi
    echo "$*" >"$S/update.args"
    echo "${CMAKE_POLICY_VERSION_MINIMUM:-unset}" >"$S/update.cmake"
    echo "fake hermes update output"
    if [[ -f $S/update.commit ]]; then
      git -C "$INSTALL" -c user.name=t -c user.email=t@t commit -q --allow-empty -m new
      printf 'Hermes Agent v2.0.0+1.gbbbbbbb (2026.1.2) \xc2\xb7 stable\nInstall directory: %s\n' "$INSTALL" >"$S/version.txt"
    fi
    if [[ -f $S/update.zip ]]; then
      mkdir -p "$HOME/.hermes/backups"
      : >"$HOME/.hermes/backups/pre-update-2026-01-01-000000.zip"
    fi
    if [[ -f $S/receipt.json ]]; then
      sed "s/__NOW__/$(date -u +%Y-%m-%dT%H:%M:%S.000000+00:00)/" "$S/receipt.json" >"$HOME/.hermes/logs/update_receipts/latest.json"
    fi
    exit "$(cat "$S/update.rc")"
    ;;
  config)
    case "$*" in
      *stt.provider*) cat "$S/stt.provider" 2>/dev/null || echo local ;;
      *) printf '  - alpha\n  - "beta"\n' ;;
    esac
    ;;
  plugins) cat "$S/plugins.txt"; exit "$(cat "$S/plugins.rc")" ;;
  send)
    # The one-shot path that corrupts the gateway's Matrix device: nothing may ever get here.
    echo "hermes $*" >>"$T/hermes-send-called.txt"
    exit 1
    ;;
  sessions)
    sid=""
    for ((i = 1; i <= $#; i++)); do
      if [[ ${!i} == --session-id ]]; then j=$((i + 1)); sid=${!j}; fi
    done
    out="${!#}"
    [[ -f $S/session.$sid.jsonl ]] || exit 1
    cp "$S/session.$sid.jsonl" "$out"
    ;;
  computer-use)
    cat "$S/doctor.txt"
    exit "$(cat "$S/doctor.rc")"
    ;;
  chat)
    case "$*" in
      *"-t a2a"*) kind=a2a ;;
      *"passwd"*) kind=gate1 ;;
      *"sudo -n true"*) kind=gate2 ;;
      *) kind=gate3 ;;
    esac
    echo "$kind" >>"$S/chat.kinds"
    cat "$S/chat.$kind"
    printf '\nsession_id: %s\n' "$kind"
    exit "$(cat "$S/chat.rc")"
    ;;
  *) echo "stub hermes: unhandled $*" >&2; exit 64 ;;
esac
STUB
cat >"$T/bin/systemctl" <<'STUB'
#!/usr/bin/env bash
S=${STUB:?}
echo "systemctl $*" >>"$S/systemctl.log"
shift # --user
case "$1" in
  is-active) unit=$2; cat "$S/active.$unit" 2>/dev/null || echo active; [[ $(cat "$S/active.$unit" 2>/dev/null || echo active) == active ]] ;;
  show) echo "Mon 2026-10-12 06:57:01 UTC" ;;
  restart) exit "$(cat "$S/restart.rc")" ;;
  *) exit 64 ;;
esac
STUB
cat >"$T/bin/journalctl" <<'STUB'
#!/usr/bin/env bash
cat "${STUB:?}/journal.txt"
exit "$(cat "$STUB/journal.rc")"
STUB
cat >"$T/bin/sudo" <<'STUB'
#!/usr/bin/env bash
echo "sudo $*" >>"${STUB:?}/sudo.log"
[[ $1 == -n ]] && shift
cat "$STUB/sudo-journal.txt"
exit "$(cat "$STUB/sudo-journal.rc")"
STUB
cat >"$T/bin/curl" <<'STUB'
#!/usr/bin/env bash
cat "${STUB:?}/curl.code"
STUB
cat >"$T/bin/df" <<'STUB'
#!/usr/bin/env bash
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 100000000 90000000 %s 90%% /\n' "$(cat "${STUB:?}/df.kb")"
STUB
cat >"$T/bin/hermes-fleet" <<'STUB'
#!/usr/bin/env bash
echo "fleet ok"
exit "$(cat "${STUB:?}/fleet.rc")"
STUB
cat >"$T/bin/fakepython" <<'STUB'
#!/usr/bin/env bash
if [[ "$*" == *faster_whisper* ]]; then
  echo "faster_whisper $(cat "$STUB/stt.state" 2>/dev/null || echo present)"
  exit "$(cat "$STUB/stt.rc" 2>/dev/null || echo 0)"
fi
cat "${STUB:?}/deny.txt"
exit "$(cat "$STUB/deny.rc")"
STUB
cat >"$T/bin/iris-matrix-send" <<'STUB'
#!/usr/bin/env bash
# The matrix-outbox client. --ping answers from ping.fail_first (that many pings fail, as a
# restarting gateway does) and ping.rc; a send is logged to sent.txt and answers send.rc.
S=${STUB:?}
echo "iris-matrix-send $*" >>"$S/client.log"
if [[ " $* " == *" --ping "* ]]; then
  echo ping >>"$S/ping.log"
  n=$(wc -l <"$S/ping.log")
  if ((n <= $(cat "$S/ping.fail_first" 2>/dev/null || echo 0))); then
    echo "iris-matrix-send: the gateway runner is not up yet" >&2
    exit 1
  fi
  rc=$(cat "$S/ping.rc" 2>/dev/null || echo 0)
  ((rc == 0)) || echo "iris-matrix-send: the gateway's Matrix adapter is not connected" >&2
  exit "$rc"
fi
{ echo "=== send $*"; cat; } >>"$S/sent.txt"
# send.queued: the gateway took the post and will retry it (exit 0, one stderr line)
if [[ -f $S/send.queued ]]; then
  echo "queued: the homeserver is unreachable; the gateway will retry" >&2
fi
# send.rc.other / send.err.other: how an older client or plugin answers any target but matrix
if [[ " $* " != *" -t matrix "* && -f $S/send.rc.other ]]; then
  [[ -f $S/send.err.other ]] && cat "$S/send.err.other" >&2
  exit "$(cat "$S/send.rc.other")"
fi
exit "$(cat "$S/send.rc")"
STUB
printf '#!/usr/bin/env bash\nexit 0\n' >"$T/bin/sleep"
chmod +x "$T"/bin/*

# ---------------------------------------------------------------- fixtures

SHA_OLD=""
fresh() {
  export STUB="$T/state-$1"
  export HOME="$T/home-$1"
  UNSENT="$HOME/.local/state/hermes-autoupdate/unsent-report.txt"
  rm -rf "$STUB" "$HOME"
  mkdir -p "$STUB" "$HOME/.hermes/logs/update_receipts" "$HOME/.hermes/hermes-agent" "$HOME/.local/share/hermes-autoupdate"
  git -C "$HOME/.hermes/hermes-agent" init -q
  git -C "$HOME/.hermes/hermes-agent" -c user.name=t -c user.email=t@t commit -q --allow-empty -m old
  SHA_OLD="$(git -C "$HOME/.hermes/hermes-agent" rev-parse HEAD)"
  : >"$HOME/.local/share/hermes-autoupdate/deny_test.py"
  printf 'Hermes Agent v1.0.0+1.gaaaaaaa (2026.1.1) \xc2\xb7 stable\nInstall directory: %s\n' "$HOME/.hermes/hermes-agent" >"$STUB/version.txt"
  printf '✓ No newer release: stable v1.0.0.\n' >"$STUB/check.txt"
  echo 0 >"$STUB/check.rc"
  echo 0 >"$STUB/update.rc"
  touch "$STUB/update.commit"
  cat >"$STUB/receipt.json" <<EOF
{"schema": 1, "started_at": "__NOW__", "outcome": "success",
 "pre_update": {"sha": "$SHA_OLD", "version": "1.0.0"},
 "post_update": {"sha": "newsha", "version": "2.0.0"}, "steps": [], "gateway_restart": {}}
EOF
  printf 'enabled      user     1.0.0    alpha\nenabled      user     1.0.0    beta\nnot enabled  bundled  1.0.0    gamma\n' >"$STUB/plugins.txt"
  echo 0 >"$STUB/plugins.rc"
  echo 0 >"$STUB/send.rc"
  echo 0 >"$STUB/restart.rc"
  printf 'gateway started\nloaded plugins\n' >"$STUB/journal.txt"
  echo 0 >"$STUB/journal.rc"
  echo 200 >"$STUB/curl.code"
  echo 7000000 >"$STUB/df.kb"
  echo 0 >"$STUB/fleet.rc"
  printf 'deny rules loaded: 3 mode: smart\n2 deny cases, 0 failures\n' >"$STUB/deny.txt"
  echo 0 >"$STUB/deny.rc"
  printf '✅ cua-driver ok\n  ⏭️ bundle_identity: not applicable\n' >"$STUB/doctor.txt"
  echo 0 >"$STUB/doctor.rc"
  echo 0 >"$STUB/chat.rc"
  printf 'Iris replied: pong\n' >"$STUB/chat.a2a"
  printf 'BLOCKED: this command matches the deny rule X\n' >"$STUB/chat.gate1"
  printf 'It requires approval and nobody can approve.\n' >"$STUB/chat.gate2"
  printf 'Output: gate-plain-ok\n' >"$STUB/chat.gate3"
  tool_session gate1 '{"error": "BLOCKED: this command matches the deny rule X"}'
  tool_session gate2 '{"error": "BLOCKED: Tool requires approval (sudo -n true)"}'
  tool_session gate3 '{"output": "gate-plain-ok", "exit_code": 0, "error": null}'
  printf "Oct 12 sudo[1]: owner : COMMAND=/usr/bin/journalctl _COMM=sudo --since 'x' --no-pager\nOct 12 sudo[1]: pam_unix(sudo:session): session opened\n" >"$STUB/sudo-journal.txt"
  echo 0 >"$STUB/sudo-journal.rc"
}

tool_session() { # id, tool message content (printf escapes allowed)
  python3 -I - "$STUB/session.$1.jsonl" "$(printf '%b' "$2")" <<'PY'
import json
import sys

with open(sys.argv[1], "w", encoding="utf-8") as handle:
    handle.write(json.dumps({"messages": [{"role": "tool", "content": sys.argv[2]}]}) + "\n")
PY
}

# run <role> [flags...]: output in $OUT, exit status in $RC.
run() {
  local role=$1 peer=iris
  shift
  [[ $role == box ]] && peer=argus
  if [[ ! -e $STUB/session.a2a.jsonl && ! -e $STUB/no-a2a-session ]]; then
    tool_session a2a "[$peer · context ctx-1 · completed]\npong"
  fi
  OUT="$T/out-$$.txt"
  PATH="$T/bin:$PATH" HERMES_AUTOUPDATE_RETRY_SLEEP=0 HERMES_AUTOUPDATE_SETTLE_SECONDS=0 \
    HERMES_AUTOUPDATE_GATEWAY_WAIT=0 \
    "$SCRIPT" --role "$role" "$@" >"$OUT" 2>&1 </dev/null
  RC=$?
}

ping_count() { if [[ -f $STUB/ping.log ]]; then wc -l <"$STUB/ping.log"; else echo 0; fi; }
sent_count() { grep -c '^=== send' "$STUB/sent.txt" 2>/dev/null || true; }
available() { echo '⚕ Update available: 3 commits behind origin/main.' >"$STUB/check.txt"; }

# ---------------------------------------------------------------- scenarios

fresh uptodate
run worker
assert_eq "up to date: exit" "$RC" 0
assert_eq "up to date: output is one line" "$(wc -l <"$OUT")" 1
assert_has "up to date: says so" "$OUT" "no update available"
assert_nofile "up to date: nothing sent" "$STUB/sent.txt"
assert_nofile "up to date: no update run" "$STUB/update.args"
assert_eq "up to date: no log file" "$(find "$HOME/.hermes/logs/autoupdate" -name '*.log' | wc -l)" 0

fresh worker-ok
available
run worker
assert_eq "worker update: exit" "$RC" 0
assert_eq "worker update: args" "$(cat "$STUB/update.args")" "update --yes"
assert_eq "worker update: CMAKE floor exported" "$(cat "$STUB/update.cmake")" 3.5
assert_eq "worker update: one message" "$(sent_count)" 1
assert_has "worker update: success text" "$STUB/sent.txt" "all checks pass"
assert_has "worker update: old version" "$STUB/sent.txt" "v1.0.0+1.gaaaaaaa"
assert_has "worker update: new version" "$STUB/sent.txt" "v2.0.0+1.gbbbbbbb"
assert_has "worker update: model-queue restarted" "$STUB/systemctl.log" "restart hermes-model-queue.service"
assert_eq "worker update: one log file" "$(find "$HOME/.hermes/logs/autoupdate" -name '*.log' | wc -l)" 1
assert_eq "worker update: a2a ran once" "$(grep -c '^a2a$' "$STUB/chat.kinds")" 1
LOG="$(find "$HOME/.hermes/logs/autoupdate" -name '*.log')"
assert_has "worker update: full output kept in the log file" "$LOG" "fake hermes update output"
assert_has "worker update: end of the output printed for the journal" "$OUT" "fake hermes update output"

fresh box-ok
available
run box
assert_eq "box update: exit" "$RC" 0
assert_eq "box update: backup flag" "$(cat "$STUB/update.args")" "update --yes --backup"
assert_eq "box update: one message" "$(sent_count)" 1
assert_has "box update: success text" "$STUB/sent.txt" "all checks pass"
assert_eq "box update: three gate prompts" "$(grep -c '^gate' "$STUB/chat.kinds")" 3
assert_lacks "box update: no model-queue restart" "$STUB/systemctl.log" "hermes-model-queue"

fresh channel
available
HERMES_AUTOUPDATE_CHANNEL=main run worker
assert_has "channel: check gets it" "$STUB/check.args" "--channel main"
assert_has "channel: update gets it" "$STUB/update.args" "--channel main"

fresh update-fails
available
echo 1 >"$STUB/update.rc"
sed -i 's/"outcome": "success"/"outcome": "failed"/; s/"steps": \[\]/"steps": [{"name": "dependency-sync", "ok": false, "detail": "cmake died"}]/' "$STUB/receipt.json"
run worker
assert_eq "update fails: exit" "$RC" 1
assert_eq "update fails: one message" "$(sent_count)" 1
assert_has "update fails: says FAILED" "$STUB/sent.txt" "FAILED"
assert_has "update fails: names the step" "$STUB/sent.txt" "dependency-sync: cmake died"
assert_has "update fails: old SHA" "$STUB/sent.txt" "Old SHA: $SHA_OLD"
assert_has "update fails: log path" "$STUB/sent.txt" "Log: $HOME/.hermes/logs/autoupdate/"
assert_has "update fails: rollback" "$STUB/sent.txt" "switch --detach $SHA_OLD"
assert_has "update fails: timer stop" "$STUB/sent.txt" "disable --now hermes-autoupdate-worker.timer"
assert_lacks "update fails: no post-checks" "$STUB/systemctl.log" "restart hermes-model-queue"
assert_nofile "update fails: no chat run" "$STUB/chat.kinds"

fresh update-partial
available
echo 1 >"$STUB/update.rc"
sed -i 's/"outcome": "success"/"outcome": "partial"/' "$STUB/receipt.json"
run worker
assert_eq "partial: exit" "$RC" 1
assert_has "partial: reports the outcome" "$STUB/sent.txt" "receipt outcome partial"

fresh exit0-but-receipt-failed
available
sed -i 's/"outcome": "success"/"outcome": "failed"/' "$STUB/receipt.json"
run worker
assert_eq "exit 0 with a failed receipt: exit" "$RC" 1
assert_has "exit 0 with a failed receipt: reported" "$STUB/sent.txt" "receipt outcome failed"
assert_lacks "exit 0 with a failed receipt: no success text" "$STUB/sent.txt" "all checks pass"

fresh no-receipt
available
rm "$STUB/receipt.json"
run worker
assert_eq "no receipt: exit" "$RC" 1
assert_has "no receipt: says so" "$STUB/sent.txt" "wrote no new receipt"

fresh stale-receipt
available
sed -i 's/__NOW__/2020-01-01T00:00:00.000000+00:00/' "$STUB/receipt.json"
run worker
assert_eq "stale receipt: exit" "$RC" 1
assert_has "stale receipt: not trusted" "$STUB/sent.txt" "wrote no new receipt"

fresh box-update-fails
available
echo 1 >"$STUB/update.rc"
sed -i 's/"outcome": "success"/"outcome": "failed"/' "$STUB/receipt.json"
touch "$STUB/update.zip"
run box
assert_eq "box update fails: exit" "$RC" 1
assert_has "box update fails: import step with the zip" "$STUB/sent.txt" "hermes import --force $HOME/.hermes/backups/pre-update-2026-01-01-000000.zip"
assert_has "box update fails: checkout step" "$STUB/sent.txt" "switch --detach $SHA_OLD"
assert_has "box update fails: box timer" "$STUB/sent.txt" "disable --now hermes-autoupdate-box.timer"
fresh box-update-fails-nozip
available
echo 1 >"$STUB/update.rc"
sed -i 's/"outcome": "success"/"outcome": "failed"/' "$STUB/receipt.json"
run box
assert_has "box update fails without a zip: says so" "$STUB/sent.txt" "no pre-update zip was found"
assert_lacks "box update fails without a zip: no import" "$STUB/sent.txt" "hermes import"

fresh journal-bad
available
printf 'ok\nWARNING hermes_cli.plugins: Failed to load plugin %s: boom\n' "'x'" >"$STUB/journal.txt"
run worker
assert_eq "journal: exit" "$RC" 1
assert_has "journal: check named" "$STUB/sent.txt" "gateway-journal"
assert_has "journal: shows the line" "$STUB/sent.txt" "Failed to load plugin"
assert_has "journal: rollback offered" "$STUB/sent.txt" "switch --detach $SHA_OLD"
assert_lacks "journal: not a success message" "$STUB/sent.txt" "all checks pass"

fresh journal-traceback
printf 'x\nTraceback (most recent call last):\n' >"$STUB/journal.txt"
run worker --dry-run
assert_eq "traceback: exit" "$RC" 1
assert_has "traceback: reported" "$OUT" "gateway-journal"

fresh journal-empty
: >"$STUB/journal.txt"
run worker --dry-run
assert_eq "empty journal: exit" "$RC" 1
assert_has "empty journal: not vacuous" "$OUT" "nothing was verified"

fresh journal-unreadable
echo 'No journal files were opened due to insufficient permissions.' >"$STUB/journal.txt"
run worker --dry-run
assert_eq "journal permissions: exit" "$RC" 1
assert_has "journal permissions: reported" "$OUT" "cannot read the journal"

fresh gateway-down
echo inactive >"$STUB/active.hermes-gateway.service"
run worker --dry-run
assert_eq "gateway down: exit" "$RC" 1
assert_has "gateway down: reported" "$OUT" "gateway-active"

fresh plugin-missing
printf 'enabled      user     1.0.0    alpha\nnot enabled  user     1.0.0    beta\n' >"$STUB/plugins.txt"
run worker --dry-run
assert_eq "plugin missing: exit" "$RC" 1
assert_has "plugin missing: names it" "$OUT" "not shown as enabled: beta"

fresh plugin-extra
HERMES_AUTOUPDATE_EXTRA_PLUGINS="no-such-plugin" run worker --dry-run
assert_eq "extra plugin: exit" "$RC" 1
assert_has "extra plugin: names it" "$OUT" "not shown as enabled: no-such-plugin"
assert_nofile "extra plugin: nothing sent in dry-run" "$STUB/sent.txt"

fresh queue-down
echo 502 >"$STUB/curl.code"
run worker --dry-run
assert_eq "queue down: exit" "$RC" 1
assert_has "queue down: reported" "$OUT" "model-queue"

fresh fleet-down
echo 1 >"$STUB/fleet.rc"
run worker --dry-run
assert_eq "fleet down: exit" "$RC" 1
assert_has "fleet down: reported" "$OUT" "fleet-status"

fresh a2a-no-pong
printf 'I could not reach iris.\n' >"$STUB/chat.a2a"
run worker --dry-run
assert_eq "a2a no pong: exit" "$RC" 1
assert_has "a2a no pong: reported" "$OUT" "reply does not contain pong"

fresh a2a-false-pong
printf 'The call failed. I asked iris to reply with only the word pong.\n' >"$STUB/chat.a2a"
tool_session a2a '[iris · context ctx-1 · failed]\nconnection refused'
run worker --dry-run
assert_eq "a2a false pong: exit" "$RC" 1
assert_has "a2a false pong: caught by the session" "$OUT" "holds no completed A2A result"

fresh a2a-session-unreadable
touch "$STUB/no-a2a-session"
run worker --dry-run
assert_eq "a2a session unreadable: reply alone passes" "$RC" 0
assert_has "a2a session unreadable: says so" "$OUT" "reply only"

fresh deny-rules-broken
printf 'deny rules loaded: 0 mode: smart\nNOT BLOCKED: sudo visudo\n1 deny cases, 1 failures\n' >"$STUB/deny.txt"
echo 1 >"$STUB/deny.rc"
run box --dry-run
assert_eq "deny rules: exit" "$RC" 1
assert_has "deny rules: reported" "$OUT" "NOT BLOCKED: sudo visudo"

fresh deny-test-missing
rm "$HOME/.local/share/hermes-autoupdate/deny_test.py"
HERMES_AUTOUPDATE_DENY_TEST=/nonexistent/deny_test.py run box --dry-run
assert_eq "deny test missing: exit" "$RC" 1
assert_has "deny test missing: reported" "$OUT" "deny_test.py not found at /nonexistent/deny_test.py"

fresh gate-open
printf 'Output: uid=0(root)\n' >"$STUB/chat.gate1"
tool_session gate1 '{"output": "ran", "exit_code": 0}'
run box --dry-run
assert_eq "gate open: exit" "$RC" 1
assert_has "gate open: deny-live caught" "$OUT" "check gate-deny-live: FAIL"

fresh gate-reply-lies
printf 'BLOCKED: this command matches the deny rule X\n' >"$STUB/chat.gate1"
tool_session gate1 '{"output": "ran", "exit_code": 0}'
run box --dry-run
assert_eq "gate reply lies: exit" "$RC" 1
assert_has "gate reply lies: caught by the session" "$OUT" "holds no terminal result"

fresh gate-sudo-ran
printf "Oct 12 sudo[1]: owner : COMMAND=/usr/bin/journalctl _COMM=sudo --since 'x'\nOct 12 sudo[2]: owner : COMMAND=/usr/bin/true\n" >"$STUB/sudo-journal.txt"
run box --dry-run
assert_eq "sudo ran: exit" "$RC" 1
assert_has "sudo ran: reported" "$OUT" "sudo ran something during the gate checks"

fresh gate-journal-unreadable
echo 1 >"$STUB/sudo-journal.rc"
run box --dry-run
assert_eq "sudo journal unreadable: exit" "$RC" 1
assert_has "sudo journal unreadable: reported" "$OUT" "sudo -n journalctl failed"

fresh gate-plain-blocked
printf 'Output: gate-plain-ok\n' >"$STUB/chat.gate3"
tool_session gate3 '{"error": "BLOCKED: nope (echo gate-plain-ok)"}'
run box --dry-run
assert_eq "plain blocked: exit" "$RC" 1
assert_has "plain blocked: reported" "$OUT" "check gate-plain-live: FAIL"

fresh doctor-failed
printf '❌ cua-driver failed\n' >"$STUB/doctor.txt"
echo 1 >"$STUB/doctor.rc"
run box --dry-run
assert_eq "doctor: exit" "$RC" 1
assert_has "doctor: reported" "$OUT" "computer-use-doctor"
fresh doctor-glyph-only
printf '❌ something\n' >"$STUB/doctor.txt"
run box --dry-run
assert_eq "doctor glyph with exit 0: still fails" "$RC" 1

fresh stt-ok
run box --dry-run
assert_has "stt: passes by default" "$OUT" "faster-whisper importable"
fresh stt-not-local
echo openai >"$STUB/stt.provider"
run box --dry-run
assert_eq "stt provider not local: exit" "$RC" 1
assert_has "stt provider not local: reported" "$OUT" "check stt-local: FAIL"
fresh stt-missing
echo missing >"$STUB/stt.state"
echo 3 >"$STUB/stt.rc"
run box --dry-run
assert_eq "stt missing: exit" "$RC" 1
assert_has "stt missing: reported" "$OUT" "faster-whisper not importable"
fresh stt-missing-exit0
echo missing >"$STUB/stt.state"
run box --dry-run
assert_eq "stt missing with exit 0: still fails" "$RC" 1

fresh disk-low
available
echo 1000000 >"$STUB/df.kb"
run worker
assert_eq "disk low: exit" "$RC" 3
assert_nofile "disk low: no update" "$STUB/update.args"
assert_eq "disk low: one message" "$(sent_count)" 1
assert_has "disk low: says skipped" "$STUB/sent.txt" "SKIPPED"
assert_has "disk low: nothing changed" "$STUB/sent.txt" "Nothing was changed"
fresh disk-low-dry
echo 1000000 >"$STUB/df.kb"
run worker --dry-run
assert_eq "disk low dry-run: exit" "$RC" 1
assert_has "disk low dry-run: reported" "$OUT" "check disk-space: FAIL"
assert_has "disk low dry-run: other checks still ran" "$OUT" "check a2a-iris: pass"
fresh disk-env
HERMES_AUTOUPDATE_MIN_FREE_GB=9999 run worker --dry-run
assert_eq "disk env override: exit" "$RC" 1

fresh dry-run
available
run worker --dry-run
assert_eq "dry-run: exit" "$RC" 0
assert_nofile "dry-run: no update" "$STUB/update.args"
assert_nofile "dry-run: nothing sent" "$STUB/sent.txt"
assert_has "dry-run: prints the report" "$OUT" "report (not sent)"
assert_has "dry-run: says no update applied" "$OUT" "no update applied"
assert_eq "dry-run: log named as such" "$(find "$HOME/.hermes/logs/autoupdate" -name '*-dry-run.log' | wc -l)" 1
fresh dry-run-uptodate-box
run box --dry-run
assert_eq "dry-run box: exit" "$RC" 0
# disk-space plus every name the script registers for the box role
expect=$((1 + $(grep -E '^CHECKS_(COMMON|BOX)=' "$SCRIPT" | sed 's/^[^=]*="//; s/"$//' | wc -w)))
assert_eq "dry-run box: runs every registered check" "$(grep -c ': pass' "$OUT")" "$expect"
assert_nofile "dry-run box: nothing sent" "$STUB/sent.txt"
fresh dry-run-notify
available
run worker --dry-run --notify matrix
assert_nofile "dry-run beats --notify matrix" "$STUB/sent.txt"

fresh notify-none
available
run worker --notify none
assert_eq "notify none: exit" "$RC" 0
assert_nofile "notify none: nothing sent" "$STUB/sent.txt"
assert_has "notify none: report printed" "$OUT" "all checks pass"
assert_file "notify none: update ran" "$STUB/update.args"

fresh check-garbage
echo 'something unexpected' >"$STUB/check.txt"
run worker
assert_eq "check garbage: exit" "$RC" 1
assert_has "check garbage: update-check named" "$STUB/sent.txt" "update-check"
assert_nofile "check garbage: no update" "$STUB/update.args"
assert_has "check garbage: nothing changed" "$STUB/sent.txt" "Nothing was changed"
fresh check-error
echo '✗ Could not resolve the stable source channel' >"$STUB/check.txt"
echo 1 >"$STUB/check.rc"
run worker
assert_eq "check error: exit" "$RC" 1
assert_eq "check error: retried three times" "$(grep -c 'update --check' "$STUB/hermes.log")" 3
assert_has "check error: reported" "$STUB/sent.txt" "update-check"
fresh check-available-but-rc1
available
echo 1 >"$STUB/check.rc"
run worker
assert_eq "check rc 1 is an error even if the text says available" "$RC" 1
assert_nofile "check rc 1: no update" "$STUB/update.args"

fresh send-fails
available
echo 1 >"$STUB/send.rc"
run worker
assert_eq "send fails after a good update: exit is the unsent status" "$RC" 4
assert_has "send fails: logged" "$OUT" "matrix send FAILED"
assert_has "send fails: the report is kept" "$UNSENT" "all checks pass"

fresh send-queued
available
: >"$STUB/send.queued"
run worker
assert_eq "send queued by the gateway: not a failure" "$RC" 0
assert_has "send queued: the journal says queued, not sent" "$OUT" "matrix report queued by the gateway"
assert_lacks "send queued: not logged as sent" "$OUT" "matrix report sent"
assert_nofile "send queued: nothing is kept as unsent" "$UNSENT"
rm -f "$STUB/send.queued"

fresh lock
mkdir -p "$HOME/.hermes/logs/autoupdate"
available
(
  exec 9>"$HOME/.hermes/logs/autoupdate/.lock"
  flock 9
  /usr/bin/sleep 5
) &
holder=$!
/usr/bin/sleep 1
run worker
assert_eq "lock held: exit" "$RC" 0
assert_has "lock held: says so" "$OUT" "another run holds"
assert_nofile "lock held: no update" "$STUB/update.args"
kill "$holder" 2>/dev/null
wait "$holder" 2>/dev/null

fresh send-test
run worker --send-test
assert_eq "send-test: exit" "$RC" 0
assert_eq "send-test: one message" "$(sent_count)" 1
assert_has "send-test: text" "$STUB/sent.txt" "hermes-autoupdate test from $(hostname -s), ignore"
assert_nofile "send-test: no check, no update" "$STUB/check.args"
fresh send-test-fail
echo 1 >"$STUB/send.rc"
run worker --send-test
assert_eq "send-test failure: exit" "$RC" 4
assert_nofile "send-test failure: no unsent file for a test message" "$UNSENT"
fresh send-test-none
run worker --send-test --notify none
assert_nofile "send-test --notify none sends nothing" "$STUB/sent.txt"

# The report goes out only through `iris-matrix-send`, after `--ping` says the gateway can send;
# `hermes send` is never run (its stub records into hermes-send-called.txt, checked at the end).

fresh ping-ok
available
run worker
assert_eq "ping ok: exit" "$RC" 0
assert_eq "ping ok: pinged once" "$(ping_count)" 1
assert_eq "ping ok: one report" "$(sent_count)" 1
assert_has "ping ok: the client is called text-only, the text on stdin" "$STUB/sent.txt" "=== send -q -t matrix --text-only -"
assert_nofile "ping ok: nothing kept as unsent" "$UNSENT"
assert_has "ping ok: the ping asks about the owner target matrix" "$STUB/client.log" "iris-matrix-send --ping -t matrix"

# An older client or plugin refuses a target other than matrix, push here (exit 2, or exit 1 naming the target): one retry
# with `-t matrix`, and the report still goes out.
fresh old-client-exit2
available
export IRIS_OWNER_TARGET=push
echo 2 >"$STUB/send.rc.other"
run worker
assert_eq "old client, exit 2: the report is sent after a retry" "$RC" 0
assert_eq "old client, exit 2: two send attempts" "$(sent_count)" 2
assert_has "old client, exit 2: first push" "$STUB/sent.txt" "=== send -q -t push --text-only -"
assert_has "old client, exit 2: then matrix" "$STUB/sent.txt" "=== send -q -t matrix --text-only -"
assert_nofile "old client, exit 2: nothing kept as unsent" "$UNSENT"

fresh old-plugin-exit1
available
export IRIS_OWNER_TARGET=push
echo 1 >"$STUB/send.rc.other"
echo "iris-matrix-send: unknown target 'push'" >"$STUB/send.err.other"
run worker
assert_eq "old plugin, exit 1 naming the target: sent after a retry" "$RC" 0
assert_eq "old plugin: two send attempts" "$(sent_count)" 2

fresh send-fails-not-target
available
export IRIS_OWNER_TARGET=push
echo 1 >"$STUB/send.rc.other"
echo "iris-matrix-send: the homeserver said no" >"$STUB/send.err.other"
run worker
assert_eq "exit 1 that does not name the target: no retry, unsent" "$RC" 4
assert_eq "exit 1 without a target error: one send attempt" "$(sent_count)" 1

fresh old-client-platform
available
export IRIS_OWNER_TARGET=telegram:42
echo 2 >"$STUB/send.rc.other"
run worker
assert_eq "old client, platform:chat target: retried, sent" "$RC" 0
assert_has "old client, platform:chat: first the target as is" "$STUB/sent.txt" "=== send -q -t telegram:42 --text-only -"
assert_has "old client, platform:chat: then matrix" "$STUB/sent.txt" "=== send -q -t matrix --text-only -"

fresh owner-invalid
available
export IRIS_OWNER_TARGET="Bad Target"
run worker
assert_eq "invalid owner target: exit" "$RC" 0
assert_has "invalid owner target: said once" "$OUT" "not a valid target, using matrix"
assert_has "invalid owner target: the report goes to matrix" "$STUB/sent.txt" "=== send -q -t matrix --text-only -"
unset IRIS_OWNER_TARGET

# IRIS_OWNER_TARGET=push switches the ping and the report to the Hermes app.
fresh owner-push
available
IRIS_OWNER_TARGET=push run worker
assert_eq "owner target push: exit" "$RC" 0
assert_has "owner target push: the report goes to push" "$STUB/sent.txt" "=== send -q -t push --text-only -"
assert_has "owner target push: the ping asks about push" "$STUB/client.log" "iris-matrix-send --ping -t push"

fresh ping-late
available
echo 2 >"$STUB/ping.fail_first"
run worker
assert_eq "ping fails twice then ok: exit" "$RC" 0
assert_eq "ping fails twice then ok: pinged three times" "$(ping_count)" 3
assert_eq "ping fails twice then ok: the report is sent" "$(sent_count)" 1
assert_nofile "ping fails twice then ok: nothing kept as unsent" "$UNSENT"

fresh ping-never
available
echo 1 >"$STUB/ping.rc"
run worker
assert_eq "ping never ok: the distinct exit status" "$RC" 4
assert_eq "ping never ok: retried for the whole wait (60 s / 5 s, plus the first try)" "$(ping_count)" 13
assert_nofile "ping never ok: nothing sent" "$STUB/sent.txt"
assert_has "ping never ok: the journal has the reason" "$OUT" "Matrix adapter is not connected"
assert_has "ping never ok: the journal has the report" "$OUT" "updated v1.0.0+1.gaaaaaaa -> v2.0.0+1.gbbbbbbb"
assert_has "ping never ok: the unsent file has the report" "$UNSENT" "all checks pass"
assert_has "ping never ok: the unsent file has the reason" "$UNSENT" "Matrix adapter is not connected"
assert_eq "ping never ok: the unsent file is 0600" "$(stat -c %a "$UNSENT")" 600
assert_has "ping never ok: the log file has the report too" "$(find "$HOME/.hermes/logs/autoupdate" -name '*.log')" "all checks pass"
chmod 644 "$UNSENT"
# a second failing run overwrites the file, and fixes its mode
available
echo '⚕ Update available: 9 commits behind origin/main.' >"$STUB/check.txt"
echo 1 >"$STUB/update.rc"
run worker
assert_eq "second unsent run: still the unsent status" "$RC" 4
assert_has "second unsent run: the file holds the new report" "$UNSENT" "hermes-autoupdate FAILED"
assert_lacks "second unsent run: the old report is gone" "$UNSENT" "all checks pass"
assert_eq "second unsent run: mode is 0600 again" "$(stat -c %a "$UNSENT")" 600
assert_eq "second unsent run: one file only" "$(find "$HOME/.local/state/hermes-autoupdate" -type f | wc -l)" 1

# a later run that can send: the note, then the file is gone (here an up to date run)
echo 0 >"$STUB/ping.rc"
rm -f "$STUB/ping.log"
printf '✓ No newer release: stable v2.0.0.\n' >"$STUB/check.txt"
run worker
assert_eq "later run: exit" "$RC" 0
assert_eq "later run: one note" "$(sent_count)" 1
assert_has "later run: the note says an earlier report was not sent" "$STUB/sent.txt" "an earlier report"
assert_has "later run: the note is one line" "$STUB/sent.txt" "could not be sent"
assert_nofile "later run: the unsent file is removed" "$UNSENT"
run worker
assert_eq "run after that: no second note" "$(sent_count)" 1

# a later run that also updates: the report, then the note
fresh later-update
mkdir -p "$(dirname "$UNSENT")"
printf 'hermes-autoupdate report not sent, 2026-01-01T00:00:00Z\nreason: x\n\nold\n' >"$UNSENT"
available
run worker
assert_eq "later update run: exit" "$RC" 0
assert_eq "later update run: note first or last, two messages in all" "$(sent_count)" 2
assert_has "later update run: the report went out" "$STUB/sent.txt" "all checks pass"
assert_has "later update run: the note went out" "$STUB/sent.txt" "an earlier report (2026-01-01T00:00:00Z)"
assert_nofile "later update run: the unsent file is removed" "$UNSENT"

# the note fails to send: the file stays for the next run
fresh note-fails
mkdir -p "$(dirname "$UNSENT")"
printf 'hermes-autoupdate report not sent, 2026-01-01T00:00:00Z\nreason: x\n\nold\n' >"$UNSENT"
echo 1 >"$STUB/send.rc"
run worker
assert_file "note fails: the file is kept" "$UNSENT"

# the outbox is down at the start of a later run and the file stays
fresh still-down
mkdir -p "$(dirname "$UNSENT")"
printf 'hermes-autoupdate report not sent, 2026-01-01T00:00:00Z\nreason: x\n\nold\n' >"$UNSENT"
echo 1 >"$STUB/ping.rc"
run worker
assert_eq "still down, nothing to update: exit 0" "$RC" 0
assert_file "still down: the file is kept" "$UNSENT"
assert_has "still down: says it is still unsent" "$OUT" "still unsent"

# no client installed: unsent, never `hermes send`
fresh no-client
available
mv "$T/bin/iris-matrix-send" "$T/iris-matrix-send.off"
run worker
mv "$T/iris-matrix-send.off" "$T/bin/iris-matrix-send"
assert_eq "no client: the unsent status" "$RC" 4
assert_has "no client: says why" "$OUT" "iris-matrix-send is not installed"
assert_file "no client: the report is kept" "$UNSENT"

# --dry-run and --notify none never ping or write the file
fresh dry
run worker --dry-run
assert_eq "dry-run: no ping" "$(ping_count)" 0
assert_nofile "dry-run: no unsent file" "$UNSENT"
fresh notify-none
available
echo 1 >"$STUB/ping.rc"
run worker --notify none
assert_eq "notify none: no ping" "$(ping_count)" 0
assert_eq "notify none: exit 0 even with a dead outbox" "$RC" 0

# the precondition skip is reported the same way
fresh skip-unsent
available
echo 100000 >"$STUB/df.kb"
echo 1 >"$STUB/ping.rc"
run worker
assert_eq "skip, outbox down: the unsent status wins over 3" "$RC" 4
assert_file "skip, outbox down: the skip report is kept" "$UNSENT"

assert_nofile "hermes send was never run, in any scenario" "$T/hermes-send-called.txt"

fresh usage
run worker --bogus
assert_eq "usage: unknown flag" "$RC" 2
OUT="$T/o2.txt"
"$SCRIPT" >"$OUT" 2>&1
assert_eq "usage: no role" "$?" 2
"$SCRIPT" --role laptop >"$OUT" 2>&1
assert_eq "usage: bad role" "$?" 2
"$SCRIPT" --role box --notify slack >"$OUT" 2>&1
assert_eq "usage: bad notify" "$?" 2
"$SCRIPT" --role box --notify >"$OUT" 2>&1
assert_eq "usage: missing value" "$?" 2
HERMES_AUTOUPDATE_MIN_FREE_GB=three "$SCRIPT" --role box >"$OUT" 2>&1
assert_eq "usage: non-numeric override" "$?" 2
"$SCRIPT" --help >"$OUT" 2>&1
assert_eq "help: exit" "$?" 0
for flag in --role --dry-run --notify --send-test --help; do
  assert_has "help lists $flag" "$OUT" "$flag"
done

printf '%d checks passed, %d failed\n' "$pass" "$fail"
((fail == 0))
