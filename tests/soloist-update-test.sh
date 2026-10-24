#!/usr/bin/env bash
# deploy/voice/soloist/soloist-update.sh against stub commands: a fake CDN tarball, a fake
# soloist that answers --version and `ctl now`, and a fake systemctl that records what it
# was asked. Checks that a new build is installed, that the service is restarted only when
# nothing is playing, that a deferred restart is done by a later run, and that --dry-run
# changes nothing. Nothing real is downloaded, installed or restarted.
set -euo pipefail
cd "$(dirname "$0")/.."
script="$PWD/deploy/voice/soloist/soloist-update.sh"
fails=0

# check <label> <command...>: the command is run as given; a non-zero exit is a failure.
check() {
  local label="$1"
  shift
  if ! "$@"; then
    echo "FAIL $label"
    fails=$((fails + 1))
  fi
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work/home"
export XDG_CACHE_HOME="$work/cache"
export XDG_STATE_HOME="$work/state"
mkdir -p "$HOME/.local/bin" "$XDG_CACHE_HOME" "$work/stubs" "$work/cdn"
pending="$XDG_STATE_HOME/iris/soloist-restart-pending"
calls="$work/systemctl.calls"

# fake soloist: --version prints the version baked into its name; `ctl now` prints the
# track lines from $SOLOIST_NOW (empty: nothing loaded), but only from the client of the
# version in $SOLOIST_NOW_VERSION (the one installed when the run starts): a freshly
# installed client answers "nothing loaded", so a script that asked about playback after
# installing would restart during a song, and the playing cases below would catch it.
make_soloist() {
  local path="$1" version="$2"
  cat >"$path" <<EOF
#!/usr/bin/env bash
case "\$1" in
  --version) echo "soloist $version (linux/x86_64)" ;;
  ctl) [ "\${SOLOIST_NOW_VERSION:-}" = "$version" ] && printf '%b' "\${SOLOIST_NOW:-}" ;;
esac
exit 0
EOF
  chmod +x "$path"
}

# the "CDN": a tarball holding a fake soloist of version $1
publish() {
  local dir="$work/cdn/src"
  rm -rf "$dir" && mkdir -p "$dir"
  make_soloist "$dir/soloist" "$1"
  tar -czf "$work/cdn/soloist_release_x86_64.tar.gz" -C "$dir" soloist
}

cat >"$work/stubs/curl" <<EOF
#!/usr/bin/env bash
# curl --fail --location --silent --show-error -o OUT URL: copy the fake tarball
while [ \$# -gt 1 ]; do [ "\$1" = "-o" ] && out="\$2"; shift; done
cp "$work/cdn/soloist_release_x86_64.tar.gz" "\$out"
EOF
cat >"$work/stubs/systemctl" <<EOF
#!/usr/bin/env bash
echo "\$*" >>"$calls"
case "\$*" in
  *is-active*) [ "\${SOLOIST_ACTIVE:-1}" = 1 ] ;;
  *) exit 0 ;;
esac
EOF
chmod +x "$work/stubs/curl" "$work/stubs/systemctl"
export PATH="$work/stubs:$PATH"

run() { : >"$calls"; out=$("$script" "$@" 2>&1); }
restarts() { grep -c "restart soloist.service" "$calls" || true; }
installed_version() { "$HOME/.local/bin/soloist" --version; }

# 1. A new build while a track plays: installed, restart deferred, pending noted.
make_soloist "$HOME/.local/bin/soloist" 1.0
publish 1.1
SOLOIST_NOW_VERSION=1.0 SOLOIST_NOW='Song - Artist\n  playing | 0:12 / 3:40 | vol 50%\n' run
check "new build installed while playing" [ "$(installed_version)" = "soloist 1.1 (linux/x86_64)" ]
check "no restart while playing" [ "$(restarts)" = 0 ]
check "restart left pending" [ -e "$pending" ]
check "deferral is reported" grep -q "restart deferred" <<<"$out"

# 2. Up to date with a pending restart, track paused: restarted, pending cleared.
SOLOIST_NOW_VERSION=1.1 SOLOIST_NOW='Song - Artist\n  paused | 0:12 / 3:40 | vol 50%\n' run
check "up to date is reported" grep -q "up to date" <<<"$out"
check "pending restart done once paused" [ "$(restarts)" = 1 ]
check "pending cleared after the restart" [ ! -e "$pending" ]

# 3. Up to date, nothing pending: no restart.
SOLOIST_NOW='' run
check "no restart when nothing is pending" [ "$(restarts)" = 0 ]

# 4. A new build with nothing loaded: installed and restarted at once.
publish 1.2
SOLOIST_NOW='' run
check "new build installed when idle" [ "$(installed_version)" = "soloist 1.2 (linux/x86_64)" ]
check "restarted when nothing plays" [ "$(restarts)" = 1 ]
check "nothing pending after an immediate restart" [ ! -e "$pending" ]

# 5. A new build while the service is stopped: installed, no restart, nothing pending.
publish 1.3
SOLOIST_ACTIVE=0 SOLOIST_NOW_VERSION=1.2 SOLOIST_NOW='Song - Artist\n  playing | 0:01 / 3:40 | vol 50%\n' run
check "installed with the service stopped" [ "$(installed_version)" = "soloist 1.3 (linux/x86_64)" ]
check "no restart with the service stopped" [ "$(restarts)" = 0 ]
check "nothing pending with the service stopped" [ ! -e "$pending" ]

# 6. --dry-run with a new build: nothing installed, nothing restarted.
publish 1.4
SOLOIST_NOW='' run --dry-run
check "dry run installs nothing" [ "$(installed_version)" = "soloist 1.3 (linux/x86_64)" ]
check "dry run restarts nothing" [ "$(restarts)" = 0 ]
check "dry run says what it would do" grep -q "dry run: would install" <<<"$out"

# 7. --dry-run while a restart is pending: the restart is not done either.
touch "$pending"
publish 1.3
SOLOIST_NOW='' run --dry-run
check "dry run leaves a pending restart alone" [ "$(restarts)" = 0 ]
check "dry run keeps the pending marker" [ -e "$pending" ]

if [ "$fails" -ne 0 ]; then
  echo "$fails check(s) failed"
  exit 1
fi
echo "soloist-update ok"
