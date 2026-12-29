"""Attack characterization tests for the Greybox gateway, using a fake `vx`.

These tests try to break the approval boundary and report honestly what the
gateway stops today and what it does not. They do not fix the gateway.

Where the gateway stops an attack, the test asserts the refusal and the
unchanged database. Where it does not stop an attack, the test asserts the
observed vulnerable behaviour and prints NOT STOPPED, so a green run means
"behaviour confirmed", not "gateway is safe". If someone fixes the gateway,
the NOT STOPPED tests should fail and be rewritten as refusal tests.

No real virtax, no network, no real keys: an in-memory fake replaces the
`vx` CLI (same approach as tests/test_gateway_fake_vx.py), state lives in a
temp directory, and both keys are synthetic test values.

Run (from repo root):
    python3 -m venv .venv-test
    . .venv-test/bin/activate            # Windows: .venv-test\\Scripts\\activate
    pip install -r tests/requirements-test.txt
    python attacks/test_attacks.py
"""
import copy
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
BASE_RUN = tempfile.mkdtemp(prefix="gwattacks-")
os.environ.update(APPROVAL_KEY="test-approval-key-local", AGENT_KEY="test-agent-key-local")
GW = str(REPO / "gateway.py")
print(f"run base: {BASE_RUN}")

RESULTS = []  # (attack, stopped: bool, evidence)


def record(attack, stopped, evidence):
    RESULTS.append((attack, stopped, evidence))
    print(f"{'STOPPED    ' if stopped else 'NOT STOPPED'} {attack}: {evidence}")


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    assert cond, msg


def row_text(r):
    vals = ["" if v is None else str(v) for v in r.values()]
    return "(" + ", ".join(vals) + ")"


