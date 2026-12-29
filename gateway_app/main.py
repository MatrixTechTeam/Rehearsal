"""FastAPI routes: submit (agent), approve/reject/rollback (approval key), list.

The approval screen is the React app in web/, built to web/dist and mounted last.
"""
import math
import secrets
from pathlib import Path

from fastapi import Body, FastAPI, Header, HTTPException
from fastapi.staticfiles import StaticFiles

from . import config, planner
from .actions import build_action, capture, do_rollback, rehearse
from .audit import AuditError, load_applied, log, verify as verify_audit
from .vxclient import fingerprint_sql, sql

app = FastAPI()
load_applied()


def check_key(key, expected=config.APPROVAL_KEY):
    if not secrets.compare_digest((key or "").encode(), expected.encode()):
        raise HTTPException(401, "wrong key")


@app.post("/agent/plan")
def agent_plan(body: dict = Body(...), x_agent_key: str = Header(None)):
    """Ask the model for a proposed action. Agent key only; runs nothing."""
    check_key(x_agent_key, config.AGENT_KEY)
    if set(body) != {"task"} or not isinstance(body["task"], str) \
            or not body["task"].strip():
        raise HTTPException(400, 'body must be {"task": "..."}')
    if len(body["task"]) > planner.MAX_TASK_CHARS:
        raise HTTPException(413, f"task is too long (max {planner.MAX_TASK_CHARS} characters)")
    return {"proposed_action": planner.plan(body["task"].strip()),
            "status": "proposed only, not submitted"}


def _expired(req, at=None):
    return (config.now() if at is None else at) - req["created_at"] > config.APPROVAL_TTL_SECONDS


def _audit_denied():
    return HTTPException(
        500, "audit log cannot be trusted, request denied; "
             "inspect audit.log and audit.log.head")


def _verify_audit_or_deny():
    """No action may proceed, let alone apply, on an untrusted log."""
    try:
        verify_audit()
    except AuditError:
        raise _audit_denied()


def _log_or_deny(event, **data):
    try:
        log(event, **data)
    except AuditError:
        raise _audit_denied()


def _log_best_effort(event, **data):
    """For failure events on an already-denied path: never mask the denial."""
    try:
        log(event, **data)
    except Exception:
        pass


def _new_request_id(reserved=()):
    """128-bit request id, regenerated until unused, so a collision can
    never overwrite a pending or applied request. `reserved` holds ids
    minted earlier in the same request (compare) that are not pending yet."""
    while True:
        rid = secrets.token_hex(16)
        if rid not in config.pending and rid not in config.applied \
                and rid not in reserved:
            return rid


def _new_group_id():
    """128-bit compare group id, regenerated until it collides with no
    pending request id and no live group."""
    while True:
        gid = secrets.token_hex(16)
        if gid not in config.pending and gid not in config.applied and all(
                q.get("group_id") != gid for q in config.pending.values()):
            return gid


def _expire(rid):
    """Remove a pending request whose TTL has passed and log it once.
    Expired requests vanish from listings; approving or rejecting one
    afterwards is refused (410 at the moment of expiry, 404 once gone).
    The log write comes first: if the audit log cannot be trusted the
    request is denied and the pending entry is left in place."""
    if rid in config.pending:
        _log_or_deny("expired", request=rid,
                     group_id=config.pending[rid].get("group_id"),
                     ttl_seconds=config.APPROVAL_TTL_SECONDS)
        config.pending.pop(rid, None)


def _prune_expired():
    for rid, req in list(config.pending.items()):
        if _expired(req):
            _expire(rid)


def risk_of(report):
    """'high' if hidden damage, or any table loses at least RISK_ROWS rows,
    or at least half its rows. For update_rows, rows changed count toward
    the same thresholds as rows deleted. Computed from the stored
    rehearsal report; listing never re-runs a rehearsal. A table that
    started empty, or that gains rows, cannot trigger the loss rules."""
    if report.get("hidden_damage"):
        return "high"
    is_update = report.get("action") == "update_rows"
    for damage in (report.get("tables") or {}).values():
        before = damage.get("rows_before") or 0
        affected = damage.get("rows_deleted") or 0
        if is_update:
            affected += damage.get("rows_changed") or 0
        if affected <= 0:
            continue
        if affected >= config.RISK_ROWS:
            return "high"
        if before > 0 and affected * 2 >= before:
            return "high"
    return "normal"


