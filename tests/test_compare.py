"""compare tests with a fake vx: POST /compare grouped alternatives,
atomicity, cap, expiry, sibling fate on approve/reject/stale, rollback.

The fake simulates trigger-like side effects via `side_effect`:
  "other"  updating customers also changes their orders' status
  "extra"  updating also changes non-matched rows in the target table
  "fail"   the update statement fails on the fork (e.g. a DB constraint)

Run: python tests/test_compare.py
"""
import copy, hashlib, importlib.util, json, os, re, sys, tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
BASE_RUN = tempfile.mkdtemp(prefix="gwcompare-")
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
        self.calls = getattr(self, 'calls', 0) + 1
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


def scenario(name, tables, side_effect=None, max_pending=None):
    if max_pending is None:
        os.environ.pop("MAX_PENDING", None)
    else:
        os.environ["MAX_PENDING"] = str(max_pending)
    global fake
    run = os.path.join(BASE_RUN, name)
    os.makedirs(run)
    os.chdir(run)
    os.environ.update(DB_ID="fake-db", DB_FILE=os.path.join(run, "current_db.txt"))
    fake = Fake(tables, side_effect=side_effect)
    cfg, app = load(name)
    return cfg, TestClient(app)



DEL_INACTIVE = {"action": "delete_rows", "table": "customers",
                "filter": {"status": "inactive"}, "reason": "risky"}
UPD_CLOSED = {"action": "update_rows", "table": "customers",
              "filter": {"status": "inactive"}, "set": {"status": "closed"},
              "reason": "safer"}
DEL_CLOSED = {"action": "delete_rows", "table": "customers",
              "filter": {"status": "closed"}, "reason": "small"}


def compare(c, a=DEL_INACTIVE, b=UPD_CLOSED, headers=GH):
    return c.post("/compare", json={"actions": [a, b]}, headers=headers)


def listed(c):
    return c.get("/actions", headers=AH).json()


def statuses(cfg, table):
    from collections import Counter
    return Counter(r["status"] for r in fake.machines[cfg.DB_ID]["tables"][table])


# --- Happy path: delete vs update, approve update removes delete ----------
gw, c = scenario("happy", seed_demo())
r = c.post("/actions", json=DEL_CLOSED, headers=GH)
check(r.json()["group_id"] is None, "ungrouped submit: group_id null")
solo = r.json()["id"]
check(c.post(f"/actions/{solo}/reject", headers=AH).status_code == 200, "setup reject solo")
r = compare(c)
check(r.status_code == 200, f"compare rehearsed ({r.status_code}: {r.text[:200]})")
body = r.json(); gid = body["group_id"]
check(len(gid) == 32 and all(ch in "0123456789abcdef" for ch in gid),
      "group id is 128-bit hex")
acts = body["actions"]
check(len(acts) == 2 and acts[0]["action"] == "delete_rows"
      and acts[1]["action"] == "update_rows" and acts[0]["id"] != acts[1]["id"],
      "compare returns two distinct requests in order")
check(acts[0]["report"]["rows_deleted"] == 10
      and acts[0]["report"]["hidden_damage"] is True,
      "delete alternative report: 10 deleted, hidden damage (orders cascade)")
check(acts[1]["report"]["rows_matched"] == 10
      and acts[1]["report"]["rows_changed"] == 10
      and acts[1]["report"]["hidden_damage"] is False,
      "update alternative report: 10 matched/changed, no hidden damage")
items = listed(c)
check(len(items) == 2 and all(i["group_id"] == gid for i in items)
      and all(i["expires_in"] == 600 for i in items),
      "GET /actions: both pending share group_id with expiry")
check(statuses(gw, "customers") == {"inactive": 10, "closed": 5},
      "compare rehearsals changed nothing on the real DB")
del_id, upd_id = acts[0]["id"], acts[1]["id"]
check(c.post(f"/actions/{upd_id}/approve", headers=AGENT_AS_APPROVAL).status_code == 401,
      "agent key cannot approve a grouped request")
