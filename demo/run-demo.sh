#!/usr/bin/env bash
# One-command demo, run ON the virtax host (gray-fawn):
#   bash demo/run-demo.sh
# Resets the fake demo tables ONLY after you type RESET at the prompt,
# then runs the scripted agent inside the agent VM and prints where to
# approve/reject. It never approves anything and never prints keys.
set -uo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$SCRIPT_DIR")
cd "$ROOT"
export PATH="$HOME/.local/bin:$PATH"
export VIRTAX_API="$(ip -4 -o addr show eth0 | awk '{print $4}' | cut -d/ -f1)"
export VIRTAX_API_KEY="$(cat "$HOME/.virtax-state/api-key")"

DB=$(cat current_db.txt)
AGENT=$(cat agent-machine-id.txt 2>/dev/null || \
  vx machine list --json | python3 -c "import json,sys; print([m['id'] for m in json.load(sys.stdin)['machines'] if m['name']=='agent-1'][0])")
echo "database: $DB"
echo "agent VM: $AGENT"

read -rp "Reset fake tables on $DB from demo/seed.sql? Type RESET to continue: " -r ans
if [ "$ans" != "RESET" ]; then
  echo "Aborted - no reset, no changes."
  exit 1
fi

echo "== resetting fake data =="
python3 - "$SCRIPT_DIR/seed.sql" "$DB" <<'PY'
import os, subprocess, sys
seed = open(sys.argv[1], encoding="utf-8").read()
r = subprocess.run(["vx", "machine", "exec", sys.argv[2], "--", "psql", "-U", "postgres",
                    "-v", "ON_ERROR_STOP=1", "-qXAtc", seed],
                   capture_output=True, text=True)
if r.returncode != 0:
    print(r.stderr)
    raise SystemExit(1)
subprocess.run(["vx", "machine", "exec", sys.argv[2], "--", "sync"], capture_output=True)
print("seed applied")
PY
vx machine exec "$DB" -- psql -U postgres -XAtc "select 'customers='||count(*) from customers;"
vx machine exec "$DB" -- psql -U postgres -XAtc "select 'orders='||count(*) from orders;"

echo "== running scripted agent inside the agent VM =="
[ -f agent/scripted_agent.py ] && \
  vx machine fs write "$AGENT" /root/scripted_agent.py --input agent/scripted_agent.py --mode 644 >/dev/null
vx machine exec "$AGENT" -- python3 /root/scripted_agent.py | tee /tmp/demo-agent.out
rc=${PIPESTATUS[0]}
if [ "$rc" -ne 0 ]; then
  echo "agent exited with rc=$rc - NOT approved, nothing applied beyond rehearsal"
  exit "$rc"
fi

IDS=$(grep -o '"id": "[a-f0-9]*"' /tmp/demo-agent.out | cut -d'"' -f4 | tr '\n' ' ')
echo
echo "== where to approve =="
echo "Pending request id(s): $IDS"
echo "Open the approval screen in your browser (SSH tunnel + local proxy, see README):"
echo "  ssh -o HostName=<gray-fawn public IP> -N -L 9100:127.0.0.1:9000 gray-fawn.boxd"
echo "  python3 local-http-proxy.py 9222 9100"
echo "  http://127.0.0.1:9222"
echo "Enter the APPROVAL key there yourself. This demo never approves: reject the"
echo "hidden-damage request, approve only what you have read."