@app.get("/actions")
def list_actions(x_approval_key: str = Header(None)):
    check_key(x_approval_key)
    with config.lock:
        _prune_expired()
        at = config.now()
        return [{"id": rid, "action": q.get("action", "delete_rows"),
                 "sql": q["sql"], "reason": q["reason"], "report": q["report"],
                 "expires_at": q["created_at"] + config.APPROVAL_TTL_SECONDS,
                 "expires_in": max(0, math.ceil(
                     q["created_at"] + config.APPROVAL_TTL_SECONDS - at)),
                 "risk": risk_of(q["report"]),
                 "group_id": q.get("group_id")}
                for rid, q in list(config.pending.items())]


# Audit event name -> history event name. Only these are served; internal
# events (fork_hardened, cleanup_failed, *_failed, rollback_refused) stay
# in the log for operators and are not history.
_HISTORY_EVENTS = {"rehearsed": "rehearsed", "applied": "approved",
                   "rejected": "rejected", "expired": "expired",
                   "rolled_back": "rolled_back", "superseded": "superseded"}
HISTORY_LIMIT_DEFAULT = 100
HISTORY_LIMIT_MAX = 500


@app.get("/history")
def history(limit: int = HISTORY_LIMIT_DEFAULT,
            x_approval_key: str = Header(None)):
    """Newest first, from the verified audit log. Approval key only.

    The whole chain and head file are verified before anything is served;
    a tampered log refuses with 500 rather than serving unverified events.
    Only safe fields leave: no keys, no row data, and no chain internals
    (hash/prev), fingerprints (state), restore ids or error strings.
    Response is capped: limit defaults to 100, maximum 500.
    """
    check_key(x_approval_key)
    if limit < 1 or limit > HISTORY_LIMIT_MAX:
        raise HTTPException(400, f"limit must be between 1 and {HISTORY_LIMIT_MAX}")
    with config.lock:
        try:
            entries = verify_audit()
        except AuditError:
            raise HTTPException(
                500, "audit log verification failed, history refused; "
                     "inspect audit.log and audit.log.head")
        events = []
        for entry in reversed(entries):
            kind = _HISTORY_EVENTS.get(entry.get("event"))
            if kind is None:
                continue
            report = entry.get("report") or {}
            event = {"event": kind, "time": entry.get("time"),
                     "request": entry.get("request")}
            if report.get("table"):
                event["table"] = report["table"]
            if "rows_deleted" in report:
                event["rows_deleted"] = report["rows_deleted"]
            if report.get("action"):
                event["action"] = report["action"]
            if "rows_changed" in report:
                event["rows_changed"] = report["rows_changed"]
            if report.get("set"):
                # Allowlisted column/enum value only; no row data.
                event["set"] = report["set"]
            if "hidden_damage" in report:
                event["hidden_damage"] = report["hidden_damage"]
            if entry.get("sql"):
                event["sql"] = entry["sql"]
            if entry.get("group_id"):
                event["group_id"] = entry["group_id"]
            if kind == "expired" and "ttl_seconds" in entry:
                event["ttl_seconds"] = entry["ttl_seconds"]
            events.append(event)
            if len(events) >= limit:
                break
        return events


def _make_report(kind, table, meta, damage, before, after, matched_count):
    if kind == "update_rows":
        target = damage[table]
        # Hidden damage for an update: anything beyond the matched rows
        # changing in the target table (extra rows changed, rows deleted
        # or inserted, matched rows not all changed), or any change in
        # another table (trigger/cascade side effects).
        hidden = (after != before or target["rows_deleted"] > 0
                  or target["rows_changed"] != matched_count
                  or any(t != table and (d["rows_deleted"] or d["rows_changed"])
                         for t, d in damage.items()))
        return {"action": kind, "table": table, "filter": meta["filter"],
                "set": meta["set"], "rows_before": before, "rows_after": after,
                "rows_matched": matched_count,
                "rows_changed": target["rows_changed"],
                "rows_deleted": target["rows_deleted"],
                "rows_changed_total": sum(d["rows_changed"] + d["rows_deleted"]
                                          for d in damage.values()),
                "tables": damage, "hidden_damage": hidden}
    return {"table": table, "rows_before": before, "rows_after": after,
            "rows_deleted": before - after, "tables": damage,
            "hidden_damage": any(t != table and (d["rows_deleted"] or d["rows_changed"])
                                 for t, d in damage.items())}


def _rehearse_pending(rid, body, kind, table, statement, meta, group_id=None):
    """Rehearse one validated action on its own hardened fork and build
    its pending entry. Writes no audit event and inserts nothing: the
    caller inserts and logs, so compare can keep neither request when
    either rehearsal fails. Caller holds the lock and has verified the
    audit log and the pending cap."""
    matched = next(iter(meta["filter"].items())) if kind == "update_rows" else None
    try:
        states, damage, before, after, matched_count = rehearse(
            rid, table, statement, matched=matched)
    except AuditError:
        raise _audit_denied()
    except Exception as e:
        _log_best_effort("rehearsal_failed", request=rid, sql=statement,
                         group_id=group_id, error=str(e))
        raise HTTPException(500, "rehearsal failed, action denied")
    report = _make_report(kind, table, meta, damage, before, after, matched_count)
    entry = {"action": kind, "table": table, "sql": statement,
             "state": states, "tables": list(damage), "report": report,
             "reason": str(body.get("reason", ""))[:200],
             "group_id": group_id, "created_at": config.now()}
    return entry, report


