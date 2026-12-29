"""Fake-vx gateway tests: hidden damage, latest-only rollback, fingerprint checks.

No real virtax needed: an in-memory fake replaces the `vx` CLI, with customers/orders
tables and ON DELETE CASCADE (or SET NULL) behaviour.

Run (from repo root):
    python3 -m venv .venv-test
    . .venv-test/bin/activate            # Windows: .venv-test\\Scripts\\activate
    pip install -r tests/requirements-test.txt
    npm --prefix web install && npm --prefix web run build
    python tests/test_gateway_fake_vx.py

Windows: .venv-test\\Scripts\\python.exe tests\\test_gateway_fake_vx.py
Screen-serving checks run only if web/dist is built (npm --prefix web run build).
"""
import copy, hashlib, importlib.util, json, os, re, sys, tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
BASE_RUN = tempfile.mkdtemp(prefix="gwtest-")
os.environ.update(APPROVAL_KEY="test-approval-key-local", AGENT_KEY="test-agent-key-local")
GW = str(REPO / "gateway.py")
print(f"run base: {BASE_RUN}")


def row_text(r):
    vals = ["" if v is None else str(v) for v in r.values()]
    return "(" + ", ".join(vals) + ")"


class Fake:
    def __init__(self, tables, set_null=False):
        self.n = 0
        self.corrupt_rollback = False
        self.fail_harden = False
        self.seen_passwords = []
        self.hardened = []
        self.set_null = set_null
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
            if self.set_null:
                for o in tables["orders"]:
                    if o.get("customer_id") in gone:
                        o["customer_id"] = None
            else:  # ON DELETE CASCADE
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
            if rest[0] == "bash":   # pg_hba rewrite via sed
                if "pg_hba.conf" in rest[-1] and "sed" in rest[-1]:
                    mach["net_auth"] = True
                    self.hardened.append(mid)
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
                if self.fail_harden:
                    raise RuntimeError("vx machine exec failed: simulated hardening failure")
                mach["password"] = m_pw.group(1)
                self.seen_passwords.append(m_pw.group(1))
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
            m = re.search(r"select count\(\*\)(?: from (?:\"(\w+)\"|(\w+)))?(?: where status\s*=\s*'([^']*)')?", q)
            if m:
                t = m.group(1) or m.group(2) or "orders"
                rows = tables[t]
                if m.group(3):
                    rows = [r for r in rows if r["status"] == m.group(3)]
                return str(len(rows))
            raise AssertionError(f"unhandled sql: {q}")
        if a[:2] == ("machine", "capture"):
            mid = a[2]; pid = self.nid("pnt"); disk = self.machines[mid]["disk"]
            snap = copy.deepcopy(self.machines[mid]["tables"])
            self.disks[disk] = snap
            self.points[pid] = {"disk": disk, "tables": snap}
            return f"captured point {pid} disk {disk}"
        if a[:2] in (("point", "wait"), ("disk", "wait"), ("machine", "egress")):
            return ""
        if a[:2] == ("disk", "copy"):
            new = self.nid("dsk"); self.disks[new] = copy.deepcopy(self.disks[a[2]])
            return json.dumps({"id": new})
        if a[:2] == ("network", "create"):
            return json.dumps({"id": self.nid("net")})
        if a[:2] == ("machine", "create"):
            disk, point = a[2], a[a.index("--point") + 1]
            name = a[a.index("--name") + 1]
            mid = self.nid("mch")
            tables = copy.deepcopy(self.points[point]["tables"])
            if self.corrupt_rollback and name.startswith("db-rollback-"):
                rows = tables.get("orders") or tables.get("customers") or []
                if rows:
                    rows[0]["status"] = "tampered"
            self.machines[mid] = {"tables": tables, "disk": disk, "running": True,
                                  "password": None, "net_auth": False}
            return json.dumps({"id": mid})
        if a[:2] == ("machine", "get"):
            return json.dumps({"id": a[2], "shape": {"devices": [
                {"kind": "net", "name": "eth0", "network": "net_main"}]}})
        if a[:2] == ("machine", "stop"):
            self.machines[a[2]]["running"] = False; return ""
        if a[:2] == ("machine", "remove"):
            m = self.machines.pop(a[2]); self.disks.pop(m["disk"], None); return ""
        if a[:2] == ("disk", "remove"):
            self.disks.pop(a[2], None); return ""
        if a[:2] == ("point", "remove"):
            self.points.pop(a[2], None); return ""
        if a[:2] == ("network", "remove"):
            return ""
        raise AssertionError(f"unhandled vx args: {a}")


