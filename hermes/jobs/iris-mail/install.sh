#!/usr/bin/env bash
# Install iris-mail by copying, like deploy/fleet/hermes-autoupdate/install.sh: the repo is
# not checked out on the box (git there is the owner's to set up), so this script copies what
# runs and nothing else. Details: README.md next to this file.
#
#   ~/.local/share/iris-mail/   the entry script, the launcher and the iris_mail package
#   ~/.local/bin/iris-mail      a symlink to the launcher (on the Hermes gateway's PATH)
#   ~/.config/systemd/user/     the units (then `systemctl --user daemon-reload`)
#
# It enables nothing unless asked, is safe to run again (files are only replaced when they
# differ) and can describe what it would do with --dry-run.
set -eu

usage() {
  cat <<'USAGE'
Usage: install.sh [--host USER@HOST] [--dry-run] [--enable-queue] [--enable-timers]

  --host USER@HOST  install on that host: copy a scratch copy over (scp) and run this
                    script there (ssh), then remove the scratch copy. Without it the
                    install is on this machine.
  --dry-run         change nothing, say what would change. With --host a scratch copy is
                    still placed in the host's temp directory (and removed) to compare.
  --enable-queue    also enable and start iris-mail-queue.service (needs the queue token:
                    run `iris-mail queue token-show` first)
  --enable-timers   also enable and start iris-mail-newsletters.timer and
                    iris-mail-gmail-todos.timer
  -h, --help        show this help

Nothing is enabled unless asked. Enabling is idempotent and never disables anything.
USAGE
}

host=""
dry=0
enable_queue=0
enable_timers=0
while (($# > 0)); do
  case "$1" in
    --host)
      [[ $# -ge 2 ]] || { usage >&2; exit 2; }
      host=$2
      shift 2
      ;;
    --dry-run)
      dry=1
      shift
      ;;
    --enable-queue)
      enable_queue=1
      shift
      ;;
    --enable-timers)
      enable_timers=1
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---- remote: copy a scratch copy over, run this script there, clean up -------------

if [[ -n $host ]]; then
  if [[ ! $host =~ ^[A-Za-z0-9._@:-]+$ || $host == -* ]]; then
    echo "install.sh: unacceptable host: $host" >&2
    exit 2
  fi
  stage="$(mktemp -d)"
  trap 'rm -rf "$stage"' EXIT
  mkdir -p "$stage/iris_mail" "$stage/systemd"
  cp "$here/iris-mail" "$here/iris-mail-run" "$here/install.sh" "$stage/"
  cp "$here"/iris_mail/*.py "$stage/iris_mail/"
  cp "$here"/systemd/*.service "$here"/systemd/*.timer "$stage/systemd/"

  remote="$(ssh -o BatchMode=yes -- "$host" 'mktemp -d')"
  scp -q -r -o BatchMode=yes -- "$stage/." "$host:$remote/"
  flags=()
  ((dry)) && flags+=(--dry-run)
  ((enable_queue)) && flags+=(--enable-queue)
  ((enable_timers)) && flags+=(--enable-timers)
  echo "installing on $host"
  rc=0
  ssh -o BatchMode=yes -- "$host" "bash $(printf '%q' "$remote/install.sh") ${flags[*]:-}" || rc=$?
  ssh -o BatchMode=yes -- "$host" "rm -rf $(printf '%q' "$remote")" || true
  exit "$rc"
fi

# ---- local ------------------------------------------------------------------------

share="$HOME/.local/share/iris-mail"
bindir="$HOME/.local/bin"
units="$HOME/.config/systemd/user"
changed=0
same=0

say() { printf '  %s\n' "$*"; }

# put MODE SRC DST: copy SRC to DST unless DST already has the same content and mode.
put() {
  local mode=$1 src=$2 dst=$3
  if [[ -f $dst && ! -L $dst ]] && cmp -s "$src" "$dst" && [[ "$(stat -c %a "$dst")" == "${mode#0}" ]]; then
    same=$((same + 1))
    return 0
  fi
  changed=$((changed + 1))
  if ((dry)); then
    say "would copy  $dst"
    return 0
  fi
  install -d -m 0755 "$(dirname "$dst")"
  install -m "$mode" "$src" "$dst"
  say "copied      $dst"
}

# link TARGET LINK: make LINK a symlink to TARGET.
link() {
  local target=$1 name=$2
  if [[ -L $name && "$(readlink "$name")" == "$target" ]]; then
    same=$((same + 1))
    return 0
  fi
  if [[ -e $name && ! -L $name ]]; then
    echo "install.sh: $name exists and is not a symlink; move it away first" >&2
    exit 1
  fi
  changed=$((changed + 1))
  if ((dry)); then
    say "would link  $name -> $target"
    return 0
  fi
  install -d -m 0755 "$(dirname "$name")"
  ln -sfn "$target" "$name"
  say "linked      $name -> $target"
}

# drop_stale DIR: remove *.py files in DIR that this version no longer ships.
drop_stale() {
  local dir=$1 file
  [[ -d $dir ]] || return 0
  for file in "$dir"/*.py; do
    [[ -e $file ]] || continue
    [[ -e $here/iris_mail/$(basename "$file") ]] && continue
    changed=$((changed + 1))
    if ((dry)); then
      say "would remove $file"
    else
      rm -f "$file"
      say "removed     $file"
    fi
  done
}

((dry)) && echo "dry run: nothing will be changed"

put 0755 "$here/iris-mail" "$share/iris-mail"
put 0755 "$here/iris-mail-run" "$share/iris-mail-run"
for src in "$here"/iris_mail/*.py; do
  put 0644 "$src" "$share/iris_mail/$(basename "$src")"
done
drop_stale "$share/iris_mail"
link "$share/iris-mail-run" "$bindir/iris-mail"
for src in "$here"/systemd/*.service "$here"/systemd/*.timer; do
  put 0644 "$src" "$units/$(basename "$src")"
done

if ((dry)); then
  echo "dry run: $changed would change, $same already current"
  exit 0
fi

# Refuse to enable units systemd cannot load (a bad OnCalendar included).
systemd-analyze --user verify "$units"/iris-mail-*.service "$units"/iris-mail-*.timer
systemctl --user daemon-reload

if ((enable_queue)); then
  token="${IRIS_MAIL_CONFIG_DIR:-$HOME/.config/iris-mail}/queue_token"
  if [[ ! -s $token ]]; then
    echo "install.sh: no queue token yet; run \`iris-mail queue token-show\` first, then --enable-queue" >&2
    exit 1
  fi
  systemctl --user enable --now iris-mail-queue.service
fi
if ((enable_timers)); then
  gmail_token="${IRIS_MAIL_CONFIG_DIR:-$HOME/.config/iris-mail}/google_token_personal.json"
  # A pre-multi-account install still has gmail_token.json; iris-mail renames it on first use.
  [[ -s $gmail_token || -s ${gmail_token%/*}/gmail_token.json ]] || echo "warning: no Gmail token yet, so the timers' runs will fail until \`iris-mail google auth --account personal --listen\` is done" >&2
  systemctl --user enable --now iris-mail-newsletters.timer iris-mail-gmail-todos.timer
fi
if [[ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != yes ]]; then
  echo "warning: user linger is off, so timers and the queue server only run while $(id -un) is logged in." >&2
  echo "         enable it with: loginctl enable-linger $(id -un)" >&2
fi
case ":$PATH:" in
  *":$bindir:"*) ;;
  *) echo "note: $bindir is not on this shell's PATH; add it to run \`iris-mail\` by name." >&2 ;;
esac
echo "done: $changed changed, $same already current"
