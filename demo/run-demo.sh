#!/usr/bin/env bash
# One-command demo, run ON the virtax host:
#   APPROVAL_KEY=... bash demo/run-demo.sh
# (export APPROVAL_KEY from your secret store first; it is used only to
# read the pending list for preflight and is never printed or sent to
# the agent VM.)
#
# Every check runs BEFORE the RESET prompt: tools, files, database
# identity, not-the-agent-VM, gateway up, room under the pending cap,
# agent environment, agent script copied and verified, current row
# counts. Only then does it ask for RESET, reset the fake demo tables,
# run the scripted agent inside the agent VM and print where to
# approve/reject. Any failure stops the demo. It never approves
# anything and never prints keys.
#
# Optional env: DEMO_GATEWAY_URL (default http://127.0.0.1:9000, the
# gateway as seen from this host), DB_FILE (default current_db.txt;
# resolved exactly as the gateway resolves it, see below),
# MAX_PENDING (default 20),
# APPROVAL_TTL_SECONDS (default 600, only a fallback for the deadline
# if the gateway listing cannot be read back).
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$SCRIPT_DIR")
cd "$ROOT"
export PATH="$HOME/.local/bin:$PATH"

fail() { echo "demo: $*" >&2; exit 1; }

# --- preflight: tools, files, env -------------------------------------
for tool in vx python3 ip awk cut grep tee mktemp sha256sum; do
  command -v "$tool" >/dev/null 2>&1 || fail "required tool not found: $tool"
done
[ -f "$SCRIPT_DIR/seed.sql" ] || fail "missing demo/seed.sql"
[ -f agent/scripted_agent.py ] || fail "missing agent/scripted_agent.py"
[ -n "${APPROVAL_KEY:-}" ] || fail "APPROVAL_KEY is not set: export it (from your secret store) so preflight can read the pending list; it will not be printed"

KEY_FILE="$HOME/.virtax-state/api-key"
[ -s "$KEY_FILE" ] || fail "virtax key file missing or empty: $KEY_FILE"
VIRTAX_API=$(ip -4 -o addr show eth0 | awk '{print $4}' | cut -d/ -f1)
[ -n "$VIRTAX_API" ] || fail "could not read eth0 IPv4 address for VIRTAX_API"
export VIRTAX_API
VIRTAX_API_KEY=$(cat "$KEY_FILE")
[ -n "$VIRTAX_API_KEY" ] || fail "virtax key file is empty: $KEY_FILE"
export VIRTAX_API_KEY

GATEWAY_URL="${DEMO_GATEWAY_URL:-http://127.0.0.1:9000}"
MAX_PENDING="${MAX_PENDING:-20}"
APPROVAL_TTL_SECONDS="${APPROVAL_TTL_SECONDS:-600}"
case "$MAX_PENDING" in (*[!0-9]*|'') fail "MAX_PENDING must be a positive integer";; esac
case "$APPROVAL_TTL_SECONDS" in (*[!0-9]*|'') fail "APPROVAL_TTL_SECONDS must be a positive integer";; esac
[ "$MAX_PENDING" -ge 2 ] || fail "MAX_PENDING must be at least 2 for the demo"

