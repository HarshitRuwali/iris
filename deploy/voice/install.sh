#!/usr/bin/env bash
# Install parts of the Iris voice loop on the box from this checkout.
#
# What a part ("component") installs lives in one drop-in each, deploy/voice/components/<name>.sh
# (its format is in deploy/voice/components/README.md); this script is the engine. It builds only
# the Rust packages the selected components name, copies a file only when it differs from the
# installed one, restarts a service only when asked and only when one of its files changed, and
# records what is deployed in ~/.local/share/iris/deployed.json. It never enables a unit.
# See docs/voice/install.md for the full setup.
set -euo pipefail
export LC_ALL=C

root="$(cd "$(dirname "$0")/../.." && pwd)"
# Drop-ins glob their sources relative to the repository root.
cd "$root"
comp_dir="$root/deploy/voice/components"
bin_dir="$HOME/.local/bin"
data_dir="$HOME/.local/share/iris"
unit_dir="$HOME/.config/systemd/user"
hermes_dir="${HERMES_HOME:-$HOME/.hermes}"
wireplumber_dir="$HOME/.config/wireplumber/wireplumber.conf.d"
target_dir="${CARGO_TARGET_DIR:-$root/target}"
deployed_file="$data_dir/deployed.json"

all_components=()
for f in "$comp_dir"/*.sh; do
  [ -e "$f" ] || continue
  all_components+=("$(basename "$f" .sh)")
done

# Fields a drop-in sets (see load_component) and the hooks it may define.
summary=""
cargo=() files=() dirs=() gen=() restart=() restart_if_active=()

die() {
  echo "error: $*" >&2
  exit 1
}

# print_components: one line per drop-in, its name and summary.
print_components() {
  local name
  for name in "${all_components[@]}"; do
    if load_component "$name" 2>/dev/null; then
      printf '  %-16s %s\n' "$name" "$summary"
    else
      printf '  %-16s (invalid drop-in: run install.sh --list for the reason)\n' "$name"
    fi
  done
}

usage() {
  cat <<'USAGE'
usage: deploy/voice/install.sh [--dry-run] [--restart] [--force-branch] <component>... | all
       deploy/voice/install.sh --build-only <component>... | all
       deploy/voice/install.sh --list
       deploy/voice/install.sh --check [<component>... | all]

  --dry-run       print every command instead of running it (always allowed)
  --restart       restart the services of the selected components whose files changed in this
                  run; without it the services that need a restart are only listed
  --force-branch  install from a branch other than master, or from a dirty tree (a real run
                  stops without it)
  --build-only    run the pre-install checks and the one cargo build, then stop: nothing is
                  installed, recorded or restarted (so a later --dry-run sees the new binaries)
  --list          list the components and their summaries
  --check         compare what the components would install with what is installed, print
                  same, differs or missing per file and the commit recorded in deployed.json;
                  exits 1 unless everything is the same; writes nothing
  --help          show this text

A file is copied only when it differs from the installed one. Cargo builds only the packages
the selected components name. Nothing is enabled. A real run records the commit, branch, tree
state and time per component in ~/.local/share/iris/deployed.json.

Components (one drop-in each in deploy/voice/components/; all selects every one):
USAGE
  print_components
}

# load_component <name>: source the drop-in with every field and hook reset, then check it.
# Runs in the current shell, from the repository root, so a drop-in can glob its sources.
load_component() {
  local name=$1 f
  summary=""
  cargo=() files=() dirs=() gen=() restart=() restart_if_active=()
  unset -f pre post next_steps
  f="$comp_dir/$name.sh"
  [ -f "$f" ] || die "no component $name"
  # shellcheck source=/dev/null
  if ! source "$f"; then
    echo "error: components/$name.sh: failed while being sourced" >&2
    return 1
  fi
  validate_component "$name"
}

# validate_component <name>: a clear message for a field that is missing or malformed.
validate_component() {
  local name=$1 bad=0 e mode src dest extra fn pkg u
  complain() {
    echo "error: components/$name.sh: $*" >&2
    bad=1
  }
  case "$summary" in
    "") complain "summary is not set (one line for --list)" ;;
    *$'\n'*) complain "summary must be one line" ;;
  esac
  for pkg in "${cargo[@]}"; do
    [[ $pkg =~ ^[a-z0-9_-]+$ ]] || complain "cargo entry '$pkg' is not a package name"
  done
  for e in "${files[@]}"; do
    read -r mode src dest extra <<<"$e"
    if [ -z "$dest" ] || [ -n "$extra" ]; then
      complain "files entry '$e': expected 'MODE SRC DEST'"
      continue
    fi
    [[ $mode =~ ^[0-7]{4}$ ]] || complain "files entry '$e': MODE must be four octal digits, like 0644"
    dest_path "$dest" >/dev/null || complain "files entry '$e': DEST must start with bin/, data/, units/, hermes/ or wireplumber/"
    case "$src" in
      @target/*) ;;
      *) [ -f "$src" ] || complain "files entry '$e': source $src does not exist" ;;
    esac
  done
  for e in "${dirs[@]}"; do
    read -r mode dest extra <<<"$e"
    if [ -z "$dest" ] || [ -n "$extra" ]; then
      complain "dirs entry '$e': expected 'MODE DIR'"
      continue
    fi
    [[ $mode =~ ^[0-7]{4}$ ]] || complain "dirs entry '$e': MODE must be four octal digits, like 0700"
    dest_path "$dest" >/dev/null || complain "dirs entry '$e': DIR must start with bin, data, units, hermes or wireplumber"
  done
  for e in "${gen[@]}"; do
    read -r mode dest fn extra <<<"$e"
    if [ -z "$fn" ] || [ -n "$extra" ]; then
      complain "gen entry '$e': expected 'MODE DEST FUNCTION'"
      continue
    fi
    [[ $mode =~ ^[0-7]{4}$ ]] || complain "gen entry '$e': MODE must be four octal digits, like 0644"
    dest_path "$dest" >/dev/null || complain "gen entry '$e': DEST must start with bin/, data/, units/, hermes/ or wireplumber/"
    declare -F "$fn" >/dev/null || complain "gen entry '$e': function $fn is not defined"
  done
  for u in "${restart[@]}" "${restart_if_active[@]}"; do
    [[ $u =~ ^[A-Za-z0-9@._-]+\.(service|socket)$ ]] || complain "restart entry '$u' is not a .service or .socket unit"
  done
  [ "$bad" -eq 0 ]
}

# dest_path <root-relative path>: the absolute path under bin, data, units, hermes or wireplumber.
dest_path() {
  local rel=$1 top=${1%%/*} base sub=""
  case "$top" in
    bin) base=$bin_dir ;;
    data) base=$data_dir ;;
    units) base=$unit_dir ;;
    hermes) base=$hermes_dir ;;
    wireplumber) base=$wireplumber_dir ;;
    *) return 1 ;;
  esac
  [ "$rel" = "$top" ] || sub="/${rel#*/}"
  echo "$base$sub"
}