r = c.post(f"/actions/{upd_id}/approve", headers=AH)
check(r.status_code == 200 and r.json()["superseded"] == del_id
      and r.json()["group_id"] == gid,
      "approve update 200, delete sibling superseded")
check(statuses(gw, "customers") == {"closed": 15}
      and len(fake.machines[gw.DB_ID]["tables"]["orders"]) == 4000,
      "approved alternative applied, orders intact")
check(listed(c) == [], "approving one removed the other from pending")
check(c.post(f"/actions/{del_id}/approve", headers=AH).status_code == 404,
      "superseded sibling cannot be approved (404)")
check(c.post(f"/actions/{del_id}/reject", headers=AH).status_code == 404,
      "superseded sibling cannot be rejected (404)")
hist = c.get("/history", headers=AH).json()
kinds = [(h["event"], h.get("group_id") == gid) for h in hist]
check(("superseded", True) in kinds and ("approved", True) in kinds
      and kinds.count(("rehearsed", True)) == 2,
      "history: rehearsed x2, approved, superseded, all with group_id")
check(c.post(f"/actions/{upd_id}/rollback", headers=AH).status_code == 200,
      "rollback of grouped approval 200")
check(statuses(gw, "customers") == {"inactive": 10, "closed": 5},
      "rollback restored pre-compare state")
check(listed(c) == [], "rollback does not resurrect the sibling")

# --- Reject one: sibling stays and can be approved --------------------------
gw, c = scenario("reject-one", seed_demo())
body = compare(c).json()
del_id, upd_id = body["actions"][0]["id"], body["actions"][1]["id"]
r = c.post(f"/actions/{del_id}/reject", headers=AH)
check(r.status_code == 200 and r.json()["group_id"] == body["group_id"],
      "reject risky alternative 200")
items = listed(c)
check(len(items) == 1 and items[0]["id"] == upd_id,
      "rejecting one leaves the sibling pending")
check(c.post(f"/actions/{upd_id}/approve", headers=AH).status_code == 200
      and statuses(gw, "customers") == {"closed": 15},
      "sibling still approvable after reject")

# --- Auth and shape validation: nothing rehearsed ---------------------------
gw, c = scenario("validation", seed_demo())
check(compare(c, headers=AH).status_code == 401, "approval key cannot compare (401)")
check(compare(c, headers={"X-Agent-Key": "wrong-key-value"}).status_code == 401,
      "wrong key cannot compare (401)")
check(c.post("/compare", json={"actions": [DEL_INACTIVE, UPD_CLOSED]}).status_code == 401,
      "no key cannot compare (401)")
bad_bodies = [
    ("zero actions", {"actions": []}),
    ("one action", {"actions": [DEL_INACTIVE]}),
    ("three actions", {"actions": [DEL_INACTIVE, UPD_CLOSED, DEL_CLOSED]}),
    ("actions not a list", {"actions": DEL_INACTIVE}),
    ("action not an object", {"actions": [DEL_INACTIVE, "delete"]}),
    ("extra field", {"actions": [DEL_INACTIVE, UPD_CLOSED], "reason": "x"}),
    ("missing actions", {}),
    ("duplicate identical actions", {"actions": [DEL_INACTIVE, dict(DEL_INACTIVE)]}),
    ("duplicate ignoring reason", {"actions": [DEL_INACTIVE,
                                               dict(DEL_INACTIVE, reason="other")]}),
    ("invalid second action", {"actions": [DEL_INACTIVE,
                                           {"action": "delete_rows", "table": "users",
                                            "filter": {"status": "inactive"}}]}),
    ("injected second action", {"actions": [DEL_INACTIVE,
                                            {"action": "update_rows", "table": "customers",
                                             "filter": {"status": "inactive"},
                                             "set": {"status": "closed'; drop table customers; --"}}]}),
    ("empty-filter second action", {"actions": [DEL_INACTIVE,
                                                {"action": "delete_rows", "table": "customers",
                                                 "filter": {}}]}),
]
for label, payload in bad_bodies:
    r = c.post("/compare", json=payload, headers=GH)
    check(r.status_code == 400, f"compare {label} refused 400 ({r.json()['detail']})")
