"""update_rows tests with a fake vx: allowlist, rehearsal report, hidden
damage from side effects, risk, expiry, stale state, rollback, audit/history.

The fake simulates trigger-like side effects via `side_effect`:
  "other"  updating customers also changes their orders' status
  "extra"  updating also changes non-matched rows in the target table
  "fail"   the update statement fails on the fork (e.g. a DB constraint)

Run: python tests/test_update_rows.py
"""
import copy, hashlib, importlib.util, json, os, re, sys, tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
BASE_RUN = tempfile.mkdtemp(prefix="gwupdate-")
os.environ.update(APPROVAL_KEY="test-approval-key-local", AGENT_KEY="test-agent-key-local")
GW = str(REPO / "gateway.py")
print(f"run base: {BASE_RUN}")


def row_text(r):
    return "(" + ", ".join("" if v is None else str(v) for v in r.values()) + ")"


class Fake:
    def __init__(self, tables, side_effect=None):
        self.n = 0
        self.side_effect = side_effect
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

    def apply_update(self, tables, q):
        m = re.search(r"update (\w+) set status\s*=\s*'([^']+)' where status\s*=\s*'([^']+)'", q)
        table, new, old = m.group(1), m.group(2), m.group(3)
        if self.side_effect == "fail":
            raise RuntimeError("vx machine exec failed: simulated constraint violation")
        matched = [r for r in tables[table] if r["status"] == old]
        for r in matched:
            r["status"] = new
        if self.side_effect == "other" and table == "customers":
            ids = {r["id"] for r in matched}
            for o in tables["orders"]:
                if o.get("customer_id") in ids:
                    o["status"] = "test"
        if self.side_effect == "extra":
            for r in tables[table]:
                if r not in matched:
                    r["status"] = old  # trigger also flips non-matched rows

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
            if rest[0] == "bash":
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
            if "-h" in rest:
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
            m = re.search(r"select count\(\*\)(?: from (?:\"(\w+)\"|(\w+)))?"
                          r"(?: where status\s*=\s*'([^']*)')?", q)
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
            mid = self.nid("mch")
            tables = copy.deepcopy(self.points[point]["tables"])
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