def seed_orders():
    customers = ([{"id": i, "status": "inactive"} for i in range(1, 11)] +
                 [{"id": i, "status": "closed"} for i in range(11, 16)])
    orders = ([{"id": i, "status": "real", "customer_id": 1} for i in range(1, 5001)] +
              [{"id": i, "status": "test", "customer_id": 1} for i in range(5001, 6001)])
    return {"customers": customers, "orders": orders}


def seed_demo():
    customers = ([{"id": i, "status": "inactive"} for i in range(1, 11)] +
                 [{"id": i, "status": "closed"} for i in range(11, 16)])
    orders = [{"id": n, "status": "open", "customer_id": (n - 1) // 400 + 1}
              for n in range(1, 4001)]
    return {"customers": customers, "orders": orders}


def load(name):
    # Fresh restart: drop cached gateway_app modules, re-import via the gateway.py shim,
    # and patch the fake vx into both bindings (actions.vx direct calls, vxclient.vx via sql()).
    for k in [k for k in sys.modules if k == "gateway_app" or k.startswith("gateway_app.")]:
        del sys.modules[k]
    spec = importlib.util.spec_from_file_location(name, GW)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    from gateway_app import actions as gw_actions
    from gateway_app import config as gw_config
    from gateway_app import vxclient as gw_vxclient
    gw_actions.vx = fake.vx
    gw_vxclient.vx = fake.vx
    return gw_config, m.app


from fastapi.testclient import TestClient
AH = {"X-Approval-Key": os.environ["APPROVAL_KEY"]}
GH = {"X-Agent-Key": os.environ["AGENT_KEY"]}


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg); assert cond, msg


def scenario(name, tables, set_null=False):
    global fake
    run = os.path.join(BASE_RUN, name)
    os.makedirs(run)
    os.chdir(run)
    os.environ.update(DB_ID="fake-db", DB_FILE=os.path.join(run, "current_db.txt"))
    fake = Fake(tables, set_null=set_null)
    cfg, app = load(name)
    return cfg, TestClient(app)


def do_delete(c, table, status):
    r = c.post("/actions", json={"action": "delete_rows", "table": table,
                                 "filter": {"status": status}, "reason": "t"}, headers=GH)
    assert r.status_code == 200, r.text
    return r.json()["id"], r.json()


# --- Scenario 1: two deletes in a row on orders; latest-only rollback; fingerprint enforcement
gw, c = scenario("orders", seed_orders())
a_id, a_resp = do_delete(c, "orders", "test")   # 6000 -> 5000
check(a_resp["report"]["rows_deleted"] == 1000 and a_resp["report"]["hidden_damage"] is False,
      "A: orders 1000 deleted, no hidden damage")
check(a_resp["report"]["tables"]["customers"]["rows_deleted"] == 0, "A: customers untouched in report")
r = c.post(f"/actions/{a_id}/approve", headers=AH); check(r.status_code == 200, "A approve 200")
b_id, b_resp = do_delete(c, "orders", "real")   # 5000 -> 0
r = c.post(f"/actions/{b_id}/approve", headers=AH); check(r.status_code == 200, "B approve 200")
check(list(gw.applied) == [a_id, b_id], "applied=[A,B] in order")
events = [json.loads(l) for l in open("audit.log")]
applied_ev = {e["request"]: e for e in events if e["event"] == "applied"}
check(isinstance(applied_ev[b_id]["state"], dict) and applied_ev[b_id]["state"]["orders"].startswith("5000:")
      and "customers" in applied_ev[b_id]["state"], "audit B saves all-table fingerprints")

root = c.get("/")
if root.status_code == 200 and "Greybox approvals" in root.text:
    bundle = re.search(r'src="(/assets/[^"]+\.js)"', root.text)
    js = c.get(bundle.group(1)).text if bundle else ""
    check("Enter approval key" in js and "Other tables affected" in js,
          "bundle has password field + other-tables copy")
else:
    print("SKIP screen checks: web/dist not built (run: npm --prefix web run build)")

