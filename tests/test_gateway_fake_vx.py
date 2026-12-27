"""Fake-vx gateway tests: two deletes in a row, latest-only rollback, fingerprint check.

No real virtax needed: an in-memory fake replaces the `vx` CLI.

Run (from repo root):
    python3 -m venv .venv-test
    . .venv-test/bin/activate            # Windows: .venv-test\\Scripts\\activate
    pip install -r tests/requirements-test.txt
    python tests/test_gateway_fake_vx.py

Windows: .venv-test\\Scripts\\python.exe tests\\test_gateway_fake_vx.py
Screen-serving checks run only if web/dist is built (npm --prefix web run build).
"""
import copy, hashlib, importlib.util, json, os, re, sys, tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
RUN = tempfile.mkdtemp(prefix="gwtest-")
os.chdir(RUN)
os.environ.update(DB_ID="fake-db", APPROVAL_KEY="test-approval-key-local",
                  AGENT_KEY="test-agent-key-local", DB_FILE=os.path.join(RUN, "current_db.txt"))
GW = str(REPO / "gateway.py")
print(f"run dir: {RUN}")

class Fake:
    def __init__(self):
        self.n = 0; self.corrupt_rollback = False
        rows = [{"id": i, "status": "real"} for i in range(1, 5001)] + \
               [{"id": i, "status": "test"} for i in range(5001, 6001)]
        self.disks = {"dsk_db0": copy.deepcopy(rows)}
        self.machines = {"fake-db": {"rows": rows, "disk": "dsk_db0", "running": True}}
        self.points = {}
    def nid(self, p):
        self.n += 1; return f"{p}_{self.n:04x}"
    def fp(self, rows):
        return f"{len(rows)}:" + hashlib.md5(",".join(f"{r['id']}:{r['status']}" for r in rows).encode()).hexdigest()
    def apply_delete(self, rows, q):
        v = re.search(r"status\s*=\s*'([^']+)'", q).group(1)
        rows[:] = [r for r in rows if r["status"] != v]
    def vx(self, *a):
        if a[:2] == ("machine", "exec"):
            mid, rest = a[2], a[4:]
            if rest[0] in ("pg_isready", "sync"): return ""
            q = rest[-1]; rows = self.machines[mid]["rows"]
            if q.strip() == "checkpoint": return ""
            if q.startswith("select count(*) ||"): return self.fp(rows)
            if q.startswith("begin;"):
                state = re.search(r"= '([^']+)' then", q).group(1)
                if self.fp(rows) != state: raise RuntimeError("vx machine exec failed: state changed")
                self.apply_delete(rows, q); return ""
            if q.startswith("delete from"): self.apply_delete(rows, q); return ""
            if q.startswith("select count(*)"): return str(len(rows))
            raise AssertionError(f"unhandled sql {q}")
        if a[:2] == ("machine", "capture"):
            mid = a[2]; pid = self.nid("pnt"); disk = self.machines[mid]["disk"]
            snap = copy.deepcopy(self.machines[mid]["rows"]); self.disks[disk] = snap
            self.points[pid] = {"disk": disk, "rows": snap}
            return f"captured point {pid} disk {disk}"
        if a[:2] in (("point", "wait"), ("disk", "wait"), ("machine", "egress")): return ""
        if a[:2] == ("disk", "copy"):
            new = self.nid("dsk"); self.disks[new] = copy.deepcopy(self.disks[a[2]])
            return json.dumps({"id": new})
        if a[:2] == ("network", "create"): return json.dumps({"id": self.nid("net")})
        if a[:2] == ("machine", "create"):
            disk, point = a[2], a[a.index("--point") + 1]; name = a[a.index("--name") + 1]
            mid = self.nid("mch"); rows = copy.deepcopy(self.points[point]["rows"])
            if self.corrupt_rollback and name.startswith("db-rollback-") and rows:
                rows[0]["status"] = "test"   # same count, different fingerprint
            self.machines[mid] = {"rows": rows, "disk": disk, "running": True}
            return json.dumps({"id": mid})
        if a[:2] == ("machine", "get"):
            return json.dumps({"id": a[2], "shape": {"devices": [{"kind": "net", "name": "eth0", "network": "net_main"}]}})
        if a[:2] == ("machine", "stop"): self.machines[a[2]]["running"] = False; return ""
        if a[:2] == ("machine", "remove"):
            m = self.machines.pop(a[2]); self.disks.pop(m["disk"], None); return ""
        if a[:2] == ("disk", "remove"): self.disks.pop(a[2], None); return ""
        if a[:2] == ("point", "remove"): self.points.pop(a[2], None); return ""
        if a[:2] == ("network", "remove"): return ""
        raise AssertionError(f"unhandled {a}")

fake = Fake()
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

gw, gw_app = load("gateway"); c = TestClient(gw_app)
def do_delete(status):
    r = c.post("/actions", json={"action": "delete_rows", "table": "orders",
                                 "filter": {"status": status}, "reason": "t"}, headers=GH)
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    r = c.post(f"/actions/{rid}/approve", headers=AH)
    assert r.status_code == 200, r.text
    return rid, r.json()

