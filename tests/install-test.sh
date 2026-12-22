#!/usr/bin/env bash
# deploy/voice/install.sh against stub commands in a temporary home: a fake systemctl that
# records its calls (and answers is-active from $ACTIVE_UNITS) and a fake cargo that writes
# fake binaries, so nothing real is built, installed or restarted. The script runs from a
# throwaway git repository holding a copy of this tree, so the branch guard, the changed-file
# cases and a new drop-in can be tried without touching the checkout.
#
# Checks: no arguments, --list, an unknown component, one component installs only its files and
# builds only its packages, a second run changes nothing and restarts nothing, a changed file is
# copied and only its component's services are restarted (the iris-corpus binary restarts
# iris-corpus and iris-voiceprint), deployed.json, the branch guard, --check, HERMES_HOME, the
# plugins, a bad drop-in, a new drop-in found by `all`, and --dry-run changing nothing.
set -u
cd "$(dirname "$0")/.." || exit 1
orig=$PWD
fails=0

fail() {
  echo "FAIL $1"
  fails=$((fails + 1))
}
# check <label> <command...>: the command is run as given; a non-zero exit is a failure.
check() {
  local label=$1
  shift
  "$@" >/dev/null 2>&1 || fail "$label"
}
contains() { printf '%s\n' "$1" | grep -qF -- "$2"; }
lacks() { ! contains "$1" "$2"; }
count_lines() { grep -c -- "$2" "$1" 2>/dev/null || true; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
repo=$work/repo
stubs=$work/stubs
export HOME=$work/home
export CALLS=$work/calls
export CARGO_TARGET_DIR=$work/target
mkdir -p "$stubs" "$repo"

cat >"$stubs/systemctl" <<'EOF'
#!/usr/bin/env bash
echo "$*" >>"$CALLS/systemctl"
case "$*" in
  *is-active*)
    for u in ${ACTIVE_UNITS:-}; do
      case "$*" in *" $u"*) exit 0 ;; esac
    done
    exit 1
    ;;
esac
exit 0
EOF
cat >"$stubs/cargo" <<'EOF'
#!/usr/bin/env bash
echo "$*" >>"$CALLS/cargo"
rel="$CARGO_TARGET_DIR/release"
mkdir -p "$rel"
while [ $# -gt 0 ]; do
  if [ "$1" = -p ]; then
    case "$2" in
      iris-listen)
        echo "listen ${LISTEN_ID:-1}" >"$rel/iris-listen"
        echo "corpus ${CORPUS_ID:-1}" >"$rel/iris-corpus"
        ;;
      iris-tts) echo "tts ${TTS_ID:-1}" >"$rel/iris-tts" ;;
      iris-memory) echo "memory 1" >"$rel/iris-memory" ;;
      iris-notify) echo "notify 1" >"$rel/iris-notify" ;;
      iris-lamp) echo "lamp ${LAMP_ID:-1}" >"$rel/iris-lamp" ;;
      iris-matrix-send) echo "matrix-send ${MATRIX_SEND_ID:-1}" >"$rel/iris-matrix-send" ;;
      iris-google) echo "google ${GOOGLE_ID:-1}" >"$rel/iris-google" ;;
      iris-presence) echo "presence ${PRESENCE_ID:-1}" >"$rel/iris-presence" ;;
      iris-autodeploy) echo "autodeploy ${AUTODEPLOY_ID:-1}" >"$rel/iris-autodeploy" ;;
      iris-probe) echo "probe ${PROBE_ID:-1}" >"$rel/iris-probe" ;;
      iris-relay) echo "relay ${RELAY_ID:-1}" >"$rel/iris-relay" ;;
      iris-relay-live) echo "relay-live ${RELAY_LIVE_ID:-1}" >"$rel/iris-relay-live" ;;
    esac
    shift
  fi
  shift
done
EOF
chmod +x "$stubs/systemctl" "$stubs/cargo"
export PATH="$stubs:$PATH"

# The repository the script runs from: this tree's files (tracked or new, not ignored), committed.
# libs/ comes too: services/iris-voice-relay/aliases.json is a link into it.
(cd "$orig" && git ls-files -z --cached --others --exclude-standard -- deploy docs libs services hermes tools |
  tar --null --ignore-failed-read -T - -cf -) 2>/dev/null | tar -C "$repo" -xf -
