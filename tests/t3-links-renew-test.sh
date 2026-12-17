#!/usr/bin/env bash
# deploy/hermes/t3-links-renew.py against stub commands: a fake t3 (environment list/unlink/
# link, auth session list/revoke) whose state lives in files, a fake ssh that answers
# `t3 pair` with a Token line, a fake t3-mcp-login that adds a newer Hermes session, and a fake
# iris-matrix-send that records alerts. Checks that nothing is renewed while a week or more is
# left, that a due link is re-linked with the code on stdin (never in argv or output), that a
# missing link is created, that an unreachable machine keeps its old link and raises an alert,
# that a due Hermes session is signed in again and the older one revoked, and that --dry-run
# changes nothing. Nothing real is linked, signed in or posted.
set -euo pipefail
cd "$(dirname "$0")/.."
script="$PWD/deploy/hermes/t3-links-renew.py"
fails=0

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
st="$work/state"
mkdir -p "$st" "$work/stubs"
export STUB_STATE="$st"
code="CODE-$RANDOM-SECRET"
export STUB_CODE="$code"
iso() { date -u -d "$1" +%Y-%m-%dT%H:%M:%S.000Z; }

cat >"$work/stubs/t3" <<'EOF'
#!/usr/bin/env python3
import json, os, sys, datetime as dt
st = os.environ["STUB_STATE"]
a = sys.argv[1:]
open(f"{st}/argv.log", "a").write(" ".join(a) + "\n")
def load(n, d):
    p = f"{st}/{n}.json"
    return json.load(open(p)) if os.path.exists(p) else d
def save(n, v):
    json.dump(v, open(f"{st}/{n}.json", "w"))
later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
if a[:3] == ["environment", "list", "--json"]:
    print(json.dumps(load("links", [])))
elif a[:2] == ["environment", "unlink"]:
    save("links", [x for x in load("links", []) if x["environmentId"] != a[2]])
elif a[:2] == ["environment", "link"]:
    line = sys.stdin.read().split()
    if line[1] != os.environ["STUB_CODE"]:
        sys.exit("bad code")
    open(f"{st}/linked.log", "a").write(line[0] + "\n")
    save("links", load("links", []) + [{"environmentId": "env-1", "urls": [line[0]], "expiresAt": later}])
    print(f"{line[0]}: linked x with full-access access")
elif a[:4] == ["auth", "session", "list", "--json"]:
    print(json.dumps(load("sessions", [])))
elif a[:3] == ["auth", "session", "revoke"]:
    save("sessions", [s for s in load("sessions", []) if s["sessionId"] != a[3]])
    open(f"{st}/revoked.log", "a").write(a[3] + "\n")
else:
    sys.exit("stub t3: unexpected " + " ".join(a))
EOF
cat >"$work/stubs/ssh" <<'EOF'
#!/usr/bin/env bash
[ -e "$STUB_STATE/ssh-down" ] && { echo "ssh: connect: timed out" >&2; exit 255; }
echo "Pairing with x (http://x:3773)."
echo "Token: $STUB_CODE"
EOF
cat >"$work/stubs/t3-mcp-login" <<'EOF'
#!/usr/bin/env python3
import json, os, datetime as dt
p = os.environ["STUB_STATE"] + "/sessions.json"
s = json.load(open(p)) if os.path.exists(p) else []
later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
s.append({"sessionId": "new-hermes", "client": {"label": "Hermes Agent"}, "expiresAt": later})
json.dump(s, open(p, "w"))
EOF
cat >"$work/stubs/iris-matrix-send" <<'EOF'
#!/usr/bin/env bash
echo "$*" >>"$STUB_STATE/matrix.log"
EOF
chmod +x "$work/stubs/"*
export T3_BIN="$work/stubs/t3" T3_RENEW_SSH="$work/stubs/ssh" T3_MCP_LOGIN="$work/stubs/t3-mcp-login"
export IRIS_MATRIX_SEND="$work/stubs/iris-matrix-send"
cfg="$work/t3-links"
echo "https://dev.example.ts.net/ dev full-access  # a comment" >"$cfg"

