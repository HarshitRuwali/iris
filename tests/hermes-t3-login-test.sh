#!/usr/bin/env bash
# deploy/hermes/t3-mcp-login.sh against stubs: a fake t3 that mints and revokes pairing
# tokens and records what it was asked, a fake hermes that prints an authorize URL and waits
# for its loopback callback, and a fake T3 server answering /oauth/mcp/decision. Checks that
# the approval carries the pairing credential and the access level, that the callback reaches
# Hermes, that nothing secret is printed, that a refused approval revokes the token and fails,
# and that --dry-run touches nothing. No real t3, hermes or network is used.
set -euo pipefail
cd "$(dirname "$0")/.."
script="$PWD/deploy/hermes/t3-mcp-login.sh"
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
export HOME="$work/home"
mkdir -p "$HOME/.hermes" "$work/stubs"
calls="$work/calls"
: > "$calls"
free_port() { python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'; }
port=$(free_port)
cbport=$(free_port)
t3_url="http://127.0.0.1:$port"
printf 'mcp_servers:\n  t3code:\n    url: %s/mcp\n    auth: oauth\n' "$t3_url" > "$HOME/.hermes/config.yaml"

# The fake T3 server: records the decision body, answers with the redirect; refuses when
# $work/refuse exists.
cat > "$work/stubs/t3server.py" <<'PY'
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
work = sys.argv[1]
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        open(os.path.join(work, "decision.json"), "w").write(json.dumps(body))
        if self.path != "/oauth/mcp/decision" or os.path.exists(os.path.join(work, "refuse")):
            out, status = {"message": "refused"}, 400
        else:
            auth = body["authorization"]
            out, status = {"redirectTo": f"{auth['redirect_uri']}?code=CODE123&state={auth['state']}"}, 200
        data = json.dumps(out).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
HTTPServer(("127.0.0.1", int(sys.argv[2])), H).serve_forever()
PY
python3 -I "$work/stubs/t3server.py" "$work" "$port" &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null; rm -rf "$work"' EXIT

# The fake t3: pairing create prints a token, pairing revoke is recorded.
cat > "$work/stubs/t3" <<EOF
#!/usr/bin/env bash
echo "t3 \$*" >> "$calls"
case "\$*" in
  "auth pairing create "*) echo '{"id":"pair-1","credential":"PAIRSECRET","label":"hermes-mcp","scopes":[],"expiresAt":"x"}' ;;
  "auth pairing revoke "*) ;;
  *) echo "fake t3: unexpected \$*" >&2; exit 1 ;;
esac
EOF
# The fake hermes: prints the authorize URL the way hermes mcp login does, then waits for the
# callback on its loopback port and reports success only for the code the server issued.
cat > "$work/stubs/hermes" <<EOF
#!/usr/bin/env python3
import sys, urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
open("$calls", "a").write("hermes " + " ".join(sys.argv[1:]) + "\n")
redirect = "http://127.0.0.1:$cbport/callback"
url = ("$t3_url/oauth/mcp/authorize?response_type=code&client_id=cid&redirect_uri="
       + urllib.parse.quote(redirect, safe="") + "&state=STATE1&code_challenge=x&code_challenge_method=S256&resource=r")
print("  MCP OAuth: authorization required.\n  Open this URL in your browser:\n\n    " + url + "\n", file=sys.stderr, flush=True)
got = {}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        got.update(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query))
        self.send_response(200)
        self.end_headers()
HTTPServer(("127.0.0.1", $cbport), H).handle_request()
ok = got.get("code") == ["CODE123"] and got.get("state") == ["STATE1"]
print("  ✓ Authenticated, 83 tool(s) available" if ok else "  Authorization failed", file=sys.stderr)
sys.exit(0 if ok else 1)
EOF
chmod 0755 "$work/stubs/t3" "$work/stubs/hermes"
export PATH="$work/stubs:$PATH"

# 1. The default sign-in: approval with the pairing credential at access auto, callback
#    delivered, nothing secret in the output, no revocation.
out=$("$script" 2>&1) && rc=0 || rc=$?
check "sign-in exits 0 (rc $rc): $out" [ "$rc" -eq 0 ]
check "the sign-in is reported" grep -q "signed in to $t3_url as the MCP server t3code with access auto" <<< "$out"
check "the pairing token is created with both scopes" grep -q "^t3 auth pairing create --scope orchestration:read --scope orchestration:operate --ttl 10m --label hermes-mcp --json$" "$calls"
check "hermes mcp login is run for the server" grep -q "^hermes mcp login t3code --flow browser$" "$calls"
check "the approval carries the pairing credential, the access and the request" python3 -I -c '
import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if d["decision"] == {"_tag": "pairing-code", "access": "auto", "code": "PAIRSECRET"}
         and d["authorization"]["client_id"] == "cid" and d["authorization"]["state"] == "STATE1"
         and d["authorization"]["redirect_uri"].endswith("/callback") else 1)' "$work/decision.json"
# shellcheck disable=SC2016  # $1 is the argument after _, expanded by the inner bash
check "no revocation after a success" bash -c '! grep -q "pairing revoke" "$1"' _ "$calls"
# shellcheck disable=SC2016  # $1 is the argument after _, expanded by the inner bash
check "no secret in the output" bash -c '! grep -q -e PAIRSECRET -e CODE123 <<< "$1"' _ "$out"

# 2. --access read-only asks for the read scope only and approves read-only.
: > "$calls"
check "read-only sign-in" "$script" --access read-only --t3-url "$t3_url" >/dev/null 2>&1
check "read-only mints a read scope only" grep -q "^t3 auth pairing create --scope orchestration:read --ttl" "$calls"
check "read-only is approved as read-only" grep -q '"access": "read-only"' "$work/decision.json"

# 3. A refused approval: non-zero exit, the pairing token is revoked, the login is stopped.
: > "$calls"
touch "$work/refuse"
out=$("$script" 2>&1) && rc=0 || rc=$?
rm -f "$work/refuse"
check "a refused approval fails (rc $rc)" [ "$rc" -ne 0 ]
check "a refused approval is reported" grep -q "T3 refused the approval: HTTP 400" <<< "$out"
check "the unused pairing token is revoked" grep -q "^t3 auth pairing revoke pair-1$" "$calls"
# The stub login is found by its argv. The bracket keeps the pattern from matching this
# test's own command line (pgrep -f excludes only itself), and the script's trap kills the
# login a moment after the script exits, so the check waits up to two seconds.
login_gone() {
  for _ in $(seq 1 20); do
    pgrep -f "[s]tubs/hermes mcp login" >/dev/null || return 0
    sleep 0.1
  done
  return 1
}
check "the waiting login is stopped" login_gone

# 4. --dry-run prints the steps and calls nothing; a bad --access is refused.
: > "$calls"
out=$("$script" --dry-run)
# shellcheck disable=SC2016  # $1 is the argument after _, expanded by the inner bash
check "dry run lists the pairing, login, decision and callback steps" bash -c '[ "$(grep -c "^+ " <<< "$1")" -eq 4 ]' _ "$out"
check "dry run calls nothing" [ ! -s "$calls" ]
# shellcheck disable=SC2016  # $1 is the argument after _, expanded by the inner bash
check "a bad access level is refused" bash -c '! "$1" --access root >/dev/null 2>&1' _ "$script"

if [ "$fails" -ne 0 ]; then
  echo "$fails check(s) failed"
  exit 1
fi
echo "hermes-t3-login ok"