git -C "$repo" init -q -b master
commit_all() {
  git -C "$repo" add -A
  git -C "$repo" -c user.name=t -c user.email=t@t commit -q --allow-empty -m "$1"
}
commit_all init

reset_state() {
  rm -rf "$HOME" "$CARGO_TARGET_DIR" "$CALLS"
  mkdir -p "$HOME" "$CALLS"
  unset ACTIVE_UNITS HERMES_HOME
  export LISTEN_ID=1 CORPUS_ID=1 TTS_ID=1
}
# inst <args...>: run install.sh from the throwaway repo; output in $out, exit status in $rc.
inst() {
  out=$(cd "$repo" && bash deploy/voice/install.sh "$@" 2>&1)
  rc=$?
}
restarts() { grep -- "--user restart" "$CALLS/systemctl" 2>/dev/null || true; }
json_field() {
  python3 -I - "$HOME/.local/share/iris/deployed.json" "$1" "$2" <<'PY'
import json
import sys

path, comp, field = sys.argv[1:4]
with open(path, encoding="utf-8") as fh:
    entry = json.load(fh)["components"].get(comp)
print("none" if entry is None else entry[field])
PY
}
tree_sum() { (cd "$HOME" && find . -type f -print0 | sort -z | xargs -0 -r md5sum | md5sum); }