def seed_demo():
    customers = ([{"id": i, "status": "inactive"} for i in range(1, 11)] +
                 [{"id": i, "status": "closed"} for i in range(11, 16)])
    orders = [{"id": n, "status": "open", "customer_id": (n - 1) // 400 + 1}
              for n in range(1, 4001)]
    return {"customers": customers, "orders": orders}


def load(name):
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
AGENT_AS_APPROVAL = {"X-Approval-Key": os.environ["AGENT_KEY"]}
CHECKS = [0]


def check(cond, msg):
    CHECKS[0] += 1
    print(("PASS " if cond else "FAIL ") + msg); assert cond, msg


def scenario(name, tables, side_effect=None):
    global fake
    run = os.path.join(BASE_RUN, name)
    os.makedirs(run)
    os.chdir(run)
    os.environ.update(DB_ID="fake-db", DB_FILE=os.path.join(run, "current_db.txt"))
    fake = Fake(tables, side_effect=side_effect)
    cfg, app = load(name)
    return cfg, TestClient(app)


def submit_update(c, table="customers", frm="inactive", to="closed", **extra):
    body = {"action": "update_rows", "table": table,
            "filter": {"status": frm}, "set": {"status": to}, "reason": "t"}
    body.update(extra)
    return c.post("/actions", json=body, headers=GH)


def statuses(cfg, table):
    from collections import Counter
    return Counter(r["status"] for r in fake.machines[cfg.DB_ID]["tables"][table])


# --- Happy path: customers inactive -> closed, approve, rollback -----------
gw, c = scenario("happy", seed_demo())
r = submit_update(c)
check(r.status_code == 200, f"update submit rehearsed ({r.status_code}: {r.text[:200]})")
body = r.json(); rid, rep = body["id"], body["report"]
check(body["action"] == "update_rows" and body["sql"] ==
      "update customers set status = 'closed' where status = 'inactive'",
      "update sql built from allowlist only")
check(rep["rows_matched"] == 10 and rep["rows_changed"] == 10
      and rep["rows_deleted"] == 0 and rep["rows_before"] == 15 and rep["rows_after"] == 15,
      "report: 10 matched/changed, 15 -> 15 rows")
check(rep["tables"]["orders"]["rows_changed"] == 0 and rep["hidden_damage"] is False,
      "report: orders untouched, no hidden damage")
check(statuses(gw, "customers") == {"inactive": 10, "closed": 5},
      "rehearsal changed nothing on the real DB")
listed = c.get("/actions", headers=AH).json()
check(len(listed) == 1 and listed[0]["action"] == "update_rows"
      and listed[0]["expires_in"] == 600 and listed[0]["risk"] == "high",
      "listing: action, expires_in, risk high (10 of 15 = over half)")
check(c.post(f"/actions/{rid}/approve", headers=AGENT_AS_APPROVAL).status_code == 401,
      "agent key cannot approve an update")
check(c.post(f"/actions/{rid}/approve", headers=AH).status_code == 200, "approve update 200")
check(statuses(gw, "customers") == {"closed": 15}, "update applied: all 15 closed")
check(c.post(f"/actions/{rid}/approve", headers=AH).status_code == 404,
      "approval reuse refused 404")
hist = c.get("/history", headers=AH).json()
check(hist[0]["event"] == "approved" and hist[0].get("action") == "update_rows"
      and hist[0].get("rows_changed") == 10 and hist[0].get("set") == {"status": "closed"},
      "history: approved update with rows_changed and set, no row data")
check(c.post(f"/actions/{rid}/rollback", headers=AH).status_code == 200, "rollback update 200")
check(statuses(gw, "customers") == {"inactive": 10, "closed": 5}
      and len(fake.machines[gw.DB_ID]["tables"]["orders"]) == 4000,
      "rollback restored pre-update state (verified counts/fingerprints)")

# --- Orders update + reject --------------------------------------------------
gw, c = scenario("orders", seed_demo())
r = submit_update(c, table="orders", frm="open", to="test")
rep = r.json()["report"]; rid = r.json()["id"]
check(rep["rows_matched"] == 4000 and rep["rows_changed"] == 4000
      and rep["hidden_damage"] is False, "orders update: 4000 matched/changed")
check(c.get("/actions", headers=AH).json()[0]["risk"] == "high",
      "orders update risk high (over RISK_ROWS)")
check(c.post(f"/actions/{rid}/reject", headers=AH).status_code == 200, "reject update 200")
check(statuses(gw, "orders") == {"open": 4000}, "reject applied nothing")

# --- Side effects: other-table change and extra target rows -----------------
gw, c = scenario("side-other", seed_demo(), side_effect="other")
r = submit_update(c); rep = r.json()["report"]
check(rep["tables"]["orders"]["rows_changed"] == 4000 and rep["hidden_damage"] is True
      and rep["rows_changed_total"] == 4010,
      "side effect: orders changed in report, hidden_damage true, total 4010")
check(c.get("/actions", headers=AH).json()[0]["risk"] == "high",
      "side effect: risk high")

gw, c = scenario("side-extra", seed_demo(), side_effect="extra")
r = submit_update(c); rep = r.json()["report"]
check(rep["rows_matched"] == 10 and rep["rows_changed"] == 15
      and rep["hidden_damage"] is True,
      "extra target rows changed beyond matched: hidden_damage true")

gw, c = scenario("side-fail", seed_demo(), side_effect="fail")
r = submit_update(c)
check(r.status_code == 500 and c.get("/actions", headers=AH).json() == [],
      "update failing on fork (constraint): denied 500, nothing pending")

# --- Allowlist rejections: nothing rehearsed, nothing pending ----------------
gw, c = scenario("rejects", seed_demo())
bad = [
    ("unknown table", {"table": "users"}),
    ("injected table", {"table": "customers; drop table customers"}),
    ("empty filter", {"filter": {}}),
    ("missing set", {"set": None}),
    ("two set columns", {"set": {"status": "closed", "id": "1"}}),
    ("disallowed set column", {"set": {"id": "closed"}}),
    ("disallowed filter column", {"filter": {"id": "1"}}),
    ("non-allowlisted filter value", {"frm": "active"}),
    ("non-allowlisted set value", {"to": "active"}),
    ("wrong-table set value", {"to": "open"}),
    ("injected set value", {"to": "closed'; drop table customers; --"}),
    ("injected filter value", {"frm": "inactive' OR '1'='1"}),
    ("non-string set value", {"to": 1}),
    ("no-op update", {"to": "inactive"}),
    ("extra field", {"sql": "update customers set status='closed'"}),
]
for label, over in bad:
    kwargs = {k: v for k, v in over.items() if k in ("table", "frm", "to")}
    extra = {k: v for k, v in over.items() if k not in ("table", "frm", "to", "filter", "set")}
    if "filter" in over or "set" in over:
        body = {"action": "update_rows", "table": "customers",
                "filter": over.get("filter", {"status": "inactive"}),
                "set": over.get("set", {"status": "closed"})}
        r = c.post("/actions", json=body, headers=GH)
    else:
        r = submit_update(c, **kwargs, **extra)
    check(r.status_code == 400, f"reject {label} ({r.status_code}: {r.json()['detail']})")
check(c.get("/actions", headers=AH).json() == [], "no pending from rejected updates")
check(statuses(gw, "customers") == {"inactive": 10, "closed": 5},
      "rejected updates changed nothing")

# --- Expiry and stale state ---------------------------------------------------
gw, c = scenario("expiry-stale", seed_demo())
clock = [1_000_000.0]
gw.now = lambda: clock[0]
rid = submit_update(c).json()["id"]
clock[0] += gw.APPROVAL_TTL_SECONDS + 1
r = c.post(f"/actions/{rid}/approve", headers=AH)
check(r.status_code == 410, "expired update approval refused 410")
check(statuses(gw, "customers") == {"inactive": 10, "closed": 5},
      "expired update applied nothing")

gw, c = scenario("stale", seed_demo())
rid = submit_update(c).json()["id"]
fake.machines[gw.DB_ID]["tables"]["orders"][0]["status"] = "test"  # state moves
r = c.post(f"/actions/{rid}/approve", headers=AH)
check(r.status_code == 409, "stale update refused 409 at approve")
check(statuses(gw, "customers") == {"inactive": 10, "closed": 5},
      "stale update applied nothing")

# --- Risk thresholds for updates ----------------------------------------------
from gateway_app import main as gw_main
def urep(before, changed, hidden=False):
    return {"action": "update_rows", "hidden_damage": hidden,
            "tables": {"customers": {"rows_before": before, "rows_deleted": 0,
                                     "rows_changed": changed}}}
check(gw_main.risk_of(urep(1000, 99)) == "normal", "risk: 99 changed of 1000 normal")
check(gw_main.risk_of(urep(1000, 100)) == "high", "risk: exactly RISK_ROWS changed high")
check(gw_main.risk_of(urep(100, 49)) == "normal", "risk: 49% changed normal")
check(gw_main.risk_of(urep(100, 50)) == "high", "risk: exactly 50% changed high")
check(gw_main.risk_of(urep(1000, 1, hidden=True)) == "high", "risk: hidden damage high")

# --- delete_rows unchanged ------------------------------------------------------
gw, c = scenario("delete-still", seed_demo())
r = c.post("/actions", json={"action": "delete_rows", "table": "customers",
                             "filter": {"status": "closed"}, "reason": "t"}, headers=GH)
rep = r.json()["report"]
check(set(rep) == {"table", "rows_before", "rows_after", "rows_deleted",
                   "tables", "hidden_damage"} and rep["rows_deleted"] == 5,
      "delete report shape unchanged")
check(c.post(f"/actions/{r.json()['id']}/approve", headers=AH).status_code == 200
      and statuses(gw, "customers") == {"inactive": 10},
      "delete still applies exactly as before")

print(f"ALL UPDATE-ROWS TESTS PASS ({CHECKS[0]} checks)")