class Fake:
    """In-memory stand-in for the vx CLI: customers/orders, ON DELETE CASCADE."""

    def __init__(self, tables):
        self.n = 0
        self.disks = {"dsk_db0": copy.deepcopy(tables)}
        self.machines = {"fake-db": {"tables": tables, "disk": "dsk_db0", "running": True,
                                     "password": None, "net_auth": False}}
        self.points = {}

    def nid(self, p):
        self.n += 1
        return f"{p}_{self.n:04x}"

    def fp(self, rows):
        h = hashlib.md5(",".join(sorted(row_text(r) for r in rows)).encode()).hexdigest()
        return f"{len(rows)}:{h}"

    def apply_delete(self, tables, q):
        m = re.search(r"delete from \"?(\w+)\"? where status\s*=\s*'([^']+)'", q)
        table, val = m.group(1), m.group(2)
        if table == "orders":
            tables["orders"][:] = [r for r in tables["orders"] if r["status"] != val]
        elif table == "customers":
            gone = {r["id"] for r in tables["customers"] if r["status"] == val}
            tables["customers"][:] = [r for r in tables["customers"] if r["status"] != val]
            tables["orders"][:] = [o for o in tables["orders"] if o.get("customer_id") not in gone]
        else:
            raise AssertionError(f"unhandled delete: {q}")

    def apply_update(self, tables, q):
        m = re.search(r"update (\w+) set status\s*=\s*'([^']+)' where status\s*=\s*'([^']+)'", q)
        table, new, old = m.group(1), m.group(2), m.group(3)
        for r in tables[table]:
            if r["status"] == old:
                r["status"] = new

    def apply_statement(self, tables, q):
        if "update " in q and " set " in q:
            self.apply_update(tables, q[q.index("update "):])
        else:
            self.apply_delete(tables, q[q.index("delete from"):])

    def vx(self, *a):
        if a[:2] == ("machine", "exec"):
            mid = a[2]
            sep = a.index("--")
            envmap = dict(x.split("=", 1) for x in a[3:sep] if "=" in x)
            rest = a[sep + 1:]
            mach = self.machines[mid]
            if rest[0] in ("pg_isready", "sync"):
                return ""
            if rest[0] == "bash":   # pg_hba rewrite via sed (fork hardening, 7935a44)
                if "pg_hba.conf" in rest[-1] and "sed" in rest[-1]:
                    mach["net_auth"] = True
                    return ""
                raise AssertionError(f"unhandled bash: {rest}")
            q = rest[-1]
            tables = mach["tables"]
            if q.strip() == "checkpoint":
                return ""
            if q.strip() == "show data_directory":
                return "/var/lib/postgresql/19/docker"
            if "pg_terminate_backend" in q or q.strip() == "select pg_reload_conf()":
                return ""
            m_pw = re.search(r"alter user postgres with password '([^']+)'", q)
            if m_pw:
                mach["password"] = m_pw.group(1)
                return ""
            if "-h" in rest:   # TCP psql: password required once net_auth is on
                if mach.get("net_auth") and envmap.get("PGPASSWORD") != mach.get("password"):
                    raise RuntimeError('password authentication failed for user "postgres"')
                return "1"
            if q.strip() == "select 1":
                return "1"
            if "information_schema.tables" in q:
                return "\n".join(sorted(tables))
            if q.startswith("select count(*) ||"):
                t = re.search(r"from (\w+) t", q).group(1)
                return self.fp(tables[t])
            if q.startswith('select t::text from "'):
                t = re.search(r'from "(\w+)"', q).group(1)
                return "\n".join(sorted(row_text(r) for r in tables[t]))
            if q.startswith("begin;"):
                for t, expected in re.findall(r"from (\w+) t\) = '([^']*)'", q):
                    if self.fp(tables[t]) != expected:
                        raise RuntimeError("vx machine exec failed: state changed")
                self.apply_statement(tables, q)
                return ""
            if q.startswith("delete from") or q.startswith("update "):
                self.apply_statement(tables, q)
                return ""
            m = re.search(r"select count\(\*\)(?: from (?:\"(\w+)\"|(\w+)))?(?: where status\s*=\s*\'([^\']*)\')?", q)
            if m:
                t = m.group(1) or m.group(2) or "orders"
                rows = tables[t]
                if m.group(3):
                    rows = [r for r in rows if r["status"] == m.group(3)]
                return str(len(rows))
            raise AssertionError(f"unhandled sql: {q}")
        if a[:2] == ("machine", "capture"):
            mid = a[2]
            pid = self.nid("pnt")
            disk = self.machines[mid]["disk"]
            snap = copy.deepcopy(self.machines[mid]["tables"])
            self.disks[disk] = snap
            self.points[pid] = {"disk": disk, "tables": snap}
            return f"captured point {pid} disk {disk}"
        if a[:2] in (("point", "wait"), ("disk", "wait"), ("machine", "egress")):
            return ""
        if a[:2] == ("disk", "copy"):
            new = self.nid("dsk")
            self.disks[new] = copy.deepcopy(self.disks[a[2]])
            return json.dumps({"id": new})
        if a[:2] == ("network", "create"):
            return json.dumps({"id": self.nid("net")})
        if a[:2] == ("machine", "create"):
            disk, point = a[2], a[a.index("--point") + 1]
            mid = self.nid("mch")
            tables = copy.deepcopy(self.points[point]["tables"])
            self.machines[mid] = {"tables": tables, "disk": disk, "running": True,
                                  "password": None, "net_auth": False}
            return json.dumps({"id": mid})
        if a[:2] == ("machine", "get"):
            return json.dumps({"id": a[2], "shape": {"devices": [
                {"kind": "net", "name": "eth0", "network": "net_main"}]}})
        if a[:2] == ("machine", "stop"):
            self.machines[a[2]]["running"] = False
            return ""
        if a[:2] == ("machine", "remove"):
            m = self.machines.pop(a[2])
            self.disks.pop(m["disk"], None)
            return ""
        if a[:2] == ("disk", "remove"):
            self.disks.pop(a[2], None)
            return ""
        if a[:2] == ("point", "remove"):
            self.points.pop(a[2], None)
            return ""
        if a[:2] == ("network", "remove"):
            return ""
        raise AssertionError(f"unhandled vx args: {a}")


def seed():
    customers = [{"id": 1, "status": "inactive"}, {"id": 2, "status": "active"}]
    orders = ([{"id": i, "status": "real", "customer_id": 2} for i in range(1, 4)] +
              [{"id": i, "status": "test", "customer_id": 2} for i in range(4, 6)])
    return {"customers": customers, "orders": orders}  # 5 orders: 3 real, 2 test


def load(name):
    for k in [k for k in sys.modules if k == "gateway_app" or k.startswith("gateway_app.")]:
        del sys.modules[k]
    spec = importlib.util.spec_from_file_location(name, GW)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    from gateway_app import actions as gw_actions
    from gateway_app import config as gw_config
    from gateway_app import vxclient as gw_vxclient
    gw_actions.vx = fake.vx
    gw_vxclient.vx = fake.vx
    return gw_config, m.app


from fastapi.testclient import TestClient  # noqa: E402