# 1. No component: the list, exit 2, and the old behaviour named.
reset_state
inst
[ "$rc" -eq 2 ] || fail "no arguments exits 2 (got $rc)"
contains "$out" "install.sh all" || fail "no arguments names the old behaviour as install.sh all"
for c in "$repo"/deploy/voice/components/*.sh; do
  contains "$out" "$(basename "$c" .sh)" || fail "no arguments lists $(basename "$c" .sh)"
done
[ -z "$(find "$HOME" -type f)" ] || fail "no arguments installed something"

# 2. --list, then an unknown component.
inst --list
[ "$rc" -eq 0 ] || fail "--list exits 0 (got $rc)"
want=0
for c in "$repo"/deploy/voice/components/*.sh; do
  want=$((want + 1))
done
[ "$(printf '%s\n' "$out" | grep -c .)" -eq "$want" ] || fail "--list prints one line per drop-in"
contains "$out" "iris-tts binary" || fail "--list shows the summaries"
inst nope
[ "$rc" -eq 2 ] || fail "unknown component exits 2 (got $rc)"
contains "$out" "unknown component: nope" || fail "unknown component is named"
{ contains "$out" "valid components:" && contains "$out" " tts"; } || fail "unknown component lists the valid ones"

# 3. One component installs only its files and builds only its packages; nothing is restarted.
reset_state
inst tts
[ "$rc" -eq 0 ] || fail "install tts exits 0 (got $rc): $out"
{ [ -f "$HOME/.local/bin/iris-tts" ] && [ -f "$HOME/.config/systemd/user/iris-tts.service" ]; } || fail "tts installs its binary and unit"
{ [ ! -e "$HOME/.local/bin/iris-voice-relay" ] && [ ! -e "$HOME/.local/bin/iris-listen" ]; } || fail "tts installs nothing of other components"
[ "$(stat -c %a "$HOME/.local/bin/iris-tts")" = 755 ] || fail "binary mode is 0755"
[ "$(stat -c %a "$HOME/.config/systemd/user/iris-tts.service")" = 644 ] || fail "unit mode is 0644"
[ "$(count_lines "$CALLS/cargo" 'build --release -p iris-tts$')" -eq 1 ] || fail "cargo builds only iris-tts"
lacks "$(cat "$CALLS/cargo")" "iris-listen" || fail "cargo does not build iris-listen for tts"
[ "$(count_lines "$CALLS/systemctl" 'daemon-reload')" -eq 1 ] || fail "a changed unit is followed by one daemon-reload"
[ -z "$(restarts)" ] || fail "no --restart means no restart"
{ contains "$out" "Restart needed" && contains "$out" "iris-tts.service"; } || fail "the run says which unit needs a restart"
[ "$(json_field tts commit)" = "$(git -C "$repo" rev-parse HEAD)" ] || fail "deployed.json records the commit"
[ "$(json_field tts branch)" = master ] || fail "deployed.json records the branch"
[ "$(json_field tts dirty)" = False ] || fail "deployed.json records a clean tree"
case "$(json_field tts installed_at)" in 20??-??-??T??:??:??Z) ;; *) fail "deployed.json records an ISO time" ;; esac

# 3b. presence is one Rust binary with its unit and timer, and none of the relay's Python modules.
reset_state
inst presence
[ "$rc" -eq 0 ] || fail "install presence exits 0 (got $rc): $out"
{ [ -x "$HOME/.local/bin/iris-presence" ] && [ -f "$HOME/.config/systemd/user/iris-presence.service" ] && [ -f "$HOME/.config/systemd/user/iris-presence.timer" ]; } || fail "presence installs its binary, unit and timer"
{ [ ! -e "$HOME/.local/bin/iris_morning.py" ] && [ ! -e "$HOME/.local/bin/iris_weather.py" ]; } || fail "presence installs no Python module"
[ "$(count_lines "$CALLS/cargo" 'build --release -p iris-presence$')" -eq 1 ] || fail "cargo builds only iris-presence"
[ -z "$(restarts)" ] || fail "presence is never restarted by the installer"

# 3c. The Rust notifier and memory are installed beside the Python ones, under their own
# names, and change no unit: the Python program stays the one that runs.
reset_state
inst notify memory notify-rust memory-rust
[ "$rc" -eq 0 ] || fail "install notify-rust memory-rust exits 0 (got $rc): $out"
for n in notify memory; do
  grep -q "^$n 1$" "$HOME/.local/bin/iris-$n-rs" 2>/dev/null || fail "$n-rust installs the built binary as iris-$n-rs"
  head -n1 "$HOME/.local/bin/iris-$n" | grep -q python3 || fail "iris-$n stays the Python program"
  grep -q "^ExecStart=/usr/bin/python3 -u %h/.local/bin/iris-$n " "$HOME/.config/systemd/user/iris-$n.service" || fail "the iris-$n unit still runs Python"
done
[ -z "$(restarts)" ] || fail "the Rust programs restart nothing"

# 4. A component with no Rust package never runs cargo.
reset_state
inst notify
{ [ "$rc" -eq 0 ] && [ ! -e "$CALLS/cargo" ]; } || fail "notify does not run cargo"
reset_state
inst lamp
[ "$rc" -eq 0 ] || fail "install lamp exits 0 (got $rc): $out"
[ "$(count_lines "$CALLS/cargo" 'build --release -p iris-lamp$')" -eq 1 ] || fail "lamp builds only iris-lamp"
grep -q '^lamp 1$' "$HOME/.local/bin/iris-lamp" 2>/dev/null || fail "lamp installs the built binary as iris-lamp"
grep -q '^ExecStart=%h/.local/bin/iris-lamp daemon$' "$HOME/.config/systemd/user/iris-lamp.service" || fail "the lamp unit runs the binary itself"

# 5. A second run reports everything unchanged and restarts nothing, even with --restart.
reset_state
inst all
[ "$rc" -eq 0 ] || fail "install all exits 0 (got $rc): $out"
: >"$CALLS/systemctl"
inst --restart all
[ "$rc" -eq 0 ] || fail "second run exits 0 (got $rc)"
lacks "$out" "installed  " || fail "second run installs nothing"
contains "$out" "unchanged  $HOME/.local/bin/iris-tts" || fail "second run reports unchanged files"
[ -z "$(cat "$CALLS/systemctl")" ] || fail "second run calls systemctl ($(cat "$CALLS/systemctl"))"
contains "$out" "Nothing changed" || fail "second run says nothing changed"

# 6. A changed file is copied; only its component's services are restarted with --restart.
echo "# touched" >>"$repo/deploy/voice/iris-tts.service"
commit_all "touch tts unit"
: >"$CALLS/systemctl"
inst all
[ -z "$(restarts)" ] || fail "no --restart means no restart after a change"
contains "$out" "installed  $HOME/.config/systemd/user/iris-tts.service" || fail "a changed unit is installed"
[ "$(printf '%s\n' "$out" | grep -c '^installed  ')" -eq 1 ] || fail "only the changed file is installed"
{ contains "$out" "Restart needed" && contains "$out" "iris-tts.service"; } || fail "the changed component's unit is listed"
lacks "$(printf '%s\n' "$out" | sed -n '/^Restart needed/,/^Recorded/p')" "iris-voice-relay.service" || fail "the other components' units are not listed"
echo "# touched again" >>"$repo/deploy/voice/iris-tts.service"
commit_all "touch tts unit again"
: >"$CALLS/systemctl"
inst --restart all
[ "$(restarts)" = "--user restart iris-tts.service" ] || fail "--restart restarts only iris-tts ($(restarts))"
echo "# relay" >>"$repo/services/iris-voice-relay/iris_intents.py"
commit_all "touch relay"
: >"$CALLS/systemctl"
inst --restart relay tts
[ "$(restarts)" = "--user restart iris-voice-relay.service" ] || fail "a relay change restarts only the relay ($(restarts))"
[ "$(count_lines "$CALLS/systemctl" 'daemon-reload')" -eq 0 ] || fail "no unit changed, so no daemon-reload"

# 7. A mode-only difference is repaired.
chmod 600 "$HOME/.config/systemd/user/iris-tts.service"
inst tts
{ contains "$out" "installed  $HOME/.config/systemd/user/iris-tts.service" && [ "$(stat -c %a "$HOME/.config/systemd/user/iris-tts.service")" = 644 ]; } || fail "a wrong mode is fixed"

# 8. The iris-corpus binary restarts iris-corpus and iris-voiceprint (and not the listener), when they run.
reset_state
inst all
export CORPUS_ID=2
ACTIVE_UNITS="iris-corpus.service iris-voiceprint.service"
export ACTIVE_UNITS
: >"$CALLS/systemctl"
inst --restart all
r=$(restarts)
contains "$r" "restart iris-corpus.service" || fail "a new iris-corpus binary restarts iris-corpus ($r)"
contains "$r" "restart iris-voiceprint.service" || fail "a new iris-corpus binary restarts iris-voiceprint ($r)"
lacks "$r" "iris-listen.service" || fail "a new iris-corpus binary does not restart the listener ($r)"
lacks "$r" "iris-tts.service" || fail "a new iris-corpus binary does not restart iris-tts ($r)"
export CORPUS_ID=3
ACTIVE_UNITS=""
: >"$CALLS/systemctl"
inst --restart all
[ -z "$(restarts)" ] || fail "units that are not running are not started by a restart ($(restarts))"
unset ACTIVE_UNITS

# 9. deployed.json keeps the entries of components not in this run, and updates the ones that are.
reset_state
inst tts
first=$(git -C "$repo" rev-parse HEAD)
echo "# next" >>"$repo/services/iris-lamp/README.md"
commit_all "touch lamp"
second=$(git -C "$repo" rev-parse HEAD)
inst lamp
[ "$(json_field tts commit)" = "$first" ] || fail "an earlier component's entry is kept"
[ "$(json_field lamp commit)" = "$second" ] || fail "the new component's entry has the new commit"
inst tts
[ "$(json_field tts commit)" = "$second" ] || fail "a component run again gets the new commit"
inst --dry-run memory
[ "$(json_field memory commit)" = none ] || fail "a dry run records nothing"

# 10. The branch guard: a real run needs master and a clean tree; dry run, list and check do not.
reset_state
git -C "$repo" checkout -q -b feature
inst tts
{ [ "$rc" -eq 1 ] && contains "$out" "refusing to install from branch feature"; } || fail "a feature branch is refused ($rc)"
[ -z "$(find "$HOME" -type f)" ] || fail "a refused run installed something"
inst --dry-run tts
[ "$rc" -eq 0 ] || fail "--dry-run is allowed on a feature branch"
inst --list
[ "$rc" -eq 0 ] || fail "--list is allowed on a feature branch"
inst --check tts
{ [ "$rc" -eq 1 ] && lacks "$out" "refusing"; } || fail "--check is allowed on a feature branch (rc $rc)"
inst --force-branch tts
{ [ "$rc" -eq 0 ] && [ "$(json_field tts branch)" = feature ]; } || fail "--force-branch installs and records the branch"
git -C "$repo" checkout -q master
reset_state
echo "# dirty" >>"$repo/deploy/voice/iris-tts.service"
inst tts
{ [ "$rc" -eq 1 ] && contains "$out" "uncommitted changes"; } || fail "a dirty tree is refused ($rc)"
inst --dry-run tts
[ "$rc" -eq 0 ] || fail "--dry-run is allowed on a dirty tree"
inst --force-branch tts
{ [ "$rc" -eq 0 ] && [ "$(json_field tts dirty)" = True ]; } || fail "--force-branch installs from a dirty tree and records it"
git -C "$repo" checkout -q -- deploy/voice/iris-tts.service

# 11. --check: same, differs, missing; the recorded commit; never writes.
reset_state
inst all
inst --check all
{ [ "$rc" -eq 0 ] && lacks "$out" "differs" && lacks "$out" "missing"; } || fail "--check after an install is all same (rc $rc)"
contains "$out" "recorded: $(git -C "$repo" rev-parse HEAD) master clean" || fail "--check prints the recorded commit"
echo "edited" >>"$HOME/.local/bin/iris-lamp"
rm "$HOME/.config/systemd/user/iris-tts.service"
before=$(tree_sum)
inst --check lamp tts
[ "$rc" -eq 1 ] || fail "--check exits 1 when something differs (got $rc)"
contains "$out" "differs   $HOME/.local/bin/iris-lamp" || fail "--check reports a changed file as differs"
contains "$out" "missing   $HOME/.config/systemd/user/iris-tts.service" || fail "--check reports a removed file as missing"
contains "$out" "same      $HOME/.local/bin/iris-tts" || fail "--check reports an untouched file as same"
[ "$(tree_sum)" = "$before" ] || fail "--check wrote something"
inst --check --restart lamp
[ "$rc" -eq 2 ] || fail "--check with --restart is a usage error"
reset_state
inst --check tts
{ [ "$rc" -eq 1 ] && contains "$out" "unbuilt"; } || fail "--check reports an unbuilt binary"

# 12. HERMES_HOME is honoured for skills, plugins and the runbook.
reset_state
export HERMES_HOME=$work/hermes-home
inst hermes-skills hermes-plugins runbook
[ "$rc" -eq 0 ] || fail "hermes components exit 0 (got $rc): $out"
for f in skills/iris-background/bg_task.py skills/iris-background/iris_work.py skills/t3-code/SKILL.md \
  skills/iris-lamp/SKILL.md plugins/matrix-outbox/plugin.yaml docs/voice-loop.md; do
  [ -f "$HERMES_HOME/$f" ] || fail "HERMES_HOME holds $f"
done
[ ! -e "$HOME/.hermes" ] || fail "nothing goes to ~/.hermes when HERMES_HOME is set"
[ -x "$HERMES_HOME/skills/iris-background/bg_task.py" ] || fail "bg_task.py stays executable"
head -c 4096 "$HERMES_HOME/docs/voice-loop.md" | grep -q . || fail "the runbook is not empty"
unset HERMES_HOME

# 12b. The speaker component installs the WirePlumber rule under ~/.config/wireplumber and its
# module under ~/.local/bin, never restarts WirePlumber (it carries every audio stream), and
# says how to restart it once.
reset_state
inst speaker
[ "$rc" -eq 0 ] || fail "speaker exits 0 (got $rc): $out"
rule=$HOME/.config/wireplumber/wireplumber.conf.d/51-emeet-soft-volume.conf
[ -f "$rule" ] || fail "the WirePlumber rule is installed under ~/.config/wireplumber/wireplumber.conf.d"
grep -q 'api.alsa.soft-mixer = true' "$rule" || fail "the rule turns the soft mixer on"
grep -q 'alsa_card.usb-EMEET_OfficeCore_M0_Plus' "$rule" || fail "the rule matches the card by model"
! grep -q 'EM[0-9a-f]\{10,\}' "$rule" || fail "the rule holds no device serial"
[ -f "$HOME/.local/bin/iris_speaker.py" ] || fail "iris_speaker.py is installed beside the commands"
! grep -q wireplumber "$CALLS/systemctl" 2>/dev/null || fail "the installer never restarts WirePlumber"
inst --restart speaker
! grep -q wireplumber "$CALLS/systemctl" 2>/dev/null || fail "--restart never restarts WirePlumber either"
contains "$out" "systemctl --user restart wireplumber" || fail "the next steps say to restart WirePlumber once"
contains "$out" "within about 30 s" || fail "the next steps say the listener returns by itself"
for c in relay notify deploy-check; do
  reset_state
  inst "$c"
  [ -f "$HOME/.local/bin/iris_speaker.py" ] || fail "$c installs iris_speaker.py beside itself"
done

# 13. Every plugin folder is copied (tests are not); the Matrix client goes to ~/.local/bin; none is enabled.
reset_state
inst hermes-plugins
for d in "$repo"/hermes/plugins/*/; do
  n=$(basename "$d")
  [ -f "$HOME/.hermes/plugins/$n/plugin.yaml" ] || fail "plugin $n is installed"
