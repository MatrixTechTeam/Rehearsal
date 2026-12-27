"""Rehearsal gateway: rehearse a delete on a fork, then apply it only after approval."""
import hashlib, json, os, re, secrets, subprocess, threading, time

from fastapi import Body, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse

DB_ID = os.environ["DB_ID"]                # initial database machine, unless DB_FILE says otherwise
DB_FILE = os.environ.get("DB_FILE", "current_db.txt")  # current DB id, survives restarts (rollback switches it)
APPROVAL_KEY = os.environ["APPROVAL_KEY"]  # only the human has this
AGENT_KEY = os.environ["AGENT_KEY"]        # the agent can only submit
if APPROVAL_KEY == AGENT_KEY or min(len(APPROVAL_KEY), len(AGENT_KEY)) < 8:
    raise SystemExit("AGENT_KEY and APPROVAL_KEY must differ and be at least 8 characters")
ALLOWED = {"orders": {"status"}}           # table -> columns that may be filtered
LOG = "audit.log"

app = FastAPI()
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


DB_ID = _load_db_id()     # the current database machine; rollback rebinds this
_save_db_id(DB_ID)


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


def _load_applied():
    """Rebuild the rollback registry from audit.log, so a restart keeps rollbacks possible."""
    if not os.path.exists(LOG):
        return
    with open(LOG) as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("event") == "applied" and e.get("restore_point") and e.get("restore_disk"):
                report = e.get("report") or {}
                applied[e["request"]] = {"table": report.get("table", "orders"), "sql": e.get("sql", ""),
                                         "report": report, "restore_point": e["restore_point"],
                                         "restore_disk": e["restore_disk"], "state": e.get("state"),
                                         "rows_before": report.get("rows_before")}
            elif e.get("event") == "rolled_back":
                applied.clear()   # a rollback clears older entries too


_load_applied()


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
    global DB_ID
    old, candidate, copy = DB_ID, None, None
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
        DB_ID = candidate
        _save_db_id(candidate)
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


def check_key(key, expected=APPROVAL_KEY):
    if not secrets.compare_digest((key or "").encode(), expected.encode()):
        raise HTTPException(401, "wrong key")