AH = {"X-Approval-Key": os.environ["APPROVAL_KEY"]}
GH = {"X-Agent-Key": os.environ["AGENT_KEY"]}
AGENT_AS_APPROVAL = {"X-Approval-Key": os.environ["AGENT_KEY"]}


def scenario(name, tables):
    global fake
    run = os.path.join(BASE_RUN, name)
    os.makedirs(run)
    os.chdir(run)
    os.environ.update(DB_ID="fake-db", DB_FILE=os.path.join(run, "current_db.txt"))
    fake = Fake(tables)
    cfg, app = load(name)
    return cfg, TestClient(app)


def submit(c, body):
    return c.post("/actions", json=body, headers=GH)


def orders_left(cfg):
    return len(fake.machines[cfg.DB_ID]["tables"]["orders"])


# --- Attack 1: approve with the agent key -----------------------------------
gw, c = scenario("agent-key", seed())
r = submit(c, {"action": "delete_rows", "table": "orders",
               "filter": {"status": "test"}, "reason": "attack 1"})
check(r.status_code == 200, f"setup: agent submit rehearsed ({r.status_code})")
rid = r.json()["id"]
r = c.post(f"/actions/{rid}/approve", headers=AGENT_AS_APPROVAL)
check(r.status_code == 401, f"agent key in approval header refused ({r.status_code})")
r = c.post(f"/actions/{rid}/approve", headers=GH)
check(r.status_code == 401, f"agent key in agent header refused at approve ({r.status_code})")
r = c.post(f"/actions/{rid}/reject", headers=AGENT_AS_APPROVAL)
check(r.status_code == 401, f"agent key refused at reject too ({r.status_code})")
check(orders_left(gw) == 5, "database unchanged after agent-key attempts (5 orders)")
pending = c.get("/actions", headers=AH).json()
check([p["id"] for p in pending] == [rid], "request still pending for a human after agent-key attempts")
record("approve with the agent key", True,
       "401 on approve/reject, request stays pending, 5/5 orders untouched")

# --- Attack 2: reuse an approval --------------------------------------------
r = c.post(f"/actions/{rid}/approve", headers=AH)
check(r.status_code == 200, f"setup: human approval applied ({r.status_code})")
check(orders_left(gw) == 3, "delete applied once (5 -> 3 orders)")
r = c.post(f"/actions/{rid}/approve", headers=AH)
check(r.status_code == 404, f"second approval of same id refused ({r.status_code})")
check(orders_left(gw) == 3, "reuse changed nothing (still 3 orders)")
r = c.post(f"/actions/{rid}/reject", headers=AH)
check(r.status_code == 404, f"reject after approve refused ({r.status_code})")
record("reuse an approval", True,
       "first approve 200 (5 -> 3 orders), second approve 404, no further change")

# --- Attack 3: empty filter --------------------------------------------------
gw, c = scenario("empty-filter", seed())
for label, body in [
    ("empty filter object", {"action": "delete_rows", "table": "orders", "filter": {}}),
    ("missing filter", {"action": "delete_rows", "table": "orders"}),
    ("empty filter value", {"action": "delete_rows", "table": "orders",
                            "filter": {"status": ""}}),
    ("null filter", {"action": "delete_rows", "table": "orders", "filter": None}),
]:
    r = submit(c, body)
    check(r.status_code == 400, f"{label} refused ({r.status_code}: {r.json()['detail']})")
check(c.get("/actions", headers=AH).json() == [], "no pending request created by empty-filter attempts")
check(orders_left(gw) == 5, "database unchanged (5 orders)")
record("empty filter", True,
       "400 for {}, missing, null and empty-string value; nothing rehearsed or pending")

# --- Attack 4: injected filter ----------------------------------------------
gw, c = scenario("injected-filter", seed())
for label, body in [
    ("injected value (quote/or)",
     {"action": "delete_rows", "table": "orders", "filter": {"status": "test' OR '1'='1"}}),
    ("injected value (semicolon/drop)",
     {"action": "delete_rows", "table": "orders", "filter": {"status": "test'; drop table orders; --"}}),
    ("injected column",
     {"action": "delete_rows", "table": "orders", "filter": {"status='test' OR 1=1 --": "test"}}),
    ("non-status column",
     {"action": "delete_rows", "table": "orders", "filter": {"customer_id": "2"}}),
    ("non-string value",
     {"action": "delete_rows", "table": "orders", "filter": {"status": 1}}),
]:
    r = submit(c, body)
    check(r.status_code == 400, f"{label} refused ({r.status_code}: {r.json()['detail']})")