done
[ -z "$(find "$HOME/.hermes/plugins" -name 'test_*')" ] || fail "plugin tests are not installed"
[ -x "$HOME/.local/bin/iris-matrix-send" ] || fail "iris-matrix-send is installed as a command"
[ "$(cat "$HOME/.local/bin/iris-matrix-send")" = "matrix-send 1" ] || fail "the command is the binary cargo built, not the Python client"
[ "$(count_lines "$CALLS/cargo" 'build --release -p iris-matrix-send$')" -eq 1 ] || fail "hermes-plugins builds only iris-matrix-send"
lacks "$(cat "$CALLS/cargo")" "iris-listen" || fail "hermes-plugins does not build iris-listen"
contains "$out" "copied, not enabled" || fail "the next steps say plugins are not enabled"
lacks "$(cat "$CALLS/systemctl" 2>/dev/null)" "enable" || fail "nothing is enabled"

# 13b. The relay shadow installs its binary and its unit and nothing else: it never starts, enables
# or restarts anything, and never touches the voice relay.
reset_state
inst relay-shadow
[ "$rc" -eq 0 ] || fail "relay-shadow exits 0 (got $rc): $out"
{ [ -x "$HOME/.local/bin/iris-relay" ] && [ -f "$HOME/.config/systemd/user/iris-relay-shadow.service" ]; } || fail "relay-shadow installs its binary and unit"
[ "$(cat "$HOME/.local/bin/iris-relay")" = "relay 1" ] || fail "the command is the binary cargo built"
[ "$(count_lines "$CALLS/cargo" 'build --release -p iris-relay$')" -eq 1 ] || fail "relay-shadow builds only iris-relay"
lacks "$(cat "$CALLS/cargo")" "iris-listen" || fail "relay-shadow does not build iris-listen"
[ "$(find "$HOME" -type f | wc -l)" -le 3 ] || fail "relay-shadow installs only the binary and the unit (and the record of what is deployed)"
[ ! -e "$HOME/.local/bin/iris-voice-relay" ] && [ ! -e "$HOME/.config/systemd/user/iris-voice-relay.service" ] || fail "relay-shadow leaves the voice relay alone"
[ ! -e "$HOME/.local/share/iris/voice-spool" ] && [ ! -e "$HOME/.local/share/iris/voice-notes" ] || fail "relay-shadow makes no spool or notes directory"
lacks "$(cat "$CALLS/systemctl" 2>/dev/null | grep -v 'is-active\|daemon-reload')" "--user" || fail "relay-shadow starts, enables and restarts nothing"
contains "$out" "iris-relay --shadow --once --from 0" || fail "the next steps say to look first"
# the voice relay is running too: a restart of it would be a restart of the live loop, which a
# watcher must never cause, so it is marked active to give the check something to catch
RELAY_ID=2 ACTIVE_UNITS="iris-relay-shadow.service iris-voice-relay.service iris-listen.service" inst --restart relay-shadow
[ "$(restarts)" = "--user restart iris-relay-shadow.service" ] || fail "a new binary restarts only the running shadow, never the voice relay or the listener ($(restarts))"
reset_state
RELAY_ID=1 inst relay-shadow
RELAY_ID=2 ACTIVE_UNITS="iris-voice-relay.service" inst --restart relay-shadow
[ -z "$(restarts)" ] || fail "a shadow that is not running is not started by an install ($(restarts))"
inst --dry-run relay-shadow
{ [ "$rc" -eq 0 ] && contains "$out" "+ cargo build --release -p iris-relay" && contains "$out" "$HOME/.local/bin/iris-relay"; } || fail "--dry-run relay-shadow plans the build and the binary"