a_id, a_app = do_delete("test")   # 6000 -> 5000
check(list(gw.applied) == [a_id], "after A: applied=[A]")
check(len(fake.machines["fake-db"]["rows"]) == 5000, "DB 5000 after A")
b_id, b_app = do_delete("real")   # 5000 -> 0
check(list(gw.applied) == [a_id, b_id], "after B: applied=[A,B] in order")
check(len(fake.machines["fake-db"]["rows"]) == 0, "DB 0 after B")

events = [json.loads(l) for l in open(os.path.join(RUN, "audit.log"))]
applied_ev = {e["request"]: e for e in events if e["event"] == "applied"}
check(applied_ev[a_id]["state"].startswith("6000:"), "audit A state saved (6000:...)")
check(applied_ev[b_id]["state"].startswith("5000:"), "audit B state saved (5000:...)")

rb = {x["id"]: x["rollbackable"] for x in c.get("/rollbacks", headers=AH).json()}
check(rb == {a_id: False, b_id: True}, f"rollbackable flags {rb}")
root = c.get("/")
if root.status_code == 200 and "Rehearsal approvals" in root.text:
    check('id="root"' in root.text, "gateway serves built React screen (web/dist)")
    bundle = re.search(r'src="(/assets/[^"]+\.js)"', root.text)
    check(bundle is not None, "index.html references the JS bundle")
    js = c.get(bundle.group(1)).text
    check("Enter approval key" in js, "bundle has inline password-field key entry")
    check("Wrong approval key" in js and "Latest" in js and "rollbackable" in js,
          "bundle carries error + latest-only rollback copy")
    check("prompt(" not in js, "no prompt() key entry in bundle")
else:
    print("SKIP screen checks: web/dist not built (run: npm --prefix web run build)")
rbs = c.get("/rollbacks", headers=AH).json()
check(all(x.get("restore_point", "").startswith("pnt_") for x in rbs), f"rollbacks expose restore_point {[x.get('restore_point') for x in rbs]}")

r = c.post(f"/actions/{a_id}/rollback", headers=AH)
check(r.status_code == 409 and "only the most recent" in r.json()["detail"], f"older rollback refused: {r.status_code} {r.json()}")
check(gw.DB_ID == "fake-db" and len(fake.machines["fake-db"]["rows"]) == 0, "refusal left DB untouched")
check(list(gw.applied) == [a_id, b_id], "refusal kept both entries")
check(c.post(f"/actions/{b_id}/rollback", headers=GH).status_code == 401, "agent-key rollback -> 401")

# restart: state + order rebuilt from audit.log
gw2, gw2_app = load("gateway2"); c2 = TestClient(gw2_app)
check(gw2.DB_ID == "fake-db", "restart keeps DB_ID")
check(list(gw2.applied) == [a_id, b_id], "restart rebuilds [A,B] order")
check(gw2.applied[b_id]["state"] == applied_ev[b_id]["state"], "restart restores B fingerprint state")
check(gw2.applied[a_id]["state"] == applied_ev[a_id]["state"], "restart restores A fingerprint state")

# fingerprint mismatch on candidate -> 409, current unchanged, retryable
fake.corrupt_rollback = True
r = c2.post(f"/actions/{b_id}/rollback", headers=AH)
check(r.status_code == 409 and gw2.DB_ID == "fake-db", "fingerprint mismatch -> 409, current unchanged")
check(len(fake.machines["fake-db"]["rows"]) == 0 and b_id in gw2.applied, "mismatch kept DB + entry")
ev = [json.loads(l) for l in open(os.path.join(RUN, "audit.log"))]
err = [e for e in ev if e["event"] == "rollback_failed"][-1]["error"]
check("fingerprint" in err, f"audit rollback_failed mentions fingerprint: {err}")

fake.corrupt_rollback = False
r = c2.post(f"/actions/{b_id}/rollback", headers=AH)
check(r.status_code == 200, f"latest rollback 200 ({r.text})")
new = r.json()["new_db"]
rows = fake.machines[new]["rows"]
check(len(rows) == 5000 and {x["status"] for x in rows} == {"real"}, "restored to B's pre-delete state (5000 real)")
check(gw2.DB_ID == new and open(os.environ["DB_FILE"]).read().strip() == new, "switched + persisted")
check("fake-db" in fake.machines and not fake.machines["fake-db"]["running"], "old DB stopped, not deleted")
check(gw2.applied == {}, "older entries cleared after rollback")
check(c2.post(f"/actions/{a_id}/rollback", headers=AH).status_code == 404, "A rollback after clear -> 404")
check(c2.post(f"/actions/{b_id}/rollback", headers=AH).status_code == 404, "B second rollback -> 404")

gw3, _ = load("gateway3")
check(gw3.DB_ID == new and gw3.applied == {}, "restart after rollback: DB kept, registry empty")
ev = [json.loads(l)["event"] for l in open(os.path.join(RUN, "audit.log"))]
check("rollback_refused" in ev and "rolled_back" in ev, f"audit has refused+rolled_back")
print("ALL TWO-DELETE TESTS PASS")