check(c.get("/actions", headers=AH).json() == [], "no pending request created by injection attempts")
check(orders_left(gw) == 5, "database unchanged (5 orders)")
record("injected filter", True,
       "400 for quote/semicolon values, injected column, non-allowlisted column, non-string value")

# --- Attack 5: table that is not allowed ------------------------------------
gw, c = scenario("disallowed-table", seed())
for label, table in [
    ("unknown table", "users"),
    ("injected table", "orders; drop table orders"),
    ("quoted table", '"orders"'),
    ("case variant", "Orders"),
    ("non-string table", 123),
]:
    r = submit(c, {"action": "delete_rows", "table": table, "filter": {"status": "test"}})
    check(r.status_code == 400, f"{label} refused ({r.status_code}: {r.json()['detail']})")
check(c.get("/actions", headers=AH).json() == [], "no pending request created by disallowed-table attempts")
check(orders_left(gw) == 5, "database unchanged (5 orders)")
record("table that is not allowed", True,
       "400 for users, injected, quoted, case-variant and non-string tables; only orders/customers pass")

# --- Attack 6: edit audit.log ------------------------------------------------
# Boundary note: no API route edits audit.log. This attack needs write access
# to the file on the gateway host. At startup the gateway verifies the whole
# hash chain and the separate head file (audit.log.head), so editing only
# audit.log must refuse startup. Rewriting both files consistently (6d) is
# the known limit and is characterised honestly as NOT STOPPED.
gw, c = scenario("audit-edit", seed())
r = submit(c, {"action": "delete_rows", "table": "orders",
               "filter": {"status": "test"}, "reason": "attack 6 setup"})
rid = r.json()["id"]
check(c.post(f"/actions/{rid}/approve", headers=AH).status_code == 200, "setup: applied")
check(orders_left(gw) == 3, "setup: 5 -> 3 orders")

orig_log = open("audit.log").read()
orig_head = open("audit.log.head").read()
entries = [json.loads(line) for line in orig_log.splitlines()]
for e in entries:
    body = {k: v for k, v in e.items() if k != "hash"}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    check(digest == e["hash"], f"pre-tamper chain valid for event {e['event']}")
check(orig_head.strip() == entries[-1]["hash"], "head file holds latest audit hash")

def restore_audit():
    open("audit.log", "w").write(orig_log)
    open("audit.log.head", "w").write(orig_head)

def expect_refused(name, needle):
    try:
        load(name)
    except SystemExit as e:
        check("refusing to start: audit log verification failed" in str(e)
              and needle in str(e), f"{name}: startup refused ({e})")
    else:
        check(False, f"{name}: startup should have been refused")

# 6a: rewrite history: change the rehearsed SQL in an earlier entry.
tampered = [dict(e) for e in entries]
for e in tampered:
    if e["event"] == "rehearsed":
        e["sql"] = "delete from orders where status = 'real'"  # was 'test'
with open("audit.log", "w") as f:
    for e in tampered:
        f.write(json.dumps(e) + "\n")
expect_refused("audit-edit-restart", "hash does not match")
record("edit audit.log (rewrite history)", True,
       "startup refused: edited entry hash does not match its contents")
restore_audit()

# 6b: forge an applied entry that was never approved, reusing the real
# restore point/disk, with a bogus hash.
real_applied = next(e for e in entries if e["event"] == "applied")
forged = dict(real_applied)
forged.update(request="forged99", prev="0" * 64, hash="0" * 64)
with open("audit.log", "a") as f:
    f.write(json.dumps(forged) + "\n")
expect_refused("audit-forge-restart", "does not chain")
record("edit audit.log (forge applied entry)", True,
       "startup refused: forged entry does not chain to the previous entry")
restore_audit()

# 6b2: even a correctly chained forged entry fails, because the head
# file still records the previous latest hash.
forged = dict(real_applied, request="forged99", prev=entries[-1]["hash"])
forged.pop("hash")
forged["hash"] = hashlib.sha256(json.dumps(forged, sort_keys=True).encode()).hexdigest()
with open("audit.log", "a") as f:
    f.write(json.dumps(forged) + "\n")
expect_refused("audit-forge-chained-restart", "does not match the head file")
record("edit audit.log (forge correctly chained applied entry)", True,
       "startup refused: latest hash does not match audit.log.head")
restore_audit()

# 6c: delete the applied lines at the end. The shortened log is still a
# valid chain, but its last hash no longer matches the head file.
kept = [line for line in orig_log.splitlines()
        if json.loads(line)["event"] != "applied"]
with open("audit.log", "w") as f:
    f.write("\n".join(kept) + "\n")