# 13c. The Rust relay installs its binary and its switch, off: systemd reads no part of it, and the
# voice relay is restarted for a new binary only when the switch was turned on.
reset_state
switch=$HOME/.config/systemd/user/iris-voice-relay.service.d
inst relay-live
[ "$rc" -eq 0 ] || fail "relay-live exits 0 (got $rc): $out"
{ [ -x "$HOME/.local/bin/iris-relay-live" ] && [ -x "$HOME/.local/bin/iris-relay-start" ] && [ -f "$switch/rust.conf.off" ]; } || fail "relay-live installs its binary, what starts it and the switch"
[ -z "$(find "$HOME/.config/systemd/user" -name '*.conf' -o -name '*.service' | head -1)" ] || fail "relay-live leaves the switch off"
lacks "$(cat "$CALLS/systemctl" 2>/dev/null | grep -v 'is-active\|daemon-reload')" "--user" || fail "relay-live starts, enables and restarts nothing"
RELAY_LIVE_ID=2 ACTIVE_UNITS="iris-voice-relay.service" inst --restart relay-live
[ -z "$(restarts)" ] || fail "with the switch off the voice relay is never restarted ($(restarts))"
cp "$switch/rust.conf.off" "$switch/rust.conf"
RELAY_LIVE_ID=3 ACTIVE_UNITS="iris-voice-relay.service" inst --restart relay-live
[ "$(restarts)" = "--user restart iris-voice-relay.service" ] || fail "with the switch on a new binary restarts the relay ($(restarts))"
[ -f "$switch/rust.conf" ] || fail "an install leaves the switch as it is"

