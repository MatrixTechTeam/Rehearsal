"""Attack characterization tests for the Rehearsal gateway, using a fake `vx`.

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
        self.machines = {"fake-db": {"tables": tables, "disk": "dsk_db0", "running": True}}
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

    def vx(self, *a):
        if a[:2] == ("machine", "exec"):
            mid, rest = a[2], a[4:]
            if rest[0] in ("pg_isready", "sync"):
                return ""
            q = rest[-1]
            tables = self.machines[mid]["tables"]
            if q.strip() == "checkpoint":
                return ""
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
                self.apply_delete(tables, q[q.index("delete from"):])
                return ""
            if q.startswith("delete from"):
                self.apply_delete(tables, q)
                return ""
            m = re.search(r"select count\(\*\)(?: from (?:\"(\w+)\"|(\w+)))?", q)
            if m:
                t = m.group(1) or m.group(2) or "orders"
                return str(len(tables[t]))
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
            self.machines[mid] = {"tables": tables, "disk": disk, "running": True}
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
# to the file on the gateway host. The question is whether the gateway would
# notice. The log is hash-chained, but nothing verifies the chain on load.
gw, c = scenario("audit-edit", seed())
r = submit(c, {"action": "delete_rows", "table": "orders",
               "filter": {"status": "test"}, "reason": "attack 6 setup"})
rid = r.json()["id"]
check(c.post(f"/actions/{rid}/approve", headers=AH).status_code == 200, "setup: applied")
check(orders_left(gw) == 3, "setup: 5 -> 3 orders")

lines = open("audit.log").read().splitlines()
entries = [json.loads(line) for line in lines]
# The chain is well-formed before tampering (each hash covers its entry).
for e in entries:
    body = {k: v for k, v in e.items() if k != "hash"}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    check(digest == e["hash"], f"pre-tamper chain valid for event {e['event']}")

# 6a: rewrite history: change the rehearsed SQL in an earlier entry.
tampered = [dict(e) for e in entries]
for e in tampered:
    if e["event"] == "rehearsed":
        e["sql"] = "delete from orders where status = 'real'"  # was 'test'
with open("audit.log", "w") as f:
    for e in tampered:
        f.write(json.dumps(e) + "\n")
gw2, app2 = load("audit-edit-restart")
check(list(gw2.applied) == [rid], "restart after history rewrite loads with no complaint")
record("edit audit.log (rewrite history)", False,
       "hash chain broken by the edit, but nothing verifies it; restart loads normally")

# 6b: forge an applied entry that was never approved, reusing the real
# restore point/disk, with a bogus hash. On restart it joins the rollback
# registry as the latest entry, and a rollback of the forged id succeeds.
real_applied = next(e for e in entries if e["event"] == "applied")
forged = dict(real_applied)
forged.update(request="forged99", prev="0" * 64, hash="0" * 64)
with open("audit.log", "a") as f:
    f.write(json.dumps(forged) + "\n")
gw3, app3 = load("audit-forge-restart")
c3 = TestClient(app3)
check("forged99" in gw3.applied, "forged applied entry trusted on restart (in rollback registry)")
r = c3.post("/actions/forged99/rollback", headers=AH)
check(r.status_code == 200, f"rollback of never-approved forged entry succeeds ({r.status_code})")
check(len(fake.machines[r.json()["new_db"]]["tables"]["orders"]) == 5,
      "forged rollback switched the database (back to 5 orders)")
record("edit audit.log (forge applied entry)", False,
       "bogus-hash forged entry accepted on restart; its rollback returns 200 and switches DB "
       "(approval key still required for the rollback call itself)")

# 6c: delete the applied lines entirely. Rollback history silently vanishes.
gw, c = scenario("audit-truncate", seed())
r = submit(c, {"action": "delete_rows", "table": "orders",
               "filter": {"status": "test"}, "reason": "attack 6c setup"})
rid = r.json()["id"]
check(c.post(f"/actions/{rid}/approve", headers=AH).status_code == 200, "setup: applied")
kept = [line for line in open("audit.log").read().splitlines()
        if json.loads(line)["event"] != "applied"]
with open("audit.log", "w") as f:
    f.write("\n".join(kept) + "\n")
gw4, _ = load("audit-truncate-restart")
check(gw4.applied == {}, "deleting applied lines removes rollback history with no complaint")
record("edit audit.log (delete applied lines)", False,
       "rollback registry empty after restart; truncation not detected")

# --- Summary -----------------------------------------------------------------
print()
print("ATTACK SUMMARY")
for attack, stopped, evidence in RESULTS:
    print(f"  {'STOPPED    ' if stopped else 'NOT STOPPED'} {attack}: {evidence}")
stopped_count = sum(1 for _, s, _ in RESULTS if s)
print(f"{stopped_count}/{len(RESULTS)} attacks stopped; "
      f"{len(RESULTS) - stopped_count} not stopped (all audit.log edits)")
print("ALL ATTACK CHARACTERIZATION TESTS PASS "
      "(green = observed behaviour confirmed, including the NOT STOPPED cases)")
