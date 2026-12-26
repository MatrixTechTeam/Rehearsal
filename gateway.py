"""Rehearsal gateway: rehearse a delete on a fork, then apply it only after approval."""
import hashlib, json, os, re, secrets, subprocess, threading, time

from fastapi import Body, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse

DB_ID = os.environ["DB_ID"]                # the real database machine
APPROVAL_KEY = os.environ["APPROVAL_KEY"]  # only the human has this
AGENT_KEY = os.environ["AGENT_KEY"]        # the agent can only submit
if APPROVAL_KEY == AGENT_KEY or min(len(APPROVAL_KEY), len(AGENT_KEY)) < 8:
    raise SystemExit("AGENT_KEY and APPROVAL_KEY must differ and be at least 8 characters")
ALLOWED = {"orders": {"status"}}           # table -> columns that may be filtered
LOG = "audit.log"

app = FastAPI()
lock = threading.Lock()   # one operation at a time
pending = {}              # request id -> request waiting for a human


def vx(*args):
    r = subprocess.run(["vx", *args], capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"vx {args[0]} {args[1]} failed: {r.stderr.strip()}")
    return r.stdout


def sql(machine, query):
    return vx("machine", "exec", machine, "--", "psql", "-U", "postgres",
              "-v", "ON_ERROR_STOP=1", "-qXAtc", query).strip()


def fingerprint_sql(table):
    return (f"select count(*) || ':' || md5(coalesce(string_agg(t::text, ',' order by t::text), '')) "
            f"from {table} t")


def log(event, **data):
    prev = "0" * 64
    if os.path.exists(LOG):
        with open(LOG) as f:
            lines = f.read().splitlines()
        if lines:
            prev = json.loads(lines[-1])["hash"]
    entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, "prev": prev, **data}
    entry["hash"] = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
    with open(LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")


def build_delete(body):
    """Check the request strictly and turn it into SQL. Anything unexpected is refused."""
    table, flt = body.get("table"), body.get("filter")
    if body.get("action") != "delete_rows":
        raise HTTPException(400, "only delete_rows is supported")
    if not isinstance(table, str) or table not in ALLOWED:
        raise HTTPException(400, "table not allowed")
    if not isinstance(flt, dict) or not flt:
        raise HTTPException(400, "filter must not be empty")
    parts = []
    for col, val in sorted(flt.items()):
        if col not in ALLOWED[table]:
            raise HTTPException(400, "column not allowed")
        if not isinstance(val, str) or not re.fullmatch(r"[A-Za-z0-9_ -]{1,50}", val):
            raise HTTPException(400, "value not allowed")
        parts.append(f"{col} = '{val}'")
    return table, f"delete from {table} where " + " and ".join(parts)


def capture(name):
    sql(DB_ID, "checkpoint")
    vx("machine", "exec", DB_ID, "--", "sync")
    out = vx("machine", "capture", DB_ID, "--name", name)
    point = re.search(r"pnt_[0-9a-f]+", out).group()
    disk = re.search(r"dsk_[0-9a-f]+", out).group()
    vx("point", "wait", point)
    return point, disk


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


def check_key(key, expected=APPROVAL_KEY):
    if not secrets.compare_digest((key or "").encode(), expected.encode()):
        raise HTTPException(401, "wrong key")


# Approval screen, adapted from David's
PAGE = """<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rehearsal approvals</title>
<style>body{font-family:system-ui;max-width:700px;margin:2rem auto;padding:0 1rem}
.card{border:1px solid #888;border-radius:10px;padding:1rem;margin:1rem 0}
button{padding:.5rem 1rem;margin-right:.5rem}pre{white-space:pre-wrap}</style>
<h1>Waiting for approval</h1><button onclick="load()">Refresh</button><div id="list"></div>
<script>
let key = prompt('Approval key:') || '';
const list = document.getElementById('list');
function add(parent, tag, text) {
  const e = document.createElement(tag); e.textContent = text; parent.appendChild(e); return e;
}
async function call(path, method) {
  const res = await fetch(path, {method, headers: {'X-Approval-Key': key}});
  const data = await res.json();
  if (!res.ok) { alert(data.detail); throw new Error(data.detail); }
  return data;
}
async function decide(id, verb) {
  try { await call('/actions/' + id + '/' + verb, 'POST'); } finally { load(); }
}
async function load() {
  const items = await call('/actions', 'GET');
  list.textContent = items.length ? '' : 'Nothing waiting.';
  for (const a of items) {
    const card = add(list, 'div', ''); card.className = 'card';
    add(card, 'h3', 'Deletes ' + a.report.rows_deleted + ' rows from ' + a.report.table);
    add(card, 'pre', a.sql);
    add(card, 'p', 'Agent says: ' + a.reason);
    add(card, 'button', 'Approve').onclick = () => decide(a.id, 'approve');
    add(card, 'button', 'Reject').onclick = () => decide(a.id, 'reject');
  }
}
load();
</script>"""


@app.get("/", response_class=HTMLResponse)
def screen():
    return PAGE


@app.get("/actions")
def list_actions(x_approval_key: str = Header(None)):
    check_key(x_approval_key)
    return [{"id": rid, "sql": q["sql"], "reason": q["reason"], "report": q["report"]}
            for rid, q in list(pending.items())]


@app.post("/actions")
def create_action(body: dict = Body(...), x_agent_key: str = Header(None)):
    check_key(x_agent_key, AGENT_KEY)
    table, delete = build_delete(body)
    rid = secrets.token_hex(4)
    with lock:
        try:
            state, before, after = rehearse(rid, table, delete)
        except Exception as e:
            log("rehearsal_failed", request=rid, sql=delete, error=str(e))
            raise HTTPException(500, "rehearsal failed, action denied")
        report = {"table": table, "rows_before": before, "rows_after": after,
                  "rows_deleted": before - after}
        pending[rid] = {"table": table, "sql": delete, "state": state, "report": report,
                        "reason": str(body.get("reason", ""))[:200]}
        log("rehearsed", request=rid, sql=delete, report=report)
    return {"id": rid, "sql": delete, "report": report, "status": "waiting for approval"}


@app.post("/actions/{rid}/approve")
def approve(rid: str, x_approval_key: str = Header(None)):
    check_key(x_approval_key)
    with lock:
        req = pending.pop(rid, None)  # an approval can be used only once
        if not req:
            raise HTTPException(404, "no such pending request")
        try:
            point, _ = capture(f"restore-{rid}")
            # Lock the table, stop if the data changed since rehearsal, then delete.
            sql(DB_ID, f"begin; lock table {req['table']} in exclusive mode; "
                       f"select 1 / (case when ({fingerprint_sql(req['table'])}) = '{req['state']}' "
                       f"then 1 else 0 end); {req['sql']}; commit;")
        except Exception as e:
            log("apply_failed", request=rid, error=str(e))
            raise HTTPException(409, "not applied (data changed or a step failed), rehearse again")
        log("applied", request=rid, sql=req["sql"], restore_point=point)
    return {"status": "applied", "restore_point": point, "report": req["report"]}


@app.post("/actions/{rid}/reject")
def reject(rid: str, x_approval_key: str = Header(None)):
    check_key(x_approval_key)
    with lock:
        if not pending.pop(rid, None):
            raise HTTPException(404, "no such pending request")
        log("rejected", request=rid)
    return {"status": "rejected"}