# 14. A pre-install check can stop a run: a unit naming a vocabulary that is not committed.
reset_state
sed -i 's|^Environment=BPE_VOCAB=.*|Environment=BPE_VOCAB=%h/.local/share/iris/missing.bpe.vocab|' "$repo/deploy/voice/iris-listen.service"
commit_all "bad vocab"
inst listen
{ [ "$rc" -eq 1 ] && contains "$out" "missing.bpe.vocab"; } || fail "a missing vocabulary stops the run (rc $rc)"
{ [ ! -e "$CALLS/cargo" ] && [ -z "$(find "$HOME" -type f)" ]; } || fail "a failed check builds and installs nothing"
git -C "$repo" reset -q --hard HEAD~1

# 15. A bad drop-in fails with a message that names the file and the field.
reset_state
bad() { # bad <name> <drop-in text>
  printf '%s\n' "$2" >"$repo/deploy/voice/components/$1.sh"
}
bad zz-bad 'files=("0644 onlytwo")'
commit_all "bad drop-in"
inst zz-bad
{ [ "$rc" -eq 1 ] && contains "$out" "components/zz-bad.sh: summary is not set"; } || fail "a missing summary is reported ($out)"
contains "$out" "expected 'MODE SRC DEST'" || fail "a short files entry is reported"
bad zz-bad 'summary="x"
files=("0644 deploy/voice/iris-tts.service etc/x")'
inst zz-bad
contains "$out" "DEST must start with bin/, data/, units/, hermes/ or wireplumber/" || fail "an unknown root is reported"
bad zz-bad 'summary="x"
files=("0644 deploy/voice/nope.service units/nope.service")'
inst zz-bad
contains "$out" "source deploy/voice/nope.service does not exist" || fail "a missing source is reported"
bad zz-bad 'summary="x"
files=("644 deploy/voice/iris-tts.service units/x.service")'
inst zz-bad
contains "$out" "MODE must be four octal digits" || fail "a bad mode is reported"
bad zz-bad 'summary="x"
gen=("0644 hermes/x.txt no_such_function")'
inst zz-bad
contains "$out" "function no_such_function is not defined" || fail "an undefined generator is reported"
bad zz-bad 'summary="x"
restart=(iris-tts.timer)'
inst zz-bad
contains "$out" "is not a .service or .socket unit" || fail "a timer in restart is reported"
inst --list
{ [ "$rc" -eq 1 ] && contains "$out" "components/zz-bad.sh"; } || fail "--list reports a bad drop-in (rc $rc)"
[ -z "$(find "$HOME" -type f)" ] || fail "a bad drop-in installed something"
rm "$repo/deploy/voice/components/zz-bad.sh"
commit_all "remove bad drop-in"