# src_path <source>: @target/x is the cargo target directory, anything else is repo-relative.
src_path() {
  case "$1" in
    @target/*) echo "$target_dir/${1#@target/}" ;;
    *) echo "$1" ;;
  esac
}

octal() { printf '%o' "$((8#$1))"; }

# file_state <mode> <source> <dest>: same, differs, missing or nosource (a binary not built yet).
file_state() {
  local mode=$1 src=$2 dest=$3
  if [ ! -f "$src" ]; then
    echo nosource
  elif [ ! -f "$dest" ]; then
    echo missing
  elif ! cmp -s "$src" "$dest" || [ "$(stat -c %a "$dest")" != "$(octal "$mode")" ]; then
    echo differs
  else
    echo same
  fi
}

# Print the command in --dry-run, run it otherwise.
run() {
  if [ "$dry" -eq 1 ]; then
    echo "+ $*"
  else
    "$@"
  fi
}

need() {
  command -v "$1" >/dev/null 2>&1 || die "missing required command: $1"
}

# ensure_dir <mode> <dir>: create the directory, or fix its mode, only when it needs it.
ensure_dir() {
  local mode=$1 dir=$2
  if [ -d "$dir" ] && [ "$(stat -c %a "$dir")" = "$(octal "$mode")" ]; then
    return
  fi
  made[$dir]=1
  run install -d -m "$mode" "$dir"
}

# ensure_parent <file>: create the directory a file goes into (mode 0755) when it is missing.
ensure_parent() {
  local dir
  dir="$(dirname "$1")"
  if [ -d "$dir" ] || [ -n "${made[$dir]:-}" ]; then
    return
  fi
  made[$dir]=1
  run install -d "$dir"
}

# note_change <dest>: count a changed file for the component and remember unit changes.
note_change() {
  changed=$((changed + 1))
  case "$1" in "$unit_dir"/*) units_changed=1 ;; esac
}

install_file() {
  local mode=$1 srcrel=$2 destrel=$3 src dest state
  src="$(src_path "$srcrel")"
  dest="$(dest_path "$destrel")"
  state="$(file_state "$mode" "$src" "$dest")"
  if [ "$state" = same ]; then
    echo "unchanged  $dest"
    return
  fi
  if [ "$dry" -eq 0 ] && [ "$state" = nosource ]; then
    die "$srcrel is missing (was the build run?)"
  fi
  ensure_parent "$dest"
  run install -m "$mode" "$src" "$dest"
  [ "$dry" -eq 1 ] || echo "installed  $dest"
  note_change "$dest"
}

# install_generated <mode> <dest> <function>: the function writes the file's text to stdout.
install_generated() {
  local mode=$1 destrel=$2 fn=$3 dest tmp state
  dest="$(dest_path "$destrel")"
  tmp="$(mktemp)"
  "$fn" >"$tmp" || {
    rm -f "$tmp"
    die "$fn failed"
  }
  state="$(file_state "$mode" "$tmp" "$dest")"
  if [ "$state" = same ]; then
    echo "unchanged  $dest"
    rm -f "$tmp"
    return
  fi
  ensure_parent "$dest"
  if [ "$dry" -eq 1 ]; then
    echo "+ generate $dest ($fn)"
  else
    # Written beside the target and moved into place, so a reader never sees half of it.
    install -m "$mode" "$tmp" "$(dirname "$dest")/.$(basename "$dest").tmp"
    mv -f "$(dirname "$dest")/.$(basename "$dest").tmp" "$dest"
    echo "installed  $dest"
  fi
  rm -f "$tmp"
  note_change "$dest"
}

# add_unique <array name> <value>...: append values not already in the array.
add_unique() {
  local -n arr=$1
  local v w seen
  shift
  for v in "$@"; do
    seen=0
    for w in "${arr[@]}"; do
      [ "$w" = "$v" ] && seen=1
    done
    [ "$seen" -eq 1 ] || arr+=("$v")
  done
}

git_state() {
  git_commit="$(git -C "$root" rev-parse HEAD 2>/dev/null || echo unknown)"
  git_branch="$(git -C "$root" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
  if [ -n "$(git -C "$root" status --porcelain 2>/dev/null)" ]; then git_dirty=1; else git_dirty=0; fi
}

# recorded <component>: the entry deployed.json holds for it, as "commit branch dirty time".
recorded() {
  [ -f "$deployed_file" ] || return 0
  python3 -I - "$deployed_file" "$1" <<'PY' || true
import json
import sys

path, name = sys.argv[1:3]
try:
    with open(path, encoding="utf-8") as fh:
        entry = json.load(fh).get("components", {}).get(name)
except (OSError, ValueError):
    entry = None
if entry:
    state = "dirty" if entry.get("dirty") else "clean"
    print(entry.get("commit", "?"), entry.get("branch", "?"), state, entry.get("installed_at", "?"))
PY
}

# record_deployed <component>...: write deployed.json atomically; entries of other components stay.
record_deployed() {
  local now
  now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  install -d -m 0700 "$data_dir"
  python3 -I - "$deployed_file" "$git_commit" "$git_branch" "$git_dirty" "$now" "$@" <<'PY'
import json
import os
import sys
import tempfile

path, commit, branch, dirty, now, *names = sys.argv[1:]
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
except FileNotFoundError:
    data = {}
except ValueError:
    print("warning: " + path + " was not valid JSON; starting a new record", file=sys.stderr)
    data = {}
components = data.setdefault("components", {})
for name in names:
    components[name] = {
        "commit": commit,
        "branch": branch,
        "dirty": dirty == "1",
        "installed_at": now,
    }
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".deployed.", suffix=".tmp")
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump(data, fh, indent=2, sort_keys=True)
    fh.write("\n")
    fh.flush()
    os.fsync(fh.fileno())
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
}

dry=0
restart_flag=0
force=0
build_only=0
mode=install
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry=1 ;;
    --restart) restart_flag=1 ;;
    --force-branch) force=1 ;;
    --build-only) build_only=1 ;;
    --list) mode=list ;;
    --check) mode=check ;;
    -h | --help)
      usage
      exit 0
      ;;
    -*)
      echo "unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *) args+=("$1") ;;
  esac
  shift
done

if [ "$build_only" -eq 1 ] && { [ "$mode" != install ] || [ "$restart_flag" -eq 1 ] || [ "$dry" -eq 1 ]; }; then
  echo "error: --build-only cannot be combined with --restart, --dry-run, --list or --check" >&2
  exit 2
fi
if [ "$mode" = list ]; then
  bad=0
  for name in "${all_components[@]}"; do
    if load_component "$name"; then
      printf '%-16s %s\n' "$name" "$summary"
    else
      bad=1
    fi
  done
  exit "$bad"
fi
if [ "$mode" != install ] && [ "$restart_flag" -eq 1 ]; then
  echo "error: --restart does not apply to --list or --check" >&2
  exit 2
fi

# Resolve the selection: `all` is every drop-in, in name order; anything else must be one.
selected=()
for a in "${args[@]}"; do
  if [ "$a" = all ]; then
    add_unique selected "${all_components[@]}"
    continue
  fi
  found=0
  for name in "${all_components[@]}"; do
    [ "$name" = "$a" ] && found=1
  done
  if [ "$found" -eq 0 ]; then
    echo "unknown component: $a" >&2
    echo "valid components: ${all_components[*]} (or all)" >&2
    exit 2
  fi
  add_unique selected "$a"
done
if [ "${#selected[@]}" -eq 0 ] && [ "$mode" = check ]; then
  selected=("${all_components[@]}")
fi
if [ "${#selected[@]}" -eq 0 ]; then
  {
    echo "install.sh needs a component. The old bare call, which installed everything, is: install.sh all"
    echo
    echo "Components:"
    print_components
    echo
    echo "usage: deploy/voice/install.sh [--dry-run] [--restart] [--force-branch] <component>... | all"
    echo "       (--build-only <component>... | all builds and stops)"
    echo "       (--list and --check [<component>... | all]; --help for the options)"
  } >&2
  exit 2
fi

# Every selected drop-in must load before anything is touched.
for name in "${selected[@]}"; do
  load_component "$name" || exit 1
done

declare -A made=()
git_state

if [ "$mode" = check ]; then
  need cmp
  need stat
  need python3
  differing=0
  for name in "${selected[@]}"; do
    load_component "$name"
    rec="$(recorded "$name")"
    echo "== $name (recorded: ${rec:-nothing in deployed.json}; checkout: $git_commit)"
    for e in "${files[@]}"; do
      read -r fmode srcrel destrel <<<"$e"
      dest="$(dest_path "$destrel")"
      state="$(file_state "$fmode" "$(src_path "$srcrel")" "$dest")"
      case "$state" in
        same) echo "same      $dest" ;;
        missing) echo "missing   $dest" ;;
        nosource) echo "unbuilt   $dest ($srcrel is not built, cannot compare)" ;;
        *) echo "differs   $dest" ;;
      esac
      [ "$state" = same ] || differing=1
    done
    for e in "${gen[@]}"; do
      read -r fmode destrel fn <<<"$e"
      dest="$(dest_path "$destrel")"
      tmp="$(mktemp)"
      "$fn" >"$tmp"
      state="$(file_state "$fmode" "$tmp" "$dest")"
      rm -f "$tmp"
      case "$state" in
        same) echo "same      $dest" ;;
        missing) echo "missing   $dest" ;;
        *) echo "differs   $dest" ;;
      esac
      [ "$state" = same ] || differing=1
    done
  done
  exit "$differing"
fi

need install
need cmp
need stat
if [ "$dry" -eq 0 ] && [ "$build_only" -eq 0 ]; then
  need systemctl
  need python3
  # A real run installs from master with a clean tree, so what is deployed is what is reviewed.
  if [ "$force" -eq 0 ] && { [ "$git_branch" != master ] || [ "$git_dirty" -eq 1 ]; }; then
    why="branch $git_branch"
    [ "$git_dirty" -eq 0 ] || why="$why, tree has uncommitted changes"
    die "refusing to install from $why (a real run needs master and a clean tree). Pass --force-branch to install anyway, or use --dry-run."
  fi
fi

# Checks first (missing models, a vocabulary that is not committed), before anything is built.
for name in "${selected[@]}"; do
  load_component "$name"
  if declare -F pre >/dev/null && ! pre; then
    die "$name: the pre-install check failed"
  fi
done

# One build for every package the selected components name.
packages=()
for name in "${selected[@]}"; do
  load_component "$name"
  [ "${#cargo[@]}" -eq 0 ] || add_unique packages "${cargo[@]}"
done
if [ "${#packages[@]}" -gt 0 ]; then
  [ "$dry" -eq 1 ] || need cargo
  pkg_args=()
  for p in "${packages[@]}"; do
    pkg_args+=(-p "$p")
  done
  run cargo build --release "${pkg_args[@]}"
fi
if [ "$build_only" -eq 1 ]; then
  echo "Built: nothing was installed, recorded or restarted."
  exit 0
fi

units_changed=0
any_changed=0
to_restart=()
to_restart_active=()
for name in "${selected[@]}"; do
  load_component "$name"
  echo "== $name"
  changed=0
  for e in "${dirs[@]}"; do
    read -r dmode drel <<<"$e"
    ensure_dir "$dmode" "$(dest_path "$drel")"
  done
  for e in "${files[@]}"; do
    read -r fmode srcrel destrel <<<"$e"
    install_file "$fmode" "$srcrel" "$destrel"
  done
  for e in "${gen[@]}"; do
    read -r fmode destrel fn <<<"$e"
    install_generated "$fmode" "$destrel" "$fn"
  done
  if declare -F post >/dev/null; then
    post
  fi
  if [ "$changed" -gt 0 ]; then
    any_changed=1
    [ "${#restart[@]}" -eq 0 ] || add_unique to_restart "${restart[@]}"
    [ "${#restart_if_active[@]}" -eq 0 ] || add_unique to_restart_active "${restart_if_active[@]}"
  fi
done

echo
if [ "$any_changed" -eq 1 ]; then
  # A power cut once truncated a freshly copied file: flush before anything starts using them.
  run sync
fi
if [ "$units_changed" -eq 1 ]; then
  run systemctl --user daemon-reload
fi

# A unit already restarted unconditionally is not restarted again as an "if active" one.
active_only=()
for u in "${to_restart_active[@]}"; do
  keep=1
  for w in "${to_restart[@]}"; do
    [ "$w" = "$u" ] && keep=0
  done
  [ "$keep" -eq 0 ] || active_only+=("$u")
done
if [ "$restart_flag" -eq 1 ]; then
  [ "${#to_restart[@]}" -eq 0 ] || run systemctl --user restart "${to_restart[@]}"
  # Units that are not enabled (or were stopped on purpose) are not started by an install.
  for u in "${active_only[@]}"; do
    if systemctl --user is-active --quiet "$u" 2>/dev/null; then
      run systemctl --user restart "$u"
    fi
  done
elif [ "${#to_restart[@]}" -gt 0 ] || [ "${#active_only[@]}" -gt 0 ]; then
  echo "Restart needed (--restart does it):"
  [ "${#to_restart[@]}" -eq 0 ] || echo "  ${to_restart[*]}"
  [ "${#active_only[@]}" -eq 0 ] || echo "  ${active_only[*]} (only the ones that are running)"
fi

if [ "$dry" -eq 1 ]; then
  echo "Dry run: nothing was changed."
else
  record_deployed "${selected[@]}"
  echo "Recorded ${selected[*]} in $deployed_file."
  if [ "$any_changed" -eq 0 ]; then
    echo "Nothing changed: every file was already installed."
  elif [ "$restart_flag" -eq 0 ]; then
    echo "Nothing was started or restarted."
  fi
fi

# What to do next, for the components in this run only.
echo
echo "Next steps:"
for name in "${selected[@]}"; do
  load_component "$name"
  if declare -F next_steps >/dev/null; then
    echo
    echo "[$name]"
    next_steps
  fi
done