check(listed(c) == [], "validation failures kept neither request")
check(len(fake.machines) == 1, "validation failures created no fork")

# --- Second rehearsal fails: keep neither, forks cleaned up -----------------
gw, c = scenario("second-fails", seed_demo(), side_effect="fail")
r = compare(c)   # delete rehearses, update statement fails on its fork
check(r.status_code == 500, f"second rehearsal failure denied 500 ({r.status_code})")
check(listed(c) == [], "second rehearsal failure kept neither pending")
check(len(fake.machines) == 1 and fake.points == {},
      "both forks and points cleaned up after failure")
hist = c.get("/history", headers=AH).json()
check(hist == [], "no rehearsed history events for a failed compare")
check(statuses(gw, "customers") == {"inactive": 10, "closed": 5},
      "failed compare changed nothing")

# --- Pending cap: compare needs two slots, refused before any fork ----------
gw, c = scenario("cap", seed_demo(), max_pending=3)
check(c.post("/actions", json=DEL_CLOSED, headers=GH).status_code == 200, "setup pending 1")
check(c.post("/actions", json=DEL_INACTIVE, headers=GH).status_code == 200, "setup pending 2")
calls_before = fake.calls
r = compare(c)
check(r.status_code == 429, f"compare with one slot left refused 429 ({r.status_code})")
check(fake.calls == calls_before, "cap refusal happened before any fork (no vx calls)")
check(len(listed(c)) == 2, "cap refusal kept neither compare request")
gw, c = scenario("cap-exact", seed_demo(), max_pending=2)
check(compare(c).status_code == 200, "compare filling the cap exactly succeeds")
check(c.post("/actions", json=DEL_CLOSED, headers=GH).status_code == 429,
      "group counts as two against the cap")

# --- Expiry of one: sibling remains approvable --------------------------------
gw, c = scenario("expiry-one", seed_demo())
clock = [3_000_000.0]
gw.now = lambda: clock[0]
body = compare(c).json()
del_id, upd_id = body["actions"][0]["id"], body["actions"][1]["id"]
gw.pending[del_id]["created_at"] -= gw.APPROVAL_TTL_SECONDS + 1  # age one out
items = listed(c)
check(len(items) == 1 and items[0]["id"] == upd_id,
      "expired alternative pruned, sibling remains")
check(c.post(f"/actions/{del_id}/approve", headers=AH).status_code == 404,
      "expired-and-pruned alternative cannot be approved")
check(c.post(f"/actions/{upd_id}/approve", headers=AH).status_code == 200
      and statuses(gw, "customers") == {"closed": 15},
      "sibling approvable after the other expired")

gw, c = scenario("expiry-both", seed_demo())
clock = [4_000_000.0]
gw.now = lambda: clock[0]
body = compare(c).json()
clock[0] += gw.APPROVAL_TTL_SECONDS + 1
r = c.post(f"/actions/{body['actions'][1]['id']}/approve", headers=AH)
check(r.status_code == 410, "approve grouped request after expiry refused 410")
check(statuses(gw, "customers") == {"inactive": 10, "closed": 5},
      "expired grouped approval applied nothing")

# --- Stale approve: sibling is not removed by a failed approval ---------------
gw, c = scenario("stale", seed_demo())
body = compare(c).json()
del_id, upd_id = body["actions"][0]["id"], body["actions"][1]["id"]
fake.machines[gw.DB_ID]["tables"]["orders"][0]["status"] = "test"  # state moves
r = c.post(f"/actions/{upd_id}/approve", headers=AH)
check(r.status_code == 409, "stale grouped approval refused 409")
items = listed(c)
check(len(items) == 1 and items[0]["id"] == del_id,
      "failed approval did not remove the sibling")
fake.machines[gw.DB_ID]["tables"]["orders"][0]["status"] = "open"  # state restored
check(c.post(f"/actions/{del_id}/reject", headers=AH).status_code == 200,
      "sibling still actionable after stale failure")

print(f"ALL COMPARE TESTS PASS ({CHECKS[0]} checks)")