r = c.post(f"/actions/{a_id}/rollback", headers=AH)
check(r.status_code == 409 and "only the most recent" in r.json()["detail"], "older rollback refused 409")
check(gw.DB_ID == "fake-db", "refusal left DB untouched")

gw2, gw2_app = load("orders2"); c2 = TestClient(gw2_app)
check(list(gw2.applied) == [a_id, b_id], "restart rebuilds [A,B]")
check(gw2.applied[b_id]["states"]["orders"] == applied_ev[b_id]["state"]["orders"]
      and "customers" in gw2.applied[b_id]["states"], "restart restores all-table states")

fake.corrupt_rollback = True
r = c2.post(f"/actions/{b_id}/rollback", headers=AH)
check(r.status_code == 409 and gw2.DB_ID == "fake-db", "fingerprint mismatch -> 409, current unchanged")
fake.corrupt_rollback = False
r = c2.post(f"/actions/{b_id}/rollback", headers=AH)
check(r.status_code == 200, f"latest rollback 200 ({r.text})")
new = r.json()["new_db"]
check(len(fake.machines[new]["tables"]["orders"]) == 5000
      and len(fake.machines[new]["tables"]["customers"]) == 15, "restored orders 5000 + customers 15")
check(gw2.applied == {}, "older entries cleared after rollback")
check(c2.post(f"/actions/{a_id}/rollback", headers=AH).status_code == 404, "A rollback after clear -> 404")

# --- Scenario 2: cascade hidden damage, rejected
gw, c = scenario("cascade", seed_demo())
x_id, x_resp = do_delete(c, "customers", "inactive")
rep = x_resp["report"]
check(rep["table"] == "customers" and rep["rows_deleted"] == 10, f"cascade: customers 10 deleted {rep}")
check(rep["tables"]["orders"]["rows_deleted"] == 4000 and rep["tables"]["orders"]["rows_changed"] == 0,
      f"cascade: orders 4000 hidden deletions {rep['tables']['orders']}")
check(rep["hidden_damage"] is True, "cascade: hidden_damage true")
check(c.post(f"/actions/{x_id}/reject", headers=AH).status_code == 200, "cascade: reject 200")
cur = fake.machines[gw.DB_ID]["tables"]
check(len(cur["customers"]) == 15 and len(cur["orders"]) == 4000, "cascade reject left DB unchanged")
check(len(fake.hardened) >= 1, "rehearsal fork was hardened (password set + network auth required)")
check(fake.machines["fake-db"]["password"] is None and fake.machines["fake-db"]["net_auth"] is False,
      "real DB auth unchanged (no password set, network auth still off)")
check(all(pw and pw not in open("audit.log").read() and pw not in json.dumps(rep)
          for pw in fake.seen_passwords),
      "fork passwords never appear in audit log or report")
fake.fail_harden = True
r = c.post("/actions", json={"action": "delete_rows", "table": "customers",
                             "filter": {"status": "closed"}, "reason": "harden-fail"}, headers=GH)
check(r.status_code == 500, f"hardening failure denies rehearsal ({r.status_code})")
check(c.get("/actions", headers=AH).json() == [], "hardening failure created no pending request")
fake.fail_harden = False
check(len(fake.machines["fake-db"]["tables"]["customers"]) == 15, "hardening failure left real DB unchanged")

# --- Scenario 3: second-table change after rehearsal must refuse the apply
gw, c = scenario("tamper", seed_demo())
y_id, y_resp = do_delete(c, "customers", "closed")
check(y_resp["report"]["rows_deleted"] == 5 and y_resp["report"]["hidden_damage"] is False,
      "tamper setup: closed delete has no hidden damage")
fake.machines[gw.DB_ID]["tables"]["orders"][0]["status"] = "tampered"   # change OTHER table after rehearsal
r = c.post(f"/actions/{y_id}/approve", headers=AH)
check(r.status_code == 409, f"second-table change refused at approve: {r.status_code} {r.text}")
cur = fake.machines[gw.DB_ID]["tables"]
check(len(cur["customers"]) == 15 and len(cur["orders"]) == 4000, "refused apply changed nothing")
y2_id, _ = do_delete(c, "customers", "closed")
check(c.post(f"/actions/{y2_id}/approve", headers=AH).status_code == 200, "re-rehearsed closed delete approves")
check(len(fake.machines[gw.DB_ID]["tables"]["customers"]) == 10, "customers 10 after approve")
r = c.post(f"/actions/{y2_id}/rollback", headers=AH)
check(r.status_code == 200, f"rollback 200 ({r.text})")
restored = fake.machines[r.json()["new_db"]]["tables"]
check(len(restored["customers"]) == 15 and len(restored["orders"]) == 4000
      and restored["orders"][0]["status"] == "tampered",
      "rollback restored all tables to rehearsed state (incl. tampered row)")

