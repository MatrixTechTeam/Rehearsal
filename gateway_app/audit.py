"""Hash-chained audit log (audit.log) and rollback-registry rebuild on restart."""
import hashlib
import json
import os
import time

from . import config


def log(event, **data):
    prev = "0" * 64
    if os.path.exists(config.LOG):
        with open(config.LOG) as f:
            lines = f.read().splitlines()
        if lines:
            prev = json.loads(lines[-1])["hash"]
    entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, "prev": prev, **data}
    entry["hash"] = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
    with open(config.LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")


def load_applied():
    """Rebuild the rollback registry from audit.log, so a restart keeps rollbacks possible."""
    if not os.path.exists(config.LOG):
        return
    applied = config.applied
    with open(config.LOG) as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("event") == "applied" and e.get("restore_point") and e.get("restore_disk"):
                report = e.get("report") or {}
                raw_state = e.get("state")
                states = raw_state if isinstance(raw_state, dict) else (
                    {report.get("table", "orders"): raw_state} if raw_state else {})
                applied[e["request"]] = {"table": report.get("table", "orders"), "sql": e.get("sql", ""),
                                         "report": report, "restore_point": e["restore_point"],
                                         "restore_disk": e["restore_disk"], "states": states,
                                         "tables": e.get("tables") or list(states),
                                         "rows_before": report.get("rows_before")}
            elif e.get("event") == "rolled_back":
                applied.clear()   # a rollback clears older entries too