# 16. A new drop-in is picked up by `all` without touching install.sh; its post hook runs.
reset_state
install_sum=$(md5sum "$repo/deploy/voice/install.sh")
cat >"$repo/deploy/voice/components/zz-extra.sh" <<'EOF'
summary="a component added by the test"
dirs=("0700 data/extra")
files=("0644 deploy/voice/iris-tts.service data/extra/copy.service")
restart=(iris-tts.service)
post() { run touch "$data_dir/extra/post-ran"; }
next_steps() { echo "  extra next step"; }
EOF
commit_all "extra drop-in"
inst --dry-run all
contains "$out" "iris/extra/copy.service" || fail "all plans the new drop-in's file"
[ ! -e "$HOME/.local/share/iris" ] || fail "a dry run with a post hook created something"
inst --list
contains "$out" "zz-extra" || fail "--list shows the new drop-in"
inst zz-extra
{ [ "$rc" -eq 0 ] && [ -f "$HOME/.local/share/iris/extra/copy.service" ] && [ -f "$HOME/.local/share/iris/extra/post-ran" ]; } || fail "the new drop-in installs and its post hook runs ($out)"
[ "$(stat -c %a "$HOME/.local/share/iris/extra")" = 700 ] || fail "the new drop-in's directory has its mode"
contains "$out" "extra next step" || fail "next steps come from the drop-in"
inst tts
lacks "$out" "extra next step" || fail "next steps are printed only for the selected components"
[ "$(md5sum "$repo/deploy/voice/install.sh")" = "$install_sum" ] || fail "install.sh was not touched"
rm "$repo/deploy/voice/components/zz-extra.sh"
commit_all "remove extra drop-in"