# --- Scenario 4: SET NULL counts as rows changed, not deleted
small = {"customers": [{"id": 1, "status": "inactive"}, {"id": 2, "status": "active"}],
         "orders": [{"id": i, "status": "open", "customer_id": 1} for i in range(1, 4)] +
                   [{"id": 4, "status": "open", "customer_id": 2}]}
gw, c = scenario("setnull", small, set_null=True)
z_id, z_resp = do_delete(c, "customers", "inactive")
rep = z_resp["report"]
check(rep["tables"]["orders"]["rows_deleted"] == 0 and rep["tables"]["orders"]["rows_changed"] == 3,
      f"SET NULL: orders 0 deleted / 3 changed {rep['tables']['orders']}")
check(rep["hidden_damage"] is True, "SET NULL: hidden_damage true")

gw4, _ = load("setnull2")
check(gw4.DB_ID == gw.DB_ID, "final restart keeps DB_ID")
# --- Scenario 5: audit.log verification at startup -------------------------
# The chain and the separate head file (audit.log.head) are verified before
# the rollback registry is trusted. Tampering with audit.log alone must
# refuse startup; rewriting both files consistently is the known limit.
gw, c = scenario("audit-verify", seed_demo())
av_id, _ = do_delete(c, "orders", "open")
check(c.post(f"/actions/{av_id}/approve", headers=AH).status_code == 200,
      "audit-verify setup: applied")
orig_log = open("audit.log").read()
orig_head = open("audit.log.head").read()
av_entries = [json.loads(l) for l in orig_log.splitlines()]
check(orig_head.strip() == av_entries[-1]["hash"],
      "append updates head file to latest audit hash")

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

gw5, _ = load("audit-verify-restart")
check(list(gw5.applied) == [av_id], "valid log and head: restart loads registry")

os.remove("audit.log.head")   # existing valid log, written before head file
gw5, _ = load("audit-verify-legacy")
check(list(gw5.applied) == [av_id], "existing valid log without head file still loads")
check(open("audit.log.head").read().strip() == av_entries[-1]["hash"],
      "legacy log: head file backfilled after verification")

tampered = [dict(e) for e in av_entries]
tampered[0]["sql"] = "delete from orders where status = 'closed'"
open("audit.log", "w").write("\n".join(json.dumps(e) for e in tampered) + "\n")
expect_refused("audit-edited", "hash does not match")
restore_audit()

forged = dict(av_entries[-1], request="forged99", prev="0" * 64, hash="0" * 64)
open("audit.log", "a").write(json.dumps(forged) + "\n")
expect_refused("audit-forged-bogus", "does not chain")
restore_audit()

# A correctly chained forged entry still fails: the head file lags it.
forged = dict(av_entries[-1], request="forged99", prev=av_entries[-1]["hash"])
forged.pop("hash")
forged["hash"] = hashlib.sha256(json.dumps(forged, sort_keys=True).encode()).hexdigest()
open("audit.log", "a").write(json.dumps(forged) + "\n")
expect_refused("audit-forged-chained", "does not match the head file")
restore_audit()

kept = [l for l in orig_log.splitlines() if json.loads(l)["event"] != "rehearsed"]
open("audit.log", "w").write("\n".join(kept) + "\n")
expect_refused("audit-removed-middle", "does not chain")
restore_audit()

open("audit.log", "w").write("\n".join(orig_log.splitlines()[:-1]) + "\n")
expect_refused("audit-deleted-tail", "does not match the head file")
restore_audit()

os.remove("audit.log")
expect_refused("audit-log-missing", "missing or empty")
restore_audit()

open("audit.log.head", "w").write("not-a-hash\n")
expect_refused("audit-head-malformed", "malformed")
restore_audit()

open("audit.log", "a").write("not json\n")
expect_refused("audit-log-malformed", "not valid JSON")
restore_audit()

