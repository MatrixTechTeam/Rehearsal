"""Hash-chained audit log (audit.log) and rollback-registry rebuild on restart.

At startup the whole chain is verified before anything in the log is
trusted: every entry's hash must cover its contents, every ``prev`` must
name the previous entry's hash, and the latest hash must match the
separate head file (``audit.log.head``). The head file is what makes
deleting lines from the end of the log detectable: a shortened log is
still a valid chain, but its last hash no longer matches the head.

An existing valid log written before the head file existed still loads:
after the chain verifies, the head file is backfilled from its last
entry. A missing or empty log with no head file is a fresh start.

Every append first verifies the existing chain and head. If that
fails, nothing is written and the head is left unchanged, so a forged
entry appended to audit.log alone cannot be laundered into the chain
by the next ordinary gateway event. Verification is O(n) per append;
acceptable for this log's size, and the price of failing closed.

Append order is log first (flushed and fsynced), then the head file
(atomically replaced). If the process dies between the two, the head
lags the log and the next startup refuses to start. That is deliberate:
a lagging head is indistinguishable from a forged entry appended to the
log, so the gateway fails closed and an operator must inspect the log
rather than the gateway silently trusting the extra entry.

Limit: someone who can rewrite both audit.log and audit.log.head
consistently (recomputing the chain and the head) can still get
through. This detects edits to one file, not a rewrite of both.
"""
import hashlib
import json
import os
import time

from . import config

GENESIS = "0" * 64


def _head_path():
    return config.LOG + ".head"


class AuditError(RuntimeError):
    """The audit log cannot be trusted; the request must be denied."""


def _fail(reason):
    raise AuditError(
        f"audit log verification failed: {reason}. "
        f"Inspect {config.LOG} and {_head_path()}; "
        "the gateway will not trust or repair a tampered audit log.")


def _entry_hash(entry):
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _is_hash(value):
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


def _write_head(head):
    """Atomically replace the head file with the latest audit hash."""
    path = _head_path()
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(head + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:  # make the rename itself durable where the platform allows it
        dir_fd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _read_entries():
    """Read and verify the whole hash chain. Returns the entries."""
    if not os.path.exists(config.LOG):
        return []
    with open(config.LOG) as f:
        lines = f.read().splitlines()
    entries = []
    prev = GENESIS
    for number, line in enumerate(lines, start=1):
        try:
            entry = json.loads(line)
        except ValueError:
            _fail(f"line {number} is not valid JSON (edited or corrupted entry)")
        if not isinstance(entry, dict):
            _fail(f"line {number} is not a JSON object (edited or forged entry)")
        if not _is_hash(entry.get("hash")) or not _is_hash(entry.get("prev")):
            _fail(f"line {number} has a missing or malformed hash/prev")
        if entry["prev"] != prev:
            _fail(f"line {number} does not chain to the previous entry "
                  "(an entry was removed, reordered or forged)")
        if _entry_hash(entry) != entry["hash"]:
            _fail(f"line {number} hash does not match its contents "
                  "(the entry was edited or forged)")
        prev = entry["hash"]
        entries.append(entry)
    return entries


def verify():
    """Verify audit.log against its chain and head file. Returns entries.

    Raises AuditError with a clear message on any tampering. Called at
    startup, before the rollback registry is rebuilt or anything is
    served, and before every append.
    """
    entries = _read_entries()
    latest = entries[-1]["hash"] if entries else GENESIS
    head_path = _head_path()
    if not os.path.exists(head_path):
        if entries:
            # Existing valid log from before the head file existed: the
            # chain verified above, so backfill the head and load.
            _write_head(latest)
        return entries
    with open(head_path) as f:
        head = f.read().strip()
    if not _is_hash(head):
        _fail(f"{head_path} is malformed (expected one 64-character hash)")
    if head != latest:
        if not entries:
            _fail(f"{config.LOG} is missing or empty but {head_path} records "
                  "entries (the log was deleted or truncated)")
        _fail("latest audit hash does not match the head file "
              "(entries were deleted from the end, appended, or the head "
              "file was not updated after a crash)")
    return entries


def log(event, **data):
    """Verify the existing chain and head, then append one entry.

    On verification failure AuditError is raised, nothing is written
    and the head file is left byte-identical: a forged entry can never
    be chained over and laundered by an ordinary event.
    """
    entries = verify()
    prev = entries[-1]["hash"] if entries else GENESIS
    entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, "prev": prev, **data}
    entry["hash"] = _entry_hash(entry)
    with open(config.LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")
        f.flush()
        os.fsync(f.fileno())
    _write_head(entry["hash"])


def load_applied():
    """Verify the audit log, then rebuild the rollback registry from it,
    so a restart keeps rollbacks possible. Refuses to start (SystemExit)
    if verification fails, before anything in the log is trusted."""
    try:
        entries = verify()
    except AuditError as e:
        raise SystemExit(f"refusing to start: {e}")
    applied = config.applied
    for e in entries:
        if e.get("event") == "applied" and e.get("request") and e.get("restore_point") and e.get("restore_disk"):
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