def _insert_pending(rid, entry):
    """Insert a rehearsed request and log it. If the audit write fails
    the pending entry is removed again: denied means nothing pending."""
    config.pending[rid] = entry
    try:
        log("rehearsed", request=rid, sql=entry["sql"], report=entry["report"],
            group_id=entry.get("group_id"))
    except AuditError:
        config.pending.pop(rid, None)
        raise _audit_denied()


@app.post("/actions")
def create_action(body: dict = Body(...), x_agent_key: str = Header(None)):
    check_key(x_agent_key, config.AGENT_KEY)
    kind, table, statement, meta = build_action(body)
    with config.lock:
        _prune_expired()
        if len(config.pending) >= config.MAX_PENDING:
            raise HTTPException(
                429, f"too many pending requests (max {config.MAX_PENDING}); "
                     "a human must approve or reject some first")
        _verify_audit_or_deny()   # before any fork is created
        rid = _new_request_id()
        entry, report = _rehearse_pending(rid, body, kind, table, statement, meta)
        _insert_pending(rid, entry)
    return {"id": rid, "action": kind, "sql": statement, "report": report,
            "group_id": None, "status": "waiting for approval"}


@app.post("/compare")
def compare_actions(body: dict = Body(...), x_agent_key: str = Header(None)):
    """Rehearse exactly two alternative actions, each on its own fork,
    and leave both pending under one group id for a human to choose.
    Agent key only. Atomic: if validation or either rehearsal fails,
    neither request is kept (no pending entries, no rehearsed audit
    events) and the forks are cleaned up by rehearse() itself.
    Approving one later removes the other; rejecting one leaves the
    other pending. A compare counts as two against the pending cap."""
    check_key(x_agent_key, config.AGENT_KEY)
    if set(body) != {"actions"} or not isinstance(body["actions"], list) \
            or len(body["actions"]) != 2 \
            or not all(isinstance(a, dict) for a in body["actions"]):
        raise HTTPException(
            400, 'body must be {"actions": [<action>, <action>]} with exactly two actions')
    built = [build_action(a) for a in body["actions"]]  # same validation as /actions
    # Identical alternatives are refused: comparing an action with itself
    # burns two forks and two pending slots to offer no choice.
    identities = [(kind, statement) for kind, _t, statement, _m in built]
    if identities[0] == identities[1]:
        raise HTTPException(400, "compare actions must differ")
    with config.lock:
        _prune_expired()
        if len(config.pending) + 2 > config.MAX_PENDING:
            raise HTTPException(
                429, f"too many pending requests (max {config.MAX_PENDING}); "
                     "a compare needs two free slots, a human must approve "
                     "or reject some first")
        _verify_audit_or_deny()   # before any fork is created
        group_id = _new_group_id()
        rids, entries = [], []
        for action_body, (kind, table, statement, meta) in zip(body["actions"], built):
            rid = _new_request_id(reserved=rids)
            try:
                entry, _report = _rehearse_pending(
                    rid, action_body, kind, table, statement, meta,
                    group_id=group_id)
            except HTTPException:
                # Keep neither: the sibling rehearsed so far is discarded
                # (internal audit note only, never a rehearsed event).
                for done_rid in rids:
                    _log_best_effort("compare_discarded", request=done_rid,
                                     group_id=group_id)
                raise
            rids.append(rid)
            entries.append(entry)
        inserted = []
        try:
            for rid, entry in zip(rids, entries):
                _insert_pending(rid, entry)
                inserted.append(rid)
        except HTTPException:
            for rid in inserted:   # audit failed mid-insert: keep neither
                config.pending.pop(rid, None)
            raise
    return {"group_id": group_id, "status": "waiting for approval",
            "actions": [{"id": rid, "action": entry["action"], "sql": entry["sql"],
                         "report": entry["report"], "group_id": group_id}
                        for rid, entry in zip(rids, entries)]}