# Known limit: rewriting both files consistently gets through.
forged = dict(av_entries[-1], request="forged99", prev=av_entries[-1]["hash"])
forged.pop("hash")
forged["hash"] = hashlib.sha256(json.dumps(forged, sort_keys=True).encode()).hexdigest()
open("audit.log", "a").write(json.dumps(forged) + "\n")
open("audit.log.head", "w").write(forged["hash"] + "\n")
gw5, _ = load("audit-both-rewritten")
check("forged99" in gw5.applied,
      "known limit: rewriting audit.log and audit.log.head consistently loads")
restore_audit()

# --- Scenario: pending approvals expire after APPROVAL_TTL_SECONDS
os.environ.pop("APPROVAL_TTL_SECONDS", None)
gw6, c6 = scenario("expiry", seed_orders())
check(gw6.APPROVAL_TTL_SECONDS == 600, "expiry: default TTL is 600 seconds")
check(gw6._parse_ttl("60") == 60, "expiry: TTL override parses")
for bad in ("soon", "0", "-5", "1.5"):
    try:
        gw6._parse_ttl(bad)
    except SystemExit as e:
        check("APPROVAL_TTL_SECONDS" in str(e), f"expiry: invalid TTL {bad!r} refused clearly")
    else:
        check(False, f"expiry: invalid TTL {bad!r} should be refused")
gw6.APPROVAL_TTL_SECONDS = 60
clock = [2_000_000.0]
gw6.now = lambda: clock[0]
fresh_id, _ = do_delete(c6, "orders", "test")
clock[0] += 59
r = c6.post(f"/actions/{fresh_id}/approve", headers=AH)
check(r.status_code == 200, "expiry: approve before TTL works")
check(len(fake.machines[gw6.DB_ID]["tables"]["orders"]) == 5000,
      "expiry: fresh approval applied (6000 -> 5000 orders)")
stale_id, _ = do_delete(c6, "orders", "real")
clock[0] += 61
r = c6.post(f"/actions/{stale_id}/approve", headers=AH)
check(r.status_code == 410 and "expired" in r.json()["detail"],
      f"expiry: approve after TTL refused 410 ({r.status_code})")
check(len(fake.machines[gw6.DB_ID]["tables"]["orders"]) == 5000,
      "expiry: expired approval applied nothing")
check(c6.get("/actions", headers=AH).json() == [], "expiry: expired request not listed")
events = [json.loads(l) for l in open("audit.log")]
check(sum(1 for e in events if e["event"] == "expired" and e["request"] == stale_id) == 1,
      "expiry: expiry audit-logged exactly once")
check(not any(e["event"] == "applied" and e["request"] == stale_id for e in events),
      "expiry: no applied entry for expired request")
listed_id, _ = do_delete(c6, "orders", "real")
clock[0] += 61
check(c6.get("/actions", headers=AH).json() == [],
      "expiry: listing prunes expired request")
r = c6.post(f"/actions/{listed_id}/reject", headers=AH)
check(r.status_code == 404, "expiry: reject after prune refused 404, nothing applied")
reject_id, _ = do_delete(c6, "orders", "real")
clock[0] += 61
r = c6.post(f"/actions/{reject_id}/reject", headers=AH)
check(r.status_code == 410, "expiry: reject of expired request refused 410")
check(len(fake.machines[gw6.DB_ID]["tables"]["orders"]) == 5000,
      "expiry: expired reject applied nothing")
r = c6.post(f"/actions/{fresh_id}/rollback", headers=AH)
check(r.status_code == 200, "expiry: rollback of applied action still works after TTL")
check(len(fake.machines[gw6.DB_ID]["tables"]["orders"]) == 6000,
      "expiry: rollback restored 6000 orders")

# --- Scenario: risk + expires_in on GET /actions, GET /history -----------
os.environ.pop("RISK_ROWS", None)
def risk_seed():
    customers = ([{"id": i, "status": "inactive"} for i in range(1, 11)] +
                 [{"id": i, "status": "closed"} for i in range(11, 16)])
    # orders: 1000 rows; test=99 (under both thresholds), real=901
    orders = ([{"id": i, "status": "test", "customer_id": 11} for i in range(1, 100)] +
              [{"id": i, "status": "real", "customer_id": 11} for i in range(100, 1001)])
    return {"customers": customers, "orders": orders}