# 17. --dry-run changes nothing and runs no cargo or systemctl.
reset_state
inst --dry-run --restart all
[ "$rc" -eq 0 ] || fail "--dry-run all exits 0 (got $rc)"
[ -z "$(find "$HOME" -type f)" ] || fail "--dry-run wrote files"
[ ! -e "$CALLS/cargo" ] || fail "--dry-run ran cargo"
lacks "$(cat "$CALLS/systemctl" 2>/dev/null | grep -v is-active)" "--user" || fail "--dry-run ran systemctl"
contains "$out" "+ cargo build --release -p iris-autodeploy -p iris-listen -p iris-google -p iris-matrix-send -p iris-lamp -p iris-memory -p iris-notify -p iris-presence -p iris-probe -p iris-relay-live -p iris-relay -p iris-tts" || fail "--dry-run plans one build of every package"
contains "$out" "+ install -m 0755 $CARGO_TARGET_DIR/release/iris-matrix-send $HOME/.local/bin/iris-matrix-send" || fail "--dry-run plans the iris-matrix-send binary"
contains "$out" "+ generate $HOME/.hermes/docs/voice-loop.md" || fail "--dry-run plans the runbook"
inst --dry-run hermes-plugins
{ [ "$rc" -eq 0 ] && contains "$out" "+ cargo build --release -p iris-matrix-send" && contains "$out" "$HOME/.local/bin/iris-matrix-send"; } || fail "--dry-run hermes-plugins plans the build and the binary"
inst all
inst --dry-run all
lacks "$out" "+ install" || fail "a dry run after an install plans no copy"

# 18. The lines iris-autodeploy reads (services/iris-autodeploy/src/installer.rs): a "== <name>"
# header per component, "installed  <dest>" for a copied file, and "+ install -m <mode> <src> <dest>"
# and "+ systemctl --user restart <units>" in a dry run.
reset_state
inst --dry-run --restart all
contains "$out" "== hermes-plugins" || fail "the output has a '== <component>' header"
{ contains "$out" "+ install -m 0755 $CARGO_TARGET_DIR/release/iris-listen $HOME/.local/bin/iris-listen" && printf '%s\n' "$out" | grep -qE '^\+ systemctl --user restart (.* )?iris-listen\.service( |$)'; } || fail "a dry run prints the copy and the restart lines iris-autodeploy reads"
reset_state
inst all
contains "$out" "installed  $HOME/.local/bin/iris-matrix-send" || fail "a real run prints 'installed  <dest>' for a copied file"
contains "$out" "Next steps:" || fail "the output has a 'Next steps:' line that ends the component sections"

# 19. --build-only builds and stops (iris-autodeploy builds first, then plans with fresh binaries).
reset_state
rm -f "$CALLS/cargo"
inst --build-only all
{ [ "$rc" -eq 0 ] && [ -e "$CALLS/cargo" ] && contains "$out" "Built: nothing was installed"; } || fail "--build-only runs cargo and says so ($rc)"
[ -z "$(find "$HOME" -type f)" ] || fail "--build-only installed or recorded something"
lacks "$(cat "$CALLS/systemctl" 2>/dev/null | grep -v is-active)" "--user" || fail "--build-only ran systemctl"
git -C "$repo" checkout -q -b buildonly
inst --build-only tts
[ "$rc" -eq 0 ] || fail "--build-only is allowed on a feature branch"
git -C "$repo" checkout -q master
for bad in --restart --dry-run --check --list; do
  inst --build-only "$bad" all
  { [ "$rc" -eq 2 ] && contains "$out" "--build-only cannot be combined"; } || fail "--build-only with $bad is refused ($rc)"
done

if [ "$fails" -ne 0 ]; then
  echo "install: $fails check(s) failed"
  exit 1
fi
echo "install ok"
