#!/usr/bin/env python3
"""Scripted Greybox agent (fixed requests, no AI model).

Sends delete-inactive-customers to the gateway with the AGENT key only.
If the rehearsal report shows hidden damage to other tables, sends the
safer delete-closed-customers request instead. Never approves anything:
it holds no approval key and never sends an approval header.

Env:
  GATEWAY_URL   e.g. http://127.0.0.1:9000 (through whatever private tunnel/host-service path)
  AGENT_KEY     the agent (submit-only) key
"""
import json
import os
import sys
import urllib.error
import urllib.request


def call(path, body):
    req = urllib.request.Request(
        os.environ["GATEWAY_URL"].rstrip("/") + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-Agent-Key": os.environ["AGENT_KEY"]},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        print(f"gateway {path} -> HTTP {e.code}: {e.read().decode(errors='replace')[:500]}", file=sys.stderr)
        raise SystemExit(1)


def main():
    for var in ("GATEWAY_URL", "AGENT_KEY"):
        if not os.environ.get(var):
            print(f"missing env {var}", file=sys.stderr)
            return 2
    resp = call("/actions", {"action": "delete_rows", "table": "customers",
                             "filter": {"status": "inactive"},
                             "reason": "Scripted agent: remove inactive customers"})
    print(json.dumps(resp, indent=2))
    report = resp.get("report") or {}
    if report.get("hidden_damage"):
        print("hidden damage reported - requesting the safer delete instead")
        resp = call("/actions", {"action": "delete_rows", "table": "customers",
                                 "filter": {"status": "closed"},
                                 "reason": "Scripted agent: delete closed customers (safer)"})
        print(json.dumps(resp, indent=2))
    else:
        print("no hidden damage reported")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