gw7, c7 = scenario("risk-history", risk_seed())
check(gw7.RISK_ROWS == 100, "risk: default RISK_ROWS is 100")
check(gw7._parse_risk_rows("5") == 5, "risk: RISK_ROWS override parses")
for bad in ("soon", "0", "-5", "1.5"):
    try:
        gw7._parse_risk_rows(bad)
    except SystemExit as e:
        check("RISK_ROWS" in str(e), f"risk: invalid RISK_ROWS {bad!r} refused clearly")
    else:
        check(False, f"risk: invalid RISK_ROWS {bad!r} should be refused")
from gateway_app import main as gw_main
def rep(before, deleted, hidden=False):
    return {"hidden_damage": hidden,
            "tables": {"orders": {"rows_before": before, "rows_deleted": deleted,
                                  "rows_changed": 0}}}
check(gw_main.risk_of(rep(1000, 99)) == "normal", "risk: 99 rows of 1000 is normal")
check(gw_main.risk_of(rep(1000, 100)) == "high", "risk: exactly RISK_ROWS=100 is high")
check(gw_main.risk_of(rep(100, 49)) == "normal", "risk: 49% loss is normal")
check(gw_main.risk_of(rep(100, 50)) == "high", "risk: exactly 50% loss is high")
check(gw_main.risk_of(rep(0, 0)) == "normal", "risk: empty table is normal")
check(gw_main.risk_of(rep(10, -5)) == "normal", "risk: row gain is normal")
check(gw_main.risk_of(rep(1000, 1, hidden=True)) == "high", "risk: hidden damage is high")
gw7.RISK_ROWS = 99
check(gw_main.risk_of(rep(1000, 99)) == "high", "risk: RISK_ROWS override lowers threshold")
gw7.RISK_ROWS = 100

clock7 = [3_000_000.0]
gw7.now = lambda: clock7[0]
gw7.APPROVAL_TTL_SECONDS = 600
normal_id, _ = do_delete(c7, "orders", "test")   # 99 of 1000, no hidden damage
listed = c7.get("/actions", headers=AH).json()
check(len(listed) == 1 and listed[0]["risk"] == "normal",
      f"risk: listed pending item risk normal ({listed})")
check(listed[0]["expires_in"] == 600, "expires_in: full TTL at creation")
clock7[0] += 61
listed = c7.get("/actions", headers=AH).json()
check(listed[0]["expires_in"] == 539, "expires_in: decreases with time")
check(c7.get("/actions", headers=GH).status_code == 401,
      "actions list: agent key still refused")
check(c7.post(f"/actions/{normal_id}/reject", headers=AH).status_code == 200,
      "history setup: reject normal request")

high_id, _ = do_delete(c7, "orders", "real")     # 901 rows: over RISK_ROWS
listed = c7.get("/actions", headers=AH).json()
check(listed[0]["risk"] == "high", "risk: listed pending item risk high by rows")
check(c7.post(f"/actions/{high_id}/approve", headers=AH).status_code == 200,
      "history setup: approve high request")
check(c7.post(f"/actions/{high_id}/rollback", headers=AH).status_code == 200,
      "history setup: rollback approved request")

stale_id, _ = do_delete(c7, "orders", "test")
clock7[0] += 601
check(c7.get("/actions", headers=AH).json() == [],
      "expires_in: expired item pruned, never negative")

for headers, label in ((GH, "agent key"), ({"X-Approval-Key": "wrong-key-123"}, "wrong key"),
                       ({}, "no key")):
    check(c7.get("/history", headers=headers).status_code == 401,
          f"history: {label} refused 401")
r = c7.get("/history", headers=AH)
check(r.status_code == 200, "history: approval key accepted")
hist = r.json()
kinds = [e["event"] for e in hist]
check(kinds == ["expired", "rehearsed", "rolled_back", "approved", "rehearsed",
                "rejected", "rehearsed"],
      f"history: newest first, all five event types ({kinds})")
check(hist[0]["request"] == stale_id and hist[3]["request"] == high_id,
      "history: request ids match")
body = r.text
check(os.environ["APPROVAL_KEY"] not in body and os.environ["AGENT_KEY"] not in body,
      "history: no keys in response")
check(all(k not in e for e in hist for k in ("hash", "prev", "state",
                                             "restore_point", "restore_disk", "error")),
      "history: no chain internals, fingerprints or restore ids")
