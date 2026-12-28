"""Gateway configuration and shared state (env, current DB, registries)."""
import os
import threading
import time

DB_ID = os.environ["DB_ID"]                # initial database machine, unless DB_FILE says otherwise
DB_FILE = os.environ.get("DB_FILE", "current_db.txt")  # current DB id, survives restarts (rollback switches it)
APPROVAL_KEY = os.environ["APPROVAL_KEY"]  # only the human has this
AGENT_KEY = os.environ["AGENT_KEY"]        # the agent can only submit
if APPROVAL_KEY == AGENT_KEY or min(len(APPROVAL_KEY), len(AGENT_KEY)) < 8:
    raise SystemExit("AGENT_KEY and APPROVAL_KEY must differ and be at least 8 characters")
ALLOWED = {"orders": {"status"}, "customers": {"status"}}  # table -> columns that may be filtered
# table -> column -> values the model may propose in planning (demo/seed.sql + tests).
# customers: seed has inactive/closed. orders: seed has open; tests/fork-test use real/test.
ALLOWED_VALUES = {"customers": {"status": {"inactive", "closed"}},
                  "orders": {"status": {"open", "real", "test"}}}
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY") or None  # optional: gateway starts without it
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-2.5-flash"
LOG = "audit.log"


def _parse_ttl(raw):
    """APPROVAL_TTL_SECONDS: seconds a pending approval stays approvable."""
    if raw is None or raw == "":
        return 600
    try:
        ttl = int(raw)
    except ValueError:
        raise SystemExit(f"APPROVAL_TTL_SECONDS must be a positive integer, got {raw!r}")
    if ttl <= 0:
        raise SystemExit(f"APPROVAL_TTL_SECONDS must be a positive integer, got {raw!r}")
    return ttl


APPROVAL_TTL_SECONDS = _parse_ttl(os.environ.get("APPROVAL_TTL_SECONDS"))
now = time.time   # injectable clock; tests replace config.now

lock = threading.Lock()   # one operation at a time
pending = {}              # request id -> request waiting for a human
applied = {}              # request id -> applied request that can still be rolled back


def _load_db_id():
    try:
        return open(DB_FILE).read().strip() or DB_ID
    except OSError:
        return DB_ID


def _save_db_id(machine):
    tmp = DB_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(machine + "\n")
    os.replace(tmp, DB_FILE)


DB_ID = _load_db_id()     # the current database machine; rollback rebinds this (via this module)
_save_db_id(DB_ID)