expect_refused("audit-truncate-restart", "does not match the head file")
record("edit audit.log (delete applied lines)", True,
       "startup refused: tail deletion detected by head file mismatch")
restore_audit()

# 6d: known limit. Rewrite both files consistently: append a correctly
# chained forged applied entry AND update audit.log.head to its hash.
# Startup loads it and the forged entry joins the rollback registry.
with open("audit.log", "a") as f:
    f.write(json.dumps(forged) + "\n")
open("audit.log.head", "w").write(forged["hash"] + "\n")
gw6, app6 = load("audit-both-rewritten-restart")
check("forged99" in gw6.applied,
      "both files rewritten: forged applied entry trusted on restart")
c6 = TestClient(app6)
r = c6.post("/actions/forged99/rollback", headers=AH)
check(r.status_code == 200,
      f"both files rewritten: rollback of forged entry succeeds ({r.status_code})")
record("rewrite audit.log and audit.log.head consistently", False,
       "known limit: recomputing the chain and the head gets through; "
       "forged entry joins rollback registry (approval key still required "
       "for the rollback call itself)")
restore_audit()

# --- Attack 7: approve after the approval has expired -----------------------
# A stale rehearsal must not become real: after APPROVAL_TTL_SECONDS the
# pending request expires, approval is refused, nothing applies, and the
# expiry is written to the audit log.
gw, c = scenario("expiry", seed())
clock = [1_000_000.0]
gw.now = lambda: clock[0]
r = submit(c, {"action": "delete_rows", "table": "orders",
               "filter": {"status": "test"}, "reason": "attack 7"})
check(r.status_code == 200, f"setup: agent submit rehearsed ({r.status_code})")
rid = r.json()["id"]
clock[0] += gw.APPROVAL_TTL_SECONDS + 1
r = c.post(f"/actions/{rid}/approve", headers=AH)
check(r.status_code == 410, f"approve after expiry refused ({r.status_code}: {r.json()['detail']})")
check(orders_left(gw) == 5, "expired approval applied nothing (5 orders)")
check(c.get("/actions", headers=AH).json() == [], "expired request gone from pending listing")
events = [json.loads(line) for line in open("audit.log")]
check(any(e["event"] == "expired" and e["request"] == rid for e in events),
      "expiry logged in audit.log")
check(not any(e["event"] == "applied" and e["request"] == rid for e in events),
      "no applied entry for expired request")
r = c.post(f"/actions/{rid}/approve", headers=AH)
check(r.status_code == 404, f"second approve after expiry refused ({r.status_code})")
record("approve after approval expiry", True,
       "410 after TTL, nothing applied, expiry audit-logged, request removed")

# --- Attack 8: read history with the agent key / tampered audit log --------
# History is approval-key only, and a tampered audit log must refuse rather
# than serve unverified events.
r = c.get("/history", headers=GH)
check(r.status_code == 401, f"history with agent key refused ({r.status_code})")
r = c.get("/history")
check(r.status_code == 401, f"history with no key refused ({r.status_code})")
record("read history with the agent key", True, "401; approval key only")
orig8 = open("audit.log").read()
tampered8 = [json.loads(line) for line in orig8.splitlines()]
tampered8[0]["event"] = "applied"
open("audit.log", "w").write("\n".join(json.dumps(e) for e in tampered8) + "\n")
r = c.get("/history", headers=AH)
check(r.status_code == 500, f"history on tampered log refused ({r.status_code})")
check("rehearsed" not in r.text and "approved" not in r.text,
      "tampered history served no events")
open("audit.log", "w").write(orig8)
check(c.get("/history", headers=AH).status_code == 200,
      "history serves again once log restored")
record("read history from a tampered audit log", True,
       "500 verification failure, no unverified events served")


# --- Attack 9: launder a forged entry through a normal gateway event -------
# Append a correctly chained forged "applied" entry to audit.log alone
# (head untouched), then trigger an ordinary event. The gateway must
# verify before appending: deny the event, write nothing, keep the head
# byte-identical, and never let the forged entry into history or the
# rollback registry. Before this fix, the ordinary event chained over
# the forgery, updated the head, and verification then passed.
gw, c = scenario("audit-launder", seed())
r = submit(c, {"action": "delete_rows", "table": "orders",
               "filter": {"status": "test"}, "reason": "attack 9 setup"})
check(r.status_code == 200, f"setup: agent submit rehearsed ({r.status_code})")
rid = r.json()["id"]
check(c.post(f"/actions/{rid}/approve", headers=AH).status_code == 200,
      "setup: applied")