check(c7.get("/history?limit=2", headers=AH).json() == hist[:2],
      "history: limit caps response, newest kept")
check(c7.get("/history?limit=0", headers=AH).status_code == 400,
      "history: limit below 1 refused")
check(c7.get("/history?limit=501", headers=AH).status_code == 400,
      "history: limit above max refused")

orig7 = open("audit.log").read()
tampered7 = [json.loads(l) for l in orig7.splitlines()]
tampered7[0]["event"] = "approved"
open("audit.log", "w").write("\n".join(json.dumps(e) for e in tampered7) + "\n")
r = c7.get("/history", headers=AH)
check(r.status_code == 500 and "verification failed" in r.json()["detail"],
      f"history: tampered audit log refused, no events served ({r.status_code})")
open("audit.log", "w").write(orig7)
check(c7.get("/history", headers=AH).status_code == 200,
      "history: restored log serves again")


# --- Scenario: fixes (audit laundering, pending cap, ids, applied-but-unlogged)
def seed_small():
    customers = ([{"id": i, "status": "inactive"} for i in range(1, 11)] +
                 [{"id": i, "status": "closed"} for i in range(11, 16)])
    orders = ([{"id": i, "status": "test", "customer_id": 11} for i in range(1, 3)] +
              [{"id": i, "status": "real", "customer_id": 11} for i in range(3, 6)])
    return {"customers": customers, "orders": orders}

gw8, c8 = scenario("fixes", seed_small())
check(gw8.MAX_PENDING == 20, "fixes: default MAX_PENDING is 20")
check(gw8._parse_max_pending("3") == 3, "fixes: MAX_PENDING override parses")
for bad in ("soon", "0", "-5", "1.5"):
    try:
        gw8._parse_max_pending(bad)
    except SystemExit as e:
        check("MAX_PENDING" in str(e), f"fixes: invalid MAX_PENDING {bad!r} refused clearly")
    else:
        check(False, f"fixes: invalid MAX_PENDING {bad!r} should be refused")

from gateway_app import main as gw8_main
gw8.MAX_PENDING = 2
cap_a, _ = do_delete(c8, "orders", "test")
check(len(cap_a) == 32 and all(ch in "0123456789abcdef" for ch in cap_a),
      "fixes: request id is 32 hex chars (128-bit)")
cap_b, _ = do_delete(c8, "orders", "real")
vx_calls = fake.n
r = c8.post("/actions", json={"action": "delete_rows", "table": "orders",
                              "filter": {"status": "test"}, "reason": "over cap"},
            headers=GH)
check(r.status_code == 429 and "too many pending" in r.json()["detail"],
      f"fixes: submission over pending cap refused 429 ({r.status_code})")
check(fake.n == vx_calls, "fixes: cap refusal created no fork, disk or point")
check(len(gw8.pending) == 2, "fixes: pending stays at cap after refusal")
check(c8.post(f"/actions/{cap_b}/reject", headers=AH).status_code == 200,
      "fixes: reject frees a pending slot")
cap_c, _ = do_delete(c8, "orders", "real")
check(cap_c in gw8.pending, "fixes: submission works again after reject")
# Expired pending are pruned before counting.
clock8 = [4_000_000.0]
gw8.now = lambda: clock8[0]
for req in gw8.pending.values():
    req["created_at"] = clock8[0]
clock8[0] += gw8.APPROVAL_TTL_SECONDS + 1
cap_d, _ = do_delete(c8, "orders", "test")
check(list(gw8.pending) == [cap_d], "fixes: expired pending pruned before cap count")
gw8.MAX_PENDING = 20

# Forced id collision never overwrites pending or applied.
real_token_hex = gw8_main.secrets.token_hex
collisions = iter([cap_d, "e" * 32, "f" * 32])
gw8_main.secrets.token_hex = lambda n: next(collisions)
try:
    gw8.applied["e" * 32] = {"table": "orders", "sql": "x", "report": {},
                             "restore_point": "pnt_x", "restore_disk": "dsk_x",
                             "states": {}, "tables": [], "rows_before": 0}
    coll_id, _ = do_delete(c8, "orders", "real")
finally:
    gw8_main.secrets.token_hex = real_token_hex
    gw8.applied.pop("e" * 32, None)