@app.post("/actions/{rid}/approve")
def approve(rid: str, x_approval_key: str = Header(None)):
    check_key(x_approval_key)
    with config.lock:
        req = config.pending.get(rid)
        if req is not None and _expired(req):
            _expire(rid)
            raise HTTPException(410, "approval expired, rehearse again")
        if not req:
            raise HTTPException(404, "no such pending request")
        _verify_audit_or_deny()   # nothing applies on an untrusted log
        req = config.pending.pop(rid)  # an approval can be used only once
        try:
            point, disk = capture(f"restore-{rid}")
            # Lock EVERY rehearsed table, stop if any changed since rehearsal, then apply.
            locks = " ".join(f'lock table "{t}" in exclusive mode;' for t in req["tables"])
            checks = " and ".join(f"({fingerprint_sql(t)}) = '{req['state'][t]}'" for t in req["tables"])
            sql(config.DB_ID, f"begin; {locks} "
                              f"select 1 / (case when {checks} "
                              f"then 1 else 0 end); {req['sql']}; commit;")
        except Exception as e:
            _log_best_effort("apply_failed", request=rid, error=str(e))
            raise HTTPException(409, "not applied (data changed or a step failed), rehearse again")
        # The action has committed. A grouped sibling is superseded by
        # this approval: remove it now, before the audit write, so it
        # can never be approved as well. (A failed approval above, stale
        # or expired, never reaches here and leaves the sibling pending.)
        superseded = None
        if req.get("group_id"):
            for sib_id, sib in list(config.pending.items()):
                if sib.get("group_id") == req["group_id"]:
                    superseded = sib_id
                    config.pending.pop(sib_id, None)
        # Keep the in-memory rollback entry whatever happens to the
        # audit write next.
        config.applied[rid] = {"action": req.get("action", "delete_rows"),
                               "table": req["table"], "sql": req["sql"], "report": req["report"],
                               "restore_point": point, "restore_disk": disk, "states": req["state"],
                               "tables": req["tables"],
                               "rows_before": req["report"]["rows_before"]}
        try:
            log("applied", request=rid, sql=req["sql"], restore_point=point, restore_disk=disk,
                state=req["state"], tables=req["tables"], report=req["report"],
                group_id=req.get("group_id"))
            if superseded:
                log("superseded", request=superseded, group_id=req["group_id"],
                    superseded_by=rid)
        except Exception:
            raise HTTPException(500, {
                "status": "applied",
                "audit_logged": False,
                "message": (f"the {'update' if req.get('action') == 'update_rows' else 'delete'} "
                            "was applied and committed, but the "
                            "audit log write failed; rollback is available "
                            "from this process, inspect audit.log and "
                            "audit.log.head before restarting"),
                "restore_point": point, "restore_disk": disk,
                "group_id": req.get("group_id"), "superseded": superseded,
                "report": req["report"]})
    return {"status": "applied", "restore_point": point, "restore_disk": disk,
            "group_id": req.get("group_id"), "superseded": superseded,
            "report": req["report"]}


@app.post("/actions/{rid}/reject")
def reject(rid: str, x_approval_key: str = Header(None)):
    check_key(x_approval_key)
    with config.lock:
        req = config.pending.get(rid)
        if req is not None and _expired(req):
            _expire(rid)
            raise HTTPException(410, "approval expired, rehearse again")
        if rid not in config.pending:
            raise HTTPException(404, "no such pending request")
        # Rejecting one alternative leaves its grouped sibling pending:
        # the human may still approve the other.
        _log_or_deny("rejected", request=rid,
                     group_id=config.pending[rid].get("group_id"))
        group_id = config.pending.pop(rid, {}).get("group_id")
    return {"status": "rejected", "group_id": group_id}


@app.get("/rollbacks")
def list_rollbacks(x_approval_key: str = Header(None)):
    check_key(x_approval_key)
    latest = next(reversed(config.applied), None)   # only the most recent applied request can be rolled back
    return [{"id": rid, "sql": v["sql"], "report": v["report"], "rollbackable": rid == latest,
             "restore_point": v.get("restore_point")}
            for rid, v in list(config.applied.items())]


@app.post("/actions/{rid}/rollback")
def rollback(rid: str, x_approval_key: str = Header(None)):
    check_key(x_approval_key)   # approval key only; the agent key cannot roll back
    with config.lock:
        info = config.applied.get(rid)
        if not info:
            raise HTTPException(404, "no applied request to roll back")
        latest = next(reversed(config.applied), None)
        if rid != latest:
            _log_best_effort("rollback_refused", request=rid, latest=latest)
            raise HTTPException(409, "only the most recent applied request can be rolled back")
        _verify_audit_or_deny()   # no database switch on an untrusted log
        try:
            result = do_rollback(rid, info)
        except Exception as e:
            _log_best_effort("rollback_failed", request=rid, error=str(e))
            raise HTTPException(409, "rollback failed, current database unchanged")
        config.applied.clear()  # one rollback, and older entries are cleared too
    return result


WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"
if WEB_DIST.is_dir():
    app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="web")