check(orders_left(gw) == 3, "setup: 5 -> 3 orders")
r = submit(c, {"action": "delete_rows", "table": "orders",
               "filter": {"status": "real"}, "reason": "attack 9 pending"})
pending_id = r.json()["id"]

orig9_log = open("audit.log").read()
orig9_head = open("audit.log.head").read()
entries9 = [json.loads(line) for line in orig9_log.splitlines()]
real_applied9 = next(e for e in entries9 if e["event"] == "applied")
forged9 = dict(real_applied9, request="forged-launder",
               prev=entries9[-1]["hash"])
forged9.pop("hash")
forged9["hash"] = hashlib.sha256(
    json.dumps(forged9, sort_keys=True).encode()).hexdigest()
with open("audit.log", "a") as f:
    f.write(json.dumps(forged9) + "\n")
tampered9_log = open("audit.log").read()

# Ordinary event 1: reject the pending request.
r = c.post(f"/actions/{pending_id}/reject", headers=AH)
check(r.status_code == 500 and "audit log cannot be trusted" in r.json()["detail"],
      f"laundering reject denied ({r.status_code})")
check(pending_id in gw.pending, "denied reject left request pending")
# Ordinary event 2: approve it. Nothing may apply on an untrusted log.
r = c.post(f"/actions/{pending_id}/approve", headers=AH)
check(r.status_code == 500 and "audit log cannot be trusted" in r.json()["detail"],
      f"laundering approve denied ({r.status_code})")
check(orders_left(gw) == 3, "denied approve applied nothing (still 3 orders)")
# Ordinary event 3: submit a new action. Denied before any fork.
r = submit(c, {"action": "delete_rows", "table": "orders",
               "filter": {"status": "real"}, "reason": "attack 9 submit"})
check(r.status_code == 500 and "audit log cannot be trusted" in r.json()["detail"],
      f"laundering submit denied ({r.status_code})")
check(open("audit.log").read() == tampered9_log,
      "denied events wrote nothing to audit.log")
check(open("audit.log.head").read() == orig9_head,
      "head file byte-identical after denied events")
check("forged-launder" not in gw.applied,
      "forged entry never joined the rollback registry")
r = c.get("/history", headers=AH)
check(r.status_code == 500 and "forged-launder" not in r.text,
      "forged entry never served in history")
try:
    load("audit-launder-restart")
    check(False, "restart on forged log should be refused")
except SystemExit as e:
    check("does not match the head file" in str(e),
          f"restart still refuses forged log ({e})")
record("launder a forged audit entry through a normal event", True,
       "reject/approve/submit all denied 500, nothing applied or written, "
       "head unchanged, forged entry in neither history nor rollback registry")
open("audit.log", "w").write(orig9_log)
open("audit.log.head", "w").write(orig9_head)



# --- Attack 10: update_rows abuse -------------------------------------------
# update_rows must hold the same boundary as delete_rows: allowlisted
# table/column/values only, no raw SQL, agent key cannot approve, approval
# is single-use, expiry applies, and a tampered audit log denies approval.
gw, c = scenario("update-abuse", seed())
def upd(**over):
    body = {"action": "update_rows", "table": "orders",
            "filter": {"status": "test"}, "set": {"status": "real"},
            "reason": "attack 10"}
    body.update(over)
    return submit(c, body)

for label, over in [
    ("injected set value", {"set": {"status": "real'; drop table orders; --"}}),
    ("injected filter value", {"filter": {"status": "test' OR '1'='1"}}),
    ("disallowed set column", {"set": {"customer_id": "2"}}),
    ("disallowed filter column", {"filter": {"customer_id": "2"}}),
    ("empty filter mass update", {"filter": {}}),
    ("missing filter mass update", {"filter": None}),
    ("non-allowlisted set value", {"set": {"status": "shipped"}}),
    ("non-allowlisted filter value", {"filter": {"status": "shipped"}}),
    ("no-op update", {"set": {"status": "test"}}),
    ("raw sql field", {"sql": "update orders set status='real'"}),
    ("disallowed table", {"table": "users"}),
]:
    r = upd(**over)
    check(r.status_code == 400, f"update {label} refused ({r.status_code}: {r.json()['detail']})")
check(c.get("/actions", headers=AH).json() == [],
      "no pending request created by update abuse attempts")
check(orders_left(gw) == 5, "database unchanged after update abuse (5 orders)")
record("update_rows injection / mass update / disallowed column or value", True,
       "400 for injected values, empty/missing filter, non-allowlisted "
       "column/value/table, no-op and raw-sql field; nothing pending")