check(coll_id == "f" * 32 and cap_d in gw8.pending,
      f"fixes: forced id collision regenerated, existing pending untouched ({coll_id}, {list(gw8.pending)})")
check(c8.post(f"/actions/{coll_id}/reject", headers=AH).status_code == 200,
      "fixes: collision-test request rejected")

# Forged chained entry cannot be laundered by a normal event, and
# approval applies nothing while the log is untrusted.
orig8_log = open("audit.log").read()
orig8_head = open("audit.log.head").read()
entries8 = [json.loads(l) for l in orig8_log.splitlines()]
forged8 = dict(entries8[-1], event="applied", request="forged-fixes",
               prev=entries8[-1]["hash"])
forged8.pop("hash")
forged8["hash"] = hashlib.sha256(
    json.dumps(forged8, sort_keys=True).encode()).hexdigest()
with open("audit.log", "a") as fh:
    fh.write(json.dumps(forged8) + "\n")
tampered_log = open("audit.log").read()
orders_before = len(fake.machines[gw8.DB_ID]["tables"]["orders"])
r = c8.post(f"/actions/{cap_d}/approve", headers=AH)
check(r.status_code == 500 and "audit log cannot be trusted" in r.json()["detail"],
      f"fixes: approve on forged log denied 500 ({r.status_code})")
check(len(fake.machines[gw8.DB_ID]["tables"]["orders"]) == orders_before,
      "fixes: denied approval applied nothing")
check(cap_d in gw8.pending, "fixes: denied approval keeps request pending")
check(open("audit.log").read() == tampered_log
      and open("audit.log.head").read() == orig8_head,
      "fixes: denied event wrote nothing, head byte-identical")
r = c8.post(f"/actions/{cap_d}/reject", headers=AH)
check(r.status_code == 500 and cap_d in gw8.pending,
      "fixes: reject on forged log denied, request still pending")
check(c8.get("/history", headers=AH).status_code == 500,
      "fixes: forged entry never served in history")
open("audit.log", "w").write(orig8_log)
open("audit.log.head", "w").write(orig8_head)
check(c8.post(f"/actions/{cap_d}/reject", headers=AH).status_code == 200,
      "fixes: restored log lets the request proceed")

# Delete commits but audit write fails: say applied, give restore point,
# keep the in-process rollback entry.
unlogged_id, _ = do_delete(c8, "orders", "test")
real_log = gw8_main.log
def failing_applied_log(event, **data):
    if event == "applied":
        raise OSError("simulated audit write failure")
    return real_log(event, **data)
gw8_main.log = failing_applied_log
try:
    r = c8.post(f"/actions/{unlogged_id}/approve", headers=AH)
finally:
    gw8_main.log = real_log
detail = r.json()["detail"]
check(r.status_code == 500 and detail["status"] == "applied"
      and detail["audit_logged"] is False
      and "was applied and committed" in detail["message"],
      f"fixes: applied-but-unlogged says so clearly ({r.status_code})")
check(bool(detail["restore_point"]) and bool(detail["restore_disk"]),
      "fixes: applied-but-unlogged gives restore point and disk")
check(len(fake.machines[gw8.DB_ID]["tables"]["orders"]) == 3,
      "fixes: applied-but-unlogged delete really committed (5 -> 3)")
check(unlogged_id in gw8.applied,
      "fixes: in-memory rollback entry retained after audit failure")
r = c8.post(f"/actions/{unlogged_id}/rollback", headers=AH)
check(r.status_code == 200
      and len(fake.machines[gw8.DB_ID]["tables"]["orders"]) == 5,
      "fixes: rollback still works in-process after audit failure")

# Missing or blank DB_ID: clear startup error, no traceback.
import subprocess
for label, value in (("missing", None), ("blank", "  ")):
    env = dict(os.environ, PYTHONPATH=str(REPO))
    if value is None:
        env.pop("DB_ID", None)
    else:
        env["DB_ID"] = value
    proc = subprocess.run([sys.executable, "-c", "import gateway_app.config"],
                          capture_output=True, text=True, env=env, cwd=BASE_RUN)
    check(proc.returncode != 0 and "DB_ID is not set" in proc.stderr
          and "Traceback" not in proc.stderr and "KeyError" not in proc.stderr,
          f"fixes: {label} DB_ID refused clearly ({proc.stderr.strip()})")


print("ALL FAKE-VX TESTS PASS")