set_links() { echo "[{\"environmentId\": \"env-0\", \"urls\": [\"https://dev.example.ts.net\"], \"expiresAt\": \"$1\"}]" >"$st/links.json"; }
set_sessions() { echo "[{\"sessionId\": \"old-hermes\", \"client\": {\"label\": \"Hermes Agent\"}, \"expiresAt\": \"$1\"}, {\"sessionId\": \"phone\", \"client\": {\"label\": \"mobile\"}, \"expiresAt\": \"$1\"}]" >"$st/sessions.json"; }
reset() { rm -f "$st"/*.log "$st/ssh-down"; }
run() { rc=0; out=$(python3 -I "$script" --config "$cfg" "$@" 2>&1) || rc=$?; }
expires() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[0]["expiresAt"])' "$st/links.json"; }

# 1. Twenty days left everywhere: nothing renewed.
reset; set_links "$(iso '+20 days')"; set_sessions "$(iso '+20 days')"
run
check "nothing due exits 0" [ "$rc" = 0 ]
check "nothing due: no link" [ ! -e "$st/linked.log" ]
check "nothing due: no revoke" [ ! -e "$st/revoked.log" ]

# 2. Three days left: the link and Hermes are renewed; the old Hermes session is revoked.
reset; old=$(iso '+3 days'); set_links "$old"; set_sessions "$old"
run
check "due renewal exits 0" [ "$rc" = 0 ]
check "due link is re-linked" grep -qx "https://dev.example.ts.net" "$st/linked.log"
check "new link expires later" [ "$(expires)" \> "$old" ]
check "old link was unlinked" grep -q "environment unlink env-0" "$st/argv.log"
check "old Hermes session revoked" grep -qx "old-hermes" "$st/revoked.log"
check "other clients left alone" grep -q '"phone"' "$st/sessions.json"
check "code never in argv" bash -c "! grep -q '$code' '$st/argv.log'"
check "code never in output" bash -c "! grep -q '$code' <<<\"\$1\"" _ "$out"

# 3. No link yet: created; no unlink.
reset; echo "[]" >"$st/links.json"; set_sessions "$(iso '+20 days')"
run
check "missing link is created" grep -qx "https://dev.example.ts.net" "$st/linked.log"
check "missing link: no unlink" bash -c "! grep -q 'environment unlink' '$st/argv.log'"

# 4. Machine unreachable: the old link stays, an alert goes to Matrix, exit 1.
reset; set_links "$(iso '+2 days')"; set_sessions "$(iso '+20 days')"; touch "$st/ssh-down"
run
check "unreachable exits 1" [ "$rc" = 1 ]
check "unreachable keeps the old link" grep -q "env-0" "$st/links.json"
check "unreachable: no unlink" bash -c "! grep -q 'environment unlink' '$st/argv.log'"
check "unreachable raises an alert" grep -q "could not renew" "$st/matrix.log"
check "the alert goes to matrix, text only, by default" grep -q -- "^-q -t matrix --text-only -- " "$st/matrix.log"

# 4b. IRIS_OWNER_TARGET=push (or telegram:42) sends the same alert there; junk is matrix.
reset; set_links "$(iso '+2 days')"; set_sessions "$(iso '+20 days')"; touch "$st/ssh-down"
IRIS_OWNER_TARGET=push run
check "IRIS_OWNER_TARGET=push switches the alert" grep -q -- "^-q -t push --text-only -- " "$st/matrix.log"
reset; set_links "$(iso '+2 days')"; set_sessions "$(iso '+20 days')"; touch "$st/ssh-down"
IRIS_OWNER_TARGET=telegram:42 run
check "a platform:chat target is used as is" grep -q -- "^-q -t telegram:42 --text-only -- " "$st/matrix.log"
reset; set_links "$(iso '+2 days')"; set_sessions "$(iso '+20 days')"; touch "$st/ssh-down"
IRIS_OWNER_TARGET="Bad Target" run
check "an invalid target is matrix" grep -q -- "^-q -t matrix --text-only -- " "$st/matrix.log"

# 5. --dry-run with everything due: nothing changes, no alert.
reset; set_links "$(iso '+1 days')"; set_sessions "$(iso '+1 days')"
run --dry-run
check "dry run exits 0" [ "$rc" = 0 ]
check "dry run says what it would do" grep -q "would renew" <<<"$out"
check "dry run links nothing" [ ! -e "$st/linked.log" ]
check "dry run revokes nothing" [ ! -e "$st/revoked.log" ]
check "dry run posts nothing" [ ! -e "$st/matrix.log" ]

# 6. A bad config line is reported and alerted, and Hermes is still checked.
reset; set_sessions "$(iso '+20 days')"; echo "http://plain.example dev" >"$cfg"
run
check "bad config exits 1" [ "$rc" = 1 ]
check "bad config is named" grep -q "want '<https-url>" <<<"$out"
check "Hermes still checked after a bad config" grep -q "Hermes: ok" <<<"$out"

if [ "$fails" -ne 0 ]; then
  echo "$fails check(s) failed"
  exit 1
fi
echo "t3-links-renew ok"
