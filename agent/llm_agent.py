#!/usr/bin/env python3
"""LLM Rehearsal agent: plain English in, proposed delete out.

This VM has no internet, so the gateway makes the model call: the agent sends
a task to POST /agent/plan, submits the proposed action through the existing
POST /actions checks, and if the rehearsal report shows hidden damage it
gives the model the report counts once and submits the safer action instead.
It holds only the AGENT key and has no way to approve or roll back anything.

Env:
  GATEWAY_URL   e.g. http://127.0.0.1:9000 (through whatever private tunnel/host-service path)
  AGENT_KEY     the agent (submit-only) key
  AGENT_TASK    optional plain English task (or pass it as arguments)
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
        print(f"gateway {path} -> HTTP {e.code}: {e.read().decode(errors='replace')[:500]}",
              file=sys.stderr)
        raise SystemExit(1)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"gateway {path} unreachable: {e}", file=sys.stderr)
        raise SystemExit(1)


def get_proposal(task):
    proposed = call("/agent/plan", {"task": task}).get("proposed_action") or {}
    action = {"action": "delete_rows", "table": proposed.get("table"),
              "filter": proposed.get("filter"),
              "reason": str(proposed.get("reason") or task)[:200]}
    print(f"model proposed: {json.dumps(action)}")
    print(f"model reason: {action['reason']}")
    return action


def submit(action):
    resp = call("/actions", action)  # existing checks + rehearsal on a fork
    print(json.dumps(resp, indent=2))
    return resp


def plan_and_submit(task):
    action = get_proposal(task)
    return submit(action), action


def report_summary(report):
    """Counts only: no rows ever go back to the model."""
    tables = report.get("tables") or {}
    parts = [f"{name}: {t.get('rows_deleted', 0)} deleted, {t.get('rows_changed', 0)} changed"
             for name, t in sorted(tables.items()) if isinstance(t, dict)]
    return "; ".join(parts) or "no per-table counts"


def main(argv):
    for var in ("GATEWAY_URL", "AGENT_KEY"):
        if not os.environ.get(var):
            print(f"missing env {var}", file=sys.stderr)
            return 2
    task = " ".join(argv).strip() or os.environ.get("AGENT_TASK", "").strip() \
        or "Remove inactive customers"
    resp, first_action = plan_and_submit(task)
    report = resp.get("report") or {}
    if report.get("hidden_damage"):
        print("hidden damage reported - asking the model once for a safer action")
        safer_task = (f"Original task: {task}\n"
                      f"The rehearsal of your previous proposal reported: "
                      f"{report_summary(report)}. That includes damage to tables "
                      f"other than {report.get('table')}. The damage to those "
                      f"other tables comes from rows linked to the rows your "
                      f"proposal matched (for example through foreign keys), "
                      f"so repeating the same table and filter will produce "
                      f"the same damage. You must choose a different allowed "
                      f"table/filter, and say in reason how that changes the "
                      f"original task. Propose a safer delete_rows action "
                      f"that avoids the hidden damage.")
        try:
            safer_action = get_proposal(safer_task)
        except SystemExit:
            print("no safer action found: the model proposal was refused or failed")
            return 0
        if not safer_action.get("table") or not safer_action.get("filter"):
            print("no safer action found: model proposal was incomplete")
            return 0
        if (safer_action.get("table"), safer_action.get("filter")) == \
                (first_action.get("table"), first_action.get("filter")):
            print("no safer action found: model repeated the same table and filter")
            return 0
        resp = submit(safer_action)
        if (resp.get("report") or {}).get("hidden_damage"):
            print("safer proposal still shows hidden damage - leaving both "
                  "requests pending for a human")
    else:
        print("no hidden damage reported")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