# Approval screen. Design system: .hstack/ui/DESIGN.md (inline build, approved 2026-12-27).
PAGE = """<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rehearsal approvals</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Familjen+Grotesk:wght@400;500;600&family=IBM+Plex+Mono:wght@400&display=swap" rel="stylesheet">
<style>
:root{
  --background:#18191b; --foreground:#eff0f1; --card:#222427; --card-foreground:#eff0f1;
  --popover:#2b2e31; --popover-foreground:#eff0f1; --primary:#eff0f1; --primary-foreground:#18191b;
  --secondary:#2b2e31; --secondary-foreground:#eff0f1; --muted:#2b2e31; --muted-foreground:#9c9ea3;
  --accent:#ff4a1f; --accent-foreground:#18191b; --destructive:#f94318; --border:#33363b; --ring:#ff4a1f;
  --success:#35c163;
  --sans:"Familjen Grotesk",system-ui,-apple-system,"Segoe UI",sans-serif;
  --mono:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace;
}
*{box-sizing:border-box}
[hidden]{display:none !important}
body{margin:0;background:var(--background);color:var(--foreground);font-family:var(--sans);font-size:14px;line-height:1.5}
.wrap{max-width:960px;margin:0 auto;padding:32px 24px 48px}
header{position:relative;padding-bottom:24px;border-bottom:1px solid var(--border)}
header::after{content:"";position:absolute;left:0;bottom:-1px;width:48px;height:4px;background:var(--accent)}
h1{margin:0;font-size:30px;line-height:1.1;font-weight:500;letter-spacing:-0.03em}
.subtitle{margin:8px 0 0;color:var(--muted-foreground);max-width:640px}
section{margin-top:32px}
.section-head{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:16px}
h2{margin:0;font-size:24px;line-height:1.15;font-weight:500;letter-spacing:-0.02em}
button{font-family:var(--sans);font-size:13px;font-weight:500;height:40px;padding:0 16px;border-radius:8px;
  border:1px solid transparent;cursor:pointer;transition:background-color 150ms ease-out,opacity 150ms ease-out}
button:disabled{opacity:0.55;cursor:wait}
button:focus-visible,input:focus-visible{outline:2px solid var(--ring);outline-offset:2px}
.btn-primary{background:var(--primary);color:var(--primary-foreground)}
.btn-primary:hover:not(:disabled){opacity:0.88}
.btn-secondary{background:var(--secondary);color:var(--secondary-foreground);border-color:var(--border)}
.btn-secondary:hover:not(:disabled){background:var(--card)}
.btn-ghost{background:transparent;color:var(--foreground)}
.btn-ghost:hover:not(:disabled){background:var(--secondary)}
.card{position:relative;background:var(--card);color:var(--card-foreground);border:1px solid var(--border);
  border-radius:12px;padding:24px;margin-bottom:16px;animation:enter 200ms ease-out both}
.card.pending::before{content:"";position:absolute;top:0;left:0;right:0;height:4px;background:var(--accent);border-radius:12px 12px 0 0}
@keyframes enter{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
.effect{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
.effect-num{font-size:20px;line-height:1.3;font-weight:500;font-variant-numeric:tabular-nums}
.effect-label{color:var(--muted-foreground)}
.counts{margin:12px 0 0;color:var(--muted-foreground);font-variant-numeric:tabular-nums}
.sql{font-family:var(--mono);font-size:13px;line-height:1.5;background:var(--secondary);color:var(--secondary-foreground);
  border-radius:8px;padding:12px 16px;margin:16px 0;white-space:pre-wrap;word-break:break-word;overflow-x:auto}
.reason{margin:0}
.reason .who{color:var(--muted-foreground)}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px;align-items:center}
.badge{display:inline-flex;align-items:center;height:24px;padding:0 8px;border-radius:8px;
  background:var(--secondary);color:var(--muted-foreground);font-size:13px;font-weight:500}
.badge.latest{color:var(--accent)}
.note{margin:0;color:var(--muted-foreground)}
.receipt{font-family:var(--mono);font-size:12px;line-height:1.4;color:var(--muted-foreground);
  border-top:1px solid var(--border);padding-top:12px;margin-top:16px;word-break:break-all}
.empty{color:var(--muted-foreground);margin:0;padding:8px 0}
.banner{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-top:16px;
  background:var(--secondary);border:1px solid var(--border);border-left:4px solid var(--destructive);
  border-radius:8px;padding:12px 16px}
.banner p{margin:0}
.keyform{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:24px;margin-top:16px}
.keyform label{display:block;font-size:13px;font-weight:500;margin-bottom:8px}
.keyrow{display:flex;gap:8px}
.keyrow input{flex:1;min-width:0;height:40px;background:var(--secondary);border:1px solid var(--border);border-radius:8px;
  color:var(--foreground);font-family:var(--sans);font-size:14px;padding:0 12px}
.hint{margin:12px 0 0;color:var(--muted-foreground);font-size:12px;line-height:1.4}
@media (max-width:640px){
  .wrap{padding:24px 16px 32px}
  h1{font-size:24px}
  .card{padding:16px}
  button{min-height:44px}
  .keyrow{flex-direction:column}
  .keyrow input{min-height:44px}
}
@media (prefers-reduced-motion:reduce){
  *,*::before,*::after{animation:none !important;transition:none !important}
}
</style>
<div class="wrap">
<header>
  <h1>Rehearsal</h1>
  <p class="subtitle">Effect reports from gateway rehearsals. Nothing runs on the real environment until you approve it.</p>
</header>
<form id="keyform" class="keyform">
  <label for="key">Approval key</label>
  <div class="keyrow">
    <input id="key" type="password" autocomplete="current-password" placeholder="Enter approval key">
    <button class="btn-primary" type="submit">Unlock</button>
  </div>
  <p class="hint">Kept only in this page's memory. Never sent to the agent.</p>
</form>
<div id="banner" class="banner" role="alert" hidden>
  <p id="banner-text"></p>
  <button id="retry" class="btn-secondary" type="button">Retry</button>
</div>
<section>
  <div class="section-head"><h2>Waiting for approval</h2><button id="refresh" class="btn-secondary" type="button">Refresh</button></div>
  <div id="list"><p class="empty">Enter the approval key to load requests.</p></div>
</section>
<section>
  <div class="section-head"><h2>Applied</h2></div>
  <div id="rollbacks"><p class="empty">Enter the approval key to load requests.</p></div>
</section>
</div>
<script>
let key = '';
const $ = (id) => document.getElementById(id);
const list = $('list'), rlist = $('rollbacks'), keyform = $('keyform'), keyInput = $('key');
function el(tag, cls, text, parent) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  if (parent) parent.appendChild(e);
  return e;
}
function fmt(n) { return Number(n).toLocaleString('en-US'); }
function setBusy(busy) {
  document.querySelectorAll('button').forEach((b) => { b.disabled = busy; });
}
function showError(msg) {
  $('banner-text').textContent = msg;
  $('banner').hidden = false;
}
function clearError() { $('banner').hidden = true; }
async function call(path, method) {
  let res;
  try {
    res = await fetch(path, {method, headers: {'X-Approval-Key': key}});
  } catch (e) {
    showError('Could not reach the gateway.');
    return null;
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (res.status === 401) {
      key = ''; keyInput.value = '';
      keyform.hidden = false;
      showError('Wrong approval key. Enter the current key and try again.');
      keyInput.focus();
    } else {
      showError(typeof data.detail === 'string' ? data.detail : 'Request failed.');
    }
    return null;
  }
  clearError();
  return data;
}
function effectHead(card, a) {
  const head = el('div', 'effect', null, card);
  el('span', 'effect-num', fmt(a.report.rows_deleted), head);
  el('span', 'effect-label', 'rows deleted from ' + a.report.table, head);
  el('p', 'counts', fmt(a.report.rows_before) + ' \\u2192 ' + fmt(a.report.rows_after) + ' rows in ' + a.report.table, card);
  el('pre', 'sql', a.sql, card);
}
function renderPending(items) {
  list.replaceChildren();
  if (!items.length) { el('p', 'empty', 'Nothing waiting.', list); return; }
  for (const a of items) {
    const card = el('article', 'card pending', null, list);
    effectHead(card, a);
    const reason = el('p', 'reason', null, card);
    el('span', 'who', 'Agent says: ', reason);
    reason.appendChild(document.createTextNode(a.reason));
    const actions = el('div', 'actions', null, card);
    const approve = el('button', 'btn-primary', 'Approve', actions);
    approve.type = 'button';
    approve.onclick = () => decide(a.id, 'approve');
    const reject = el('button', 'btn-ghost', 'Reject', actions);
    reject.type = 'button';
    reject.onclick = () => decide(a.id, 'reject');
  }
}
function renderApplied(done) {
  rlist.replaceChildren();
  if (!done.length) { el('p', 'empty', 'Nothing applied.', rlist); return; }
  for (const a of done) {
    const card = el('article', 'card', null, rlist);
    effectHead(card, a);
    const actions = el('div', 'actions', null, card);
    if (a.rollbackable) {
      el('span', 'badge latest', 'Latest \\u00b7 rollbackable', actions);
      const rollback = el('button', 'btn-secondary', 'Rollback', actions);
      rollback.type = 'button';
      rollback.onclick = () => decide(a.id, 'rollback');
    } else {
      el('span', 'badge', 'Applied', actions);
      el('p', 'note', 'Only the most recent applied request can be rolled back.', actions);
    }
    el('p', 'receipt', 'Request ' + a.id + (a.restore_point ? ' \\u00b7 Restore point ' + a.restore_point : '') +
      ' \\u00b7 ' + fmt(a.report.rows_before) + ' rows before', card);
  }
}
async function decide(id, verb) {
  setBusy(true);
  await call('/actions/' + id + '/' + verb, 'POST');
  await load();
}
async function load() {
  if (!key) { setBusy(false); return; }
  setBusy(true);
  const items = await call('/actions', 'GET');
  if (items === null) { setBusy(false); return; }
  renderPending(items);
  const done = await call('/rollbacks', 'GET');
  if (done !== null) renderApplied(done);
  setBusy(false);
}
keyform.addEventListener('submit', (e) => {
  e.preventDefault();
  key = keyInput.value.trim();
  if (!key) { keyInput.focus(); return; }
  keyform.hidden = true;
  load();
});
$('refresh').onclick = () => { if (key) load(); else keyInput.focus(); };
$('retry').onclick = () => { if (key) load(); else { $('banner').hidden = true; keyInput.focus(); } };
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
            point, disk = capture(f"restore-{rid}")
            # Lock the table, stop if the data changed since rehearsal, then delete.
            sql(DB_ID, f"begin; lock table {req['table']} in exclusive mode; "
                       f"select 1 / (case when ({fingerprint_sql(req['table'])}) = '{req['state']}' "
                       f"then 1 else 0 end); {req['sql']}; commit;")
        except Exception as e:
            log("apply_failed", request=rid, error=str(e))
            raise HTTPException(409, "not applied (data changed or a step failed), rehearse again")
        applied[rid] = {"table": req["table"], "sql": req["sql"], "report": req["report"],
                        "restore_point": point, "restore_disk": disk, "state": req["state"],
                        "rows_before": req["report"]["rows_before"]}
        log("applied", request=rid, sql=req["sql"], restore_point=point, restore_disk=disk,
            state=req["state"], report=req["report"])
    return {"status": "applied", "restore_point": point, "restore_disk": disk, "report": req["report"]}


@app.post("/actions/{rid}/reject")
def reject(rid: str, x_approval_key: str = Header(None)):
    check_key(x_approval_key)
    with lock:
        if not pending.pop(rid, None):
            raise HTTPException(404, "no such pending request")
        log("rejected", request=rid)
    return {"status": "rejected"}


@app.get("/rollbacks")
def list_rollbacks(x_approval_key: str = Header(None)):
    check_key(x_approval_key)
    latest = next(reversed(applied), None)   # only the most recent applied request can be rolled back
    return [{"id": rid, "sql": v["sql"], "report": v["report"], "rollbackable": rid == latest,
             "restore_point": v.get("restore_point")}
            for rid, v in list(applied.items())]


@app.post("/actions/{rid}/rollback")
def rollback(rid: str, x_approval_key: str = Header(None)):
    check_key(x_approval_key)   # approval key only; the agent key cannot roll back
    with lock:
        info = applied.get(rid)
        if not info:
            raise HTTPException(404, "no applied request to roll back")
        latest = next(reversed(applied), None)
        if rid != latest:
            log("rollback_refused", request=rid, latest=latest)
            raise HTTPException(409, "only the most recent applied request can be rolled back")
        try:
            result = do_rollback(rid, info)
        except Exception as e:
            log("rollback_failed", request=rid, error=str(e))
            raise HTTPException(409, "rollback failed, current database unchanged")
        applied.clear()  # one rollback, and older entries are cleared too
    return result
