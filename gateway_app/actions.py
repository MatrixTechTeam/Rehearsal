"""Action building, rehearsal on a fork, capture/fork helpers, and rollback."""
import json
import re
import time
from collections import Counter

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


def _public_tables(machine):
    out = sql(machine, "select table_name from information_schema.tables "
                       "where table_schema = 'public' and table_type = 'BASE TABLE' order by table_name")
    names = [line.strip() for line in out.splitlines()
             if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", line.strip())]
    if not names:
        raise RuntimeError("no public tables found")
    return names


def _table_rows(machine, table):
    out = sql(machine, f'select t::text from "{table}" t order by t::text')
    return out.splitlines() if out else []


def _all_table_state(machine, tables):
    states, snapshot = {}, {}
    for t in tables:
        snapshot[t] = _table_rows(machine, t)
        states[t] = sql(machine, fingerprint_sql(t))
    return states, snapshot


def _damage_report(tables, before_snapshot, machine):
    """Per-table rows deleted/changed on the fork, including cascades and SET NULL.

    deleted = net row loss; changed = original rows whose content is no longer
    present (multiset difference) beyond those net deletions.
    """
    report = {}
    for t in tables:
        before, after = before_snapshot[t], _table_rows(machine, t)
        deleted = max(len(before) - len(after), 0)
        removed = sum((Counter(before) - Counter(after)).values())
        report[t] = {"rows_before": len(before), "rows_after": len(after),
                     "rows_deleted": deleted, "rows_changed": max(removed - deleted, 0)}
    return report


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
        # Verify EVERY table (count + fingerprint), not just the named one.
        tables_info = (info.get("report") or {}).get("tables") or {
            info["table"]: {"rows_before": info["rows_before"]}}
        states = info.get("states") or (
            {info["table"]: info["state"]} if isinstance(info.get("state"), str) else {})
        for t, tinfo in tables_info.items():
            count = int(sql(candidate, f'select count(*) from "{t}"'))
            if count != tinfo["rows_before"]:
                raise RuntimeError(f"row count on rollback machine for {t} is {count}, "
                                   f"expected {tinfo['rows_before']}")
            if states.get(t):   # fingerprints from rehearsal, saved in the audit log at approve time
                restored = sql(candidate, fingerprint_sql(t))
                if restored != states[t]:
                    raise RuntimeError(f"fingerprint on rollback machine does not match rehearsal state for {t}")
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
        tables = _public_tables(fork)
        states, snapshot = _all_table_state(fork, tables)
        sql(fork, delete)
        damage = _damage_report(tables, snapshot, fork)
        return states, damage, damage[table]["rows_before"], damage[table]["rows_after"]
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
