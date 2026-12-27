"""Action building, rehearsal on a fork, capture/fork helpers, and rollback."""
import json
import re
import time

from fastapi import HTTPException

from . import config
from .audit import log
from .vxclient import fingerprint_sql, sql, vx


def build_delete(body):
    """Check the request strictly and turn it into SQL. Anything unexpected is refused."""
    table, flt = body.get("table"), body.get("filter")
    if body.get("action") != "delete_rows":
        raise HTTPException(400, "only delete_rows is supported")
    if not isinstance(table, str) or table not in config.ALLOWED:
        raise HTTPException(400, "table not allowed")
    if not isinstance(flt, dict) or not flt:
        raise HTTPException(400, "filter must not be empty")
    parts = []
    for col, val in sorted(flt.items()):
        if col not in config.ALLOWED[table]:
            raise HTTPException(400, "column not allowed")
        if not isinstance(val, str) or not re.fullmatch(r"[A-Za-z0-9_ -]{1,50}", val):
            raise HTTPException(400, "value not allowed")
        parts.append(f"{col} = '{val}'")
    return table, f"delete from {table} where " + " and ".join(parts)


def capture(name):
    sql(config.DB_ID, "checkpoint")
    vx("machine", "exec", config.DB_ID, "--", "sync")
    out = vx("machine", "capture", config.DB_ID, "--name", name)
    point = re.search(r"pnt_[0-9a-f]+", out).group()
    disk = re.search(r"dsk_[0-9a-f]+", out).group()
    vx("point", "wait", point)
    return point, disk


def machine_network(machine):
    info = json.loads(vx("machine", "get", machine, "--json"))
    for dev in info.get("shape", {}).get("devices", []):
        if dev.get("kind") == "net" and dev.get("network"):
            return dev["network"]
    raise RuntimeError(f"no network found for machine {machine}")


def wait_postgres(machine):
    for _ in range(30):
        try:
            vx("machine", "exec", machine, "--", "pg_isready", "-h", "127.0.0.1")
            return
        except Exception:
            time.sleep(2)
    raise RuntimeError(f"postgres did not start on {machine}")


def do_rollback(rid, info):
    """Build a fresh DB from the restore point next to the current one, verify it,
    then switch. On any failure before the switch the current DB stays in use."""
    old, candidate, copy = config.DB_ID, None, None
    try:
        net = machine_network(old)
        copy = json.loads(vx("disk", "copy", info["restore_disk"], "--name", f"rollback-{rid}",
                             "--json"))["id"]
        vx("disk", "wait", copy)
        # --point carries the point machine's kind and size (see vx machine create --help).
        candidate = json.loads(vx("machine", "create", copy, "--point", info["restore_point"],
                                  "--name", f"db-rollback-{rid}", "--net", f"eth0={net}",
                                  "--wait", "--json"))["id"]
        wait_postgres(candidate)
        count = int(sql(candidate, f"select count(*) from {info['table']}"))
        if count != info["rows_before"]:
            raise RuntimeError(f"row count on rollback machine is {count}, expected {info['rows_before']}")
        if info.get("state"):   # fingerprint from rehearsal, saved in the audit log at approve time
            restored = sql(candidate, fingerprint_sql(info["table"]))
            if restored != info["state"]:
                raise RuntimeError("fingerprint on rollback machine does not match the rehearsal state")
        config.DB_ID = candidate
        config._save_db_id(candidate)
    except Exception:
        for cmd in ([("machine", "stop", candidate, "--force", "--wait"),
                     ("machine", "remove", candidate, "--disks", "all")] if candidate else []) + \
                   ([("disk", "remove", copy)] if copy and not candidate else []):
            try:
                vx(*cmd)
            except Exception as e:
                log("cleanup_failed", request=rid, error=str(e))
        raise
    stopped = True
    try:
        vx("machine", "stop", old, "--force", "--wait")  # stopped, not deleted
    except Exception as e:
        stopped = False
        log("rollback_old_stop_failed", request=rid, old_db=old, new_db=candidate, error=str(e))
    log("rolled_back", request=rid, old_db=old, new_db=candidate,
        restore_point=info["restore_point"], rows=info["rows_before"])
    return {"status": "rolled back", "new_db": candidate, "old_db": old,
            "old_db_stopped": stopped, "rows": info["rows_before"]}


def rehearse(rid, table, delete):
    point = copy = net = fork = None
    try:
        point, disk = capture(f"rehearse-{rid}")
        copy = json.loads(vx("disk", "copy", disk, "--name", f"copy-{rid}", "--json"))["id"]
        vx("disk", "wait", copy)
        net = json.loads(vx("network", "create", "--name", f"net-{rid}", "--json"))["id"]
        fork = json.loads(vx("machine", "create", copy, "--point", point, "--name", f"fork-{rid}",
                             "--net", f"eth0={net}", "--wait", "--json"))["id"]
        vx("machine", "egress", fork, "eth0", "--none")  # must succeed before anything runs
        state = sql(fork, fingerprint_sql(table))
        before = int(state.split(":")[0])
        sql(fork, delete)
        after = int(sql(fork, f"select count(*) from {table}"))
        return state, before, after
    finally:
        cleanup = []
        if fork:
            cleanup += [("machine", "stop", fork, "--force", "--wait"),
                        ("machine", "remove", fork, "--disks", "all")]
        elif copy:
            cleanup.append(("disk", "remove", copy))
        if net:
            cleanup.append(("network", "remove", net))
        if point:
            cleanup.append(("point", "remove", point))
        for cmd in cleanup:
            try:
                vx(*cmd)
            except Exception as e:
                log("cleanup_failed", request=rid, error=str(e))