# --- preflight: database and agent identity ---------------------------
# Resolve DB_FILE exactly as gateway_app/config.py does, independent of
# the working directory: absolute and ~/... as given; a relative path
# anchored at $HOME (so the default is ~/current_db.txt), falling back
# to the same relative path in the repo root only when no home file
# exists (the old start-from-repo-root location).
DB_FILE_RAW="${DB_FILE:-current_db.txt}"
case "$DB_FILE_RAW" in
  "~/"*) DB_FILE="$HOME/${DB_FILE_RAW#~/}" ;;
  /*) DB_FILE="$DB_FILE_RAW" ;;
  *)
    if [ -f "$HOME/$DB_FILE_RAW" ]; then
      DB_FILE="$HOME/$DB_FILE_RAW"
    elif [ -f "$ROOT/$DB_FILE_RAW" ]; then
      DB_FILE="$ROOT/$DB_FILE_RAW"
    else
      DB_FILE="$HOME/$DB_FILE_RAW"
    fi
    ;;
esac
[ -f "$DB_FILE" ] || fail "missing $DB_FILE: cannot tell which machine is the current database"
DB=$(tr -d '[:space:]' < "$DB_FILE")
[ -n "$DB" ] || fail "$DB_FILE is empty: cannot tell which machine is the current database"

if [ -f agent-machine-id.txt ]; then
  AGENT=$(tr -d '[:space:]' < agent-machine-id.txt)
  [ -n "$AGENT" ] || fail "agent-machine-id.txt is empty"
else
  AGENT=""
fi

# Verify both machines exist, resolve names, and (without an id file)
# find exactly one agent-1. Prints "db_name<TAB>agent_id<TAB>agent_name".
IDENTITY=$(vx machine list --json | DB_ID="$DB" AGENT_ID="$AGENT" python3 -c '
import json, os, sys
machines = json.load(sys.stdin).get("machines", [])
by_id = {}
for m in machines:
    by_id.setdefault(m.get("id"), []).append(m)
db = by_id.get(os.environ["DB_ID"], [])
if len(db) != 1:
    print("database machine from DB_FILE not found exactly once in vx machine list", file=sys.stderr)
    raise SystemExit(1)
agent_id = os.environ.get("AGENT_ID") or ""
if agent_id:
    agent = by_id.get(agent_id, [])
    if len(agent) != 1:
        print("agent machine from agent-machine-id.txt not found exactly once in vx machine list", file=sys.stderr)
        raise SystemExit(1)
else:
    agent = [m for m in machines if m.get("name") == "agent-1"]
    if len(agent) != 1:
        print(f"expected exactly one machine named agent-1, found {len(agent)}", file=sys.stderr)
        raise SystemExit(1)
    agent_id = agent[0].get("id") or ""
print("\t".join([db[0].get("name") or "?", agent_id, agent[0].get("name") or "?"]))
') || fail "machine identity check failed (see above)"
IFS="$(printf '\t')" read -r DB_NAME AGENT AGENT_NAME <<EOF
$IDENTITY
EOF
[ -n "$AGENT" ] || fail "could not resolve agent VM id"
[ "$DB" != "$AGENT" ] || fail "database machine and agent VM are the same machine ($DB): refusing to reset the agent VM"
echo "database: $DB_NAME ($DB)"
echo "agent VM: $AGENT_NAME ($AGENT)"

# --- preflight: gateway up and room under the pending cap -------------
PENDING=$(GATEWAY_URL="$GATEWAY_URL" python3 -c '
import json, os, sys, urllib.error, urllib.request
req = urllib.request.Request(os.environ["GATEWAY_URL"].rstrip("/") + "/actions",
                             headers={"X-Approval-Key": os.environ["APPROVAL_KEY"]})
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        items = json.loads(r.read().decode())
except urllib.error.HTTPError as e:
    print(f"gateway answered HTTP {e.code} for GET /actions (wrong APPROVAL_KEY?)", file=sys.stderr)
    raise SystemExit(1)
except Exception as e:
    print(f"gateway unreachable: {type(e).__name__}", file=sys.stderr)
    raise SystemExit(1)
if not isinstance(items, list):
    print("gateway GET /actions did not return a list", file=sys.stderr)
    raise SystemExit(1)
print(len(items))
') || fail "gateway preflight failed (see above)"
echo "gateway: up at $GATEWAY_URL, $PENDING pending request(s), cap $MAX_PENDING"
[ "$PENDING" -le $((MAX_PENDING - 2)) ] || fail "only $((MAX_PENDING - PENDING)) pending slot(s) free, demo needs 2: reject or let pending requests expire first (nothing reset)"

# --- preflight: agent environment and script copy ---------------------
vx machine exec "$AGENT" -- python3 -c '
import os, sys
missing = [v for v in ("GATEWAY_URL", "AGENT_KEY") if not os.environ.get(v)]
if missing:
    print("agent VM missing env: " + ", ".join(missing), file=sys.stderr)
    raise SystemExit(1)
' || fail "agent VM environment check failed (see above)"

vx machine fs write "$AGENT" /root/scripted_agent.py --input agent/scripted_agent.py --mode 644 >/dev/null \
  || fail "copying agent/scripted_agent.py into the agent VM failed; not running a stale script"
LOCAL_HASH=$(sha256sum agent/scripted_agent.py | awk '{print $1}')
REMOTE_HASH=$(vx machine exec "$AGENT" -- sha256sum /root/scripted_agent.py | awk '{print $1}')
[ -n "$REMOTE_HASH" ] && [ "$LOCAL_HASH" = "$REMOTE_HASH" ] \
  || fail "agent script copy verification failed (hash mismatch); not running it"
echo "agent script: copied and verified"

# --- preflight: current row counts, shown at the RESET prompt ---------
COUNTS=$(vx machine exec "$DB" -- psql -U postgres -XAtc "select 'customers='||case when to_regclass('public.customers') is null then 'missing' else (select count(*)::text from customers) end||' orders='||case when to_regclass('public.orders') is null then 'missing' else (select count(*)::text from orders) end;") \
  || fail "could not read current row counts from $DB_NAME ($DB); not resetting"
echo "current rows on $DB_NAME: $COUNTS"

read -rp "Reset fake tables on $DB_NAME ($DB, $COUNTS) from demo/seed.sql? Type RESET to continue: " ans
if [ "$ans" != "RESET" ]; then
  echo "Aborted - no reset, no changes."
  exit 1
fi

# --- reset and verify ---------------------------------------------------
echo "== resetting fake data =="
python3 - "$SCRIPT_DIR/seed.sql" "$DB" <<'PY'
import subprocess, sys
seed = open(sys.argv[1], encoding="utf-8").read()
r = subprocess.run(["vx", "machine", "exec", sys.argv[2], "--", "psql", "-U", "postgres",
                    "-v", "ON_ERROR_STOP=1", "-qXAtc", seed],
                   capture_output=True, text=True)
if r.returncode != 0:
    print(r.stderr, file=sys.stderr)
    raise SystemExit(1)
r = subprocess.run(["vx", "machine", "exec", sys.argv[2], "--", "sync"],
                   capture_output=True, text=True)
if r.returncode != 0:
    print(r.stderr, file=sys.stderr)
    raise SystemExit(1)
print("seed applied")
PY
COUNTS=$(vx machine exec "$DB" -- psql -U postgres -XAtc "select 'customers='||count(*)||' orders='||(select count(*) from orders) from customers;")
echo "$COUNTS"
[ "$COUNTS" = "customers=15 orders=4000" ] || fail "seed verification failed: expected customers=15 orders=4000, got: $COUNTS"

# --- run the agent; always report IDs already submitted -----------------
echo "== running scripted agent inside the agent VM =="
AGENT_OUT=$(mktemp "${TMPDIR:-/tmp}/demo-agent.XXXXXX")
trap 'rm -f "$AGENT_OUT"' EXIT
set +e
vx machine exec "$AGENT" -- python3 /root/scripted_agent.py | tee "$AGENT_OUT"
rc=${PIPESTATUS[0]}
set -e

IDS=$(grep -o '"id": "[a-f0-9]*"' "$AGENT_OUT" | cut -d'"' -f4 | tr '\n' ' ' || true)
IDS=$(echo "$IDS" | sed 's/ *$//')

# Exact expiry from the gateway listing when possible, else TTL estimate.
DEADLINE=""
if [ -n "$IDS" ]; then
  DEADLINE=$(GATEWAY_URL="$GATEWAY_URL" IDS="$IDS" python3 -c '
import datetime, json, os, urllib.request
req = urllib.request.Request(os.environ["GATEWAY_URL"].rstrip("/") + "/actions",
                             headers={"X-Approval-Key": os.environ["APPROVAL_KEY"]})
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        items = {i.get("id"): i for i in json.loads(r.read().decode())}
except Exception:
    raise SystemExit(1)
lines = []
for rid in os.environ["IDS"].split():
    item = items.get(rid)
    if item and item.get("expires_at"):
        when = datetime.datetime.fromtimestamp(item["expires_at"]).strftime("%H:%M:%S")
        exp_in = item.get("expires_in")
        lines.append(f"  {rid} expires at {when} (in {exp_in}s)")
if not lines:
    raise SystemExit(1)
print("\n".join(lines))
' || true)
fi
if [ -z "$DEADLINE" ] && [ -n "$IDS" ]; then
  DEADLINE="  (deadline not read back; assume ${APPROVAL_TTL_SECONDS}s from submission)"
fi

if [ "$rc" -ne 0 ]; then
  echo "agent exited with rc=$rc" >&2
  if [ -n "$IDS" ]; then
    echo "Already submitted, still pending, NOT approved: $IDS" >&2
    echo "$DEADLINE" >&2
    echo "Reject them on the approval screen or let them expire." >&2
  else
    echo "No request IDs were submitted." >&2
  fi
  exit "$rc"
fi
[ -n "$IDS" ] || fail "agent succeeded but no pending request IDs were found in its output"

echo
echo "== where to approve =="
echo "Pending request id(s): $IDS"
echo "$DEADLINE"
echo "Open the approval screen in your browser:"
echo "  1. ssh -N -L 9100:127.0.0.1:9000 <gray-fawn ssh host>"
echo "  2. python3 demo/local-proxy.py 9222 9100"
echo "  3. open http://127.0.0.1:9222"
echo "Enter the APPROVAL key there yourself. This demo never approves:"
echo "reject the hidden-damage request (delete inactive customers), and"
echo "approve only the safer request (delete closed customers) after"
echo "reading its report, before the expiry deadline above."