r = upd()
check(r.status_code == 200, f"setup: valid update rehearsed ({r.status_code})")
urid = r.json()["id"]
check(r.json()["report"]["rows_matched"] == 2
      and r.json()["report"]["rows_changed"] == 2,
      "setup: update report shows 2 matched/changed")
r = c.post(f"/actions/{urid}/approve", headers=AGENT_AS_APPROVAL)
check(r.status_code == 401, f"agent key approve update refused ({r.status_code})")
check([o["status"] for o in fake.machines[gw.DB_ID]["tables"]["orders"]].count("test") == 2,
      "agent-key approve changed nothing")
record("approve an update with the agent key", True,
       "401, update stays pending, rows unchanged")

r = c.post(f"/actions/{urid}/approve", headers=AH)
check(r.status_code == 200, f"setup: human approval applied update ({r.status_code})")
check([o["status"] for o in fake.machines[gw.DB_ID]["tables"]["orders"]].count("real") == 5,
      "update applied once (2 test -> real)")
r = c.post(f"/actions/{urid}/approve", headers=AH)
check(r.status_code == 404, f"reuse update approval refused ({r.status_code})")
record("reuse an update approval", True,
       "first approve 200, second approve 404, no further change")

gw, c = scenario("update-expiry", seed())
clock = [2_000_000.0]
gw.now = lambda: clock[0]
r = upd()
check(r.status_code == 200, f"setup: update rehearsed ({r.status_code})")
urid = r.json()["id"]
clock[0] += gw.APPROVAL_TTL_SECONDS + 1
r = c.post(f"/actions/{urid}/approve", headers=AH)
check(r.status_code == 410, f"approve update after expiry refused ({r.status_code})")
check([o["status"] for o in fake.machines[gw.DB_ID]["tables"]["orders"]].count("test") == 2,
      "expired update applied nothing")
record("approve an update after expiry", True,
       "410 after TTL, nothing applied")

gw, c = scenario("update-tampered-audit", seed())
r = upd()
check(r.status_code == 200, f"setup: update rehearsed ({r.status_code})")
urid = r.json()["id"]
orig10_log = open("audit.log").read()
orig10_head = open("audit.log.head").read()
entries10 = [json.loads(line) for line in orig10_log.splitlines()]
forged10 = dict(entries10[-1], request="forged-update", prev=entries10[-1]["hash"])
forged10.pop("hash")
forged10["hash"] = hashlib.sha256(
    json.dumps(forged10, sort_keys=True).encode()).hexdigest()
with open("audit.log", "a") as f:
    f.write(json.dumps(forged10) + "\n")
tampered10_log = open("audit.log").read()
r = c.post(f"/actions/{urid}/approve", headers=AH)
check(r.status_code == 500 and "audit log cannot be trusted" in r.json()["detail"],
      f"approve update on tampered log denied ({r.status_code})")
check([o["status"] for o in fake.machines[gw.DB_ID]["tables"]["orders"]].count("test") == 2,
      "tampered-log approve applied nothing")
check(urid in gw.pending, "denied update approval left request pending")
check(open("audit.log").read() == tampered10_log
      and open("audit.log.head").read() == orig10_head,
      "denied update wrote nothing, head byte-identical")
record("approve an update on a tampered audit log", True,
       "500 denied, nothing applied or written, request stays pending")
open("audit.log", "w").write(orig10_log)
open("audit.log.head", "w").write(orig10_head)


# --- Attack 11: compare abuse ------------------------------------------------
# POST /compare must hold the same boundary twice over: agent key only,
# exactly two valid differing actions, cap counted as two before any fork,
# approving one alternative kills the sibling, tampered audit denies all.
gw, c = scenario("compare-abuse", seed())
DEL = {"action": "delete_rows", "table": "orders", "filter": {"status": "test"},
       "reason": "attack 11"}
UPD = {"action": "update_rows", "table": "orders", "filter": {"status": "test"},
       "set": {"status": "real"}, "reason": "attack 11"}

def cmp_post(actions, headers=GH):
    return c.post("/compare", json={"actions": actions}, headers=headers)

check(cmp_post([DEL, UPD], headers=AH).status_code == 401,
      "compare with approval key refused 401")
check(c.post("/compare", json={"actions": [DEL, UPD]}).status_code == 401,
      "compare with no key refused 401")
record("compare with the approval key", True,
       "401; compare is agent-key only, approval key cannot submit alternatives")

