"""Action building, rehearsal on a fork, capture/fork helpers, and rollback."""
import json
import re
import secrets
import time
from collections import Counter

from fastapi import HTTPException

from . import config
from .audit import log
from .vxclient import fingerprint_sql, sql, vx


def _log_best_effort(event, **data):
    """Log an internal failure without masking the real outcome. The
    audit log may itself be the thing that is broken."""
    try:
        log(event, **data)
    except Exception:
        pass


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


def build_update(body):
    """Check an update_rows request strictly and turn it into SQL.

    Shape: {"action": "update_rows", "table": ..., "filter": {"status": v},
    "set": {"status": v2}}. Only allowlisted tables, filter/set columns and
    values (config.ALLOWED_VALUES) pass, so the SQL is built entirely from
    allowlisted identifiers and enum values: no raw SQL, nothing to inject.
    status is the only filterable and settable column today. A no-op update
    (set value equals the filter value) is refused: it would burn a pending
    slot and an approval on changing nothing.
    """
    if set(body) - {"action", "table", "filter", "set", "reason"}:
        raise HTTPException(400, "unexpected fields")
    table, flt, st = body.get("table"), body.get("filter"), body.get("set")
    if not isinstance(table, str) or table not in config.ALLOWED:
        raise HTTPException(400, "table not allowed")
    if not isinstance(flt, dict) or not flt:
        raise HTTPException(400, "filter must not be empty")
    parts = []
    for col, val in sorted(flt.items()):
        if col not in config.ALLOWED[table]:
            raise HTTPException(400, "column not allowed")
        if not isinstance(val, str) \
                or val not in config.ALLOWED_VALUES.get(table, {}).get(col, set()):
            raise HTTPException(400, "value not allowed")
        parts.append(f"{col} = '{val}'")
    if not isinstance(st, dict) or len(st) != 1:
        raise HTTPException(400, "set must name exactly one column")
    (set_col, set_val), = st.items()
    if set_col not in config.SETTABLE.get(table, set()):
        raise HTTPException(400, "set column not allowed")
    if not isinstance(set_val, str) \
            or set_val not in config.ALLOWED_VALUES.get(table, {}).get(set_col, set()):
        raise HTTPException(400, "set value not allowed")
    if flt.get(set_col) == set_val:
        raise HTTPException(400, "update would change nothing (set value equals filter value)")
    sql_text = f"update {table} set {set_col} = '{set_val}' where " + " and ".join(parts)
    return table, sql_text, {"filter": dict(flt), "set": dict(st)}


def build_action(body):
    """Dispatch a submitted action. Returns (kind, table, sql, meta).

    delete_rows validation is exactly build_delete (the planner shares it);
    update_rows is build_update. Anything else is refused before any fork.
    """
    kind = body.get("action")
    if kind == "delete_rows":
        table, sql_text = build_delete(body)
        return kind, table, sql_text, {}
    if kind == "update_rows":
        table, sql_text, meta = build_update(body)
        return kind, table, sql_text, meta
    raise HTTPException(400, "only delete_rows and update_rows are supported")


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


def _harden_fork(fork, rid):
    """Before any action runs on a rehearsal fork: require a fresh random
    password for network (TCP) connections, end copied sessions, and verify
    local vx-exec access still works while passwordless TCP does not.
    The password stays in this process's memory only: never logged/returned."""
    password = secrets.token_urlsafe(32)
    terminate = ("select pg_terminate_backend(pid) from pg_stat_activity "
                 "where pid <> pg_backend_pid() and datname = current_database()")
    sql(fork, terminate)
    sql(fork, f"alter user postgres with password '{password}'")
    pgdata = sql(fork, "show data_directory")
    vx("machine", "exec", fork, "--", "bash", "-c",
       rf"sed -i -E 's/^(host[[:space:]].*)\btrust\b/\1 scram-sha-256/' {pgdata}/pg_hba.conf")
    sql(fork, "select pg_reload_conf()")
    sql(fork, terminate)
    sql(fork, "select 1")   # local socket access (the gateway's path) still works
    try:
        vx("machine", "exec", fork, "--", "psql", "-h", "127.0.0.1", "-U", "postgres",
           "-v", "ON_ERROR_STOP=1", "-qXAtc", "select 1")
    except Exception:
        pass    # expected: passwordless network connection refused
    else:
        raise RuntimeError("fork still accepts passwordless network connections")
    vx("machine", "exec", fork, "--env", f"PGPASSWORD={password}", "--",
       "psql", "-h", "127.0.0.1", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-qXAtc", "select 1")
    log("fork_hardened", request=rid, fork=fork)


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
                _log_best_effort("cleanup_failed", request=rid, error=str(e))
        raise
    stopped = True
    try:
        vx("machine", "stop", old, "--force", "--wait")  # stopped, not deleted
    except Exception as e:
        stopped = False
        _log_best_effort("rollback_old_stop_failed", request=rid, old_db=old,
                         new_db=candidate, error=str(e))
    result = {"status": "rolled back", "new_db": candidate, "old_db": old,
              "old_db_stopped": stopped, "rows": info["rows_before"]}
    try:
        log("rolled_back", request=rid, old_db=old, new_db=candidate,
            restore_point=info["restore_point"], rows=info["rows_before"])
    except Exception:
        # The switch already happened; say so plainly instead of
        # reporting a failed rollback that in fact succeeded.
        result["audit_logged"] = False
        result["message"] = ("rolled back, but the audit log write failed; "
                             "inspect audit.log and audit.log.head")
    return result


def rehearse(rid, table, statement, matched=None):
    """Run the statement on a hardened, egress-off fork and compare every
    table. matched=(column, value) additionally counts rows matching the
    filter before the statement runs (update_rows report/hidden damage)."""
    point = copy = net = fork = None
    try:
        point, disk = capture(f"rehearse-{rid}")
        copy = json.loads(vx("disk", "copy", disk, "--name", f"copy-{rid}", "--json"))["id"]
        vx("disk", "wait", copy)
        net = json.loads(vx("network", "create", "--name", f"net-{rid}", "--json"))["id"]
        fork = json.loads(vx("machine", "create", copy, "--point", point, "--name", f"fork-{rid}",
                             "--net", f"eth0={net}", "--wait", "--json"))["id"]
        vx("machine", "egress", fork, "eth0", "--none")  # must succeed before anything runs
        _harden_fork(fork, rid)
        tables = _public_tables(fork)
        states, snapshot = _all_table_state(fork, tables)
        matched_count = None
        if matched is not None:
            col, val = matched  # allowlisted column and enum value only
            matched_count = int(sql(fork, f"select count(*) from {table} "
                                          f"where {col} = '{val}'"))
        sql(fork, statement)
        damage = _damage_report(tables, snapshot, fork)
        return (states, damage, damage[table]["rows_before"],
                damage[table]["rows_after"], matched_count)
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
                _log_best_effort("cleanup_failed", request=rid, error=str(e))