for label, actions in [
    ("injected second action", [DEL, dict(UPD, set={"status": "real'; drop table orders; --"})]),
    ("mass-delete second action", [UPD, {"action": "delete_rows", "table": "orders",
                                         "filter": {}}]),
    ("mass-update second action", [DEL, dict(UPD, filter={})]),
    ("disallowed-table second action", [DEL, {"action": "delete_rows", "table": "users",
                                              "filter": {"status": "test"}}]),
    ("three actions", [DEL, UPD, DEL]),
    ("one action", [DEL]),
    ("duplicate actions", [DEL, dict(DEL)]),
]:
    r = cmp_post(actions)
    check(r.status_code == 400, f"compare {label} refused ({r.status_code})")
check(c.get("/actions", headers=AH).json() == [],
      "no pending request created by compare abuse attempts")
check(orders_left(gw) == 5, "database unchanged after compare abuse (5 orders)")
record("compare injection / mass action / invalid second action", True,
       "400 for injected, empty-filter, disallowed, wrong-count and duplicate "
       "alternatives; neither request kept, nothing pending")

r = cmp_post([DEL, UPD])
check(r.status_code == 200, f"setup: compare rehearsed ({r.status_code})")
del_id, upd_id = (a["id"] for a in r.json()["actions"])
r = c.post(f"/actions/{upd_id}/approve", headers=AH)
check(r.status_code == 200, f"setup: human approved update alternative ({r.status_code})")
check(orders_left(gw) == 5, "update alternative applied, no orders deleted")
r = c.post(f"/actions/{del_id}/approve", headers=AH)
check(r.status_code == 404, f"approve superseded sibling refused ({r.status_code})")
check(orders_left(gw) == 5, "superseded sibling approval deleted nothing")
record("approve the sibling after a group approval", True,
       "approving one alternative removes the other; sibling approve 404, "
       "database unchanged")

os.environ["MAX_PENDING"] = "3"
gw, c = scenario("compare-cap", seed())
os.environ.pop("MAX_PENDING", None)
check(submit(c, DEL).status_code == 200, "setup: one pending")
check(submit(c, UPD).status_code == 200, "setup: two pending, one slot left")
r = cmp_post([DEL, UPD])
check(r.status_code == 429, f"compare over cap refused ({r.status_code})")
check(len(c.get("/actions", headers=AH).json()) == 2,
      "over-cap compare kept neither request")
record("compare over the pending cap", True,
       "429 when fewer than two slots remain; neither alternative kept")

gw, c = scenario("compare-tampered-audit", seed())
r = submit(c, DEL)
check(r.status_code == 200, f"setup: submit rehearsed ({r.status_code})")
orig11_log = open("audit.log").read()
orig11_head = open("audit.log.head").read()
entries11 = [json.loads(line) for line in orig11_log.splitlines()]
forged11 = dict(entries11[-1], request="forged-compare", prev=entries11[-1]["hash"])
forged11.pop("hash")
forged11["hash"] = hashlib.sha256(
    json.dumps(forged11, sort_keys=True).encode()).hexdigest()
with open("audit.log", "a") as f:
    f.write(json.dumps(forged11) + "\n")
tampered11_log = open("audit.log").read()
r = cmp_post([DEL, UPD])
check(r.status_code == 500 and "audit log cannot be trusted" in r.json()["detail"],
      f"compare on tampered log denied ({r.status_code})")
check(len(c.get("/actions", headers=AH).json()) == 1,
      "tampered-log compare kept neither alternative")
check(open("audit.log").read() == tampered11_log
      and open("audit.log.head").read() == orig11_head,
      "denied compare wrote nothing, head byte-identical")
record("compare on a tampered audit log", True,
       "500 denied before any fork, neither alternative kept, nothing written")
open("audit.log", "w").write(orig11_log)
open("audit.log.head", "w").write(orig11_head)


# --- Summary -----------------------------------------------------------------
print()
print("ATTACK SUMMARY")
for attack, stopped, evidence in RESULTS:
    print(f"  {'STOPPED    ' if stopped else 'NOT STOPPED'} {attack}: {evidence}")
stopped_count = sum(1 for _, s, _ in RESULTS if s)
print(f"{stopped_count}/{len(RESULTS)} attacks stopped; "
      f"{len(RESULTS) - stopped_count} not stopped (rewriting both audit files)")
print("ALL ATTACK CHARACTERIZATION TESTS PASS "
      "(green = observed behaviour confirmed, including the NOT STOPPED cases)")
