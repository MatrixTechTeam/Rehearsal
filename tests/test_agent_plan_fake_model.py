"""Fake-model tests for POST /agent/plan and agent/llm_agent.py.

No network, no real keys: a fake transport replaces the Gemini call and
returns canned functionCall responses (valid, bad, disallowed, failing).

Run (from repo root, same venv as the fake-vx suite):
    python tests/test_agent_plan_fake_model.py
"""
import importlib.util
import json
import os
import sys
import tempfile
import urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
RUN = tempfile.mkdtemp(prefix="gwplan-")
os.chdir(RUN)
os.environ.update(DB_ID="fake-db", DB_FILE=os.path.join(RUN, "current_db.txt"),
                  APPROVAL_KEY="test-approval-key-local",
                  AGENT_KEY="test-agent-key-local",
                  GEMINI_API_KEY="test-gemini-key-local")
os.environ.pop("GEMINI_MODEL", None)
print(f"run base: {RUN}")


def load():
    for k in [k for k in sys.modules if k == "gateway_app" or k.startswith("gateway_app.")]:
        del sys.modules[k]
    spec = importlib.util.spec_from_file_location("gateway", REPO / "gateway.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    from gateway_app import config, planner
    return config, planner, m.app


from fastapi.testclient import TestClient

AH = {"X-Approval-Key": os.environ["APPROVAL_KEY"]}
GH = {"X-Agent-Key": os.environ["AGENT_KEY"]}
PASS = 0


def check(cond, msg):
    global PASS
    print(("PASS " if cond else "FAIL ") + msg)
    assert cond, msg
    PASS += 1


def model_reply(args, name="delete_rows"):
    return {"candidates": [{"content": {"role": "model", "parts": [
        {"functionCall": {"name": name, "args": args}}]}}]}


class FakeModel:
    """Records every call; replies from a queue of (status, body) or raises."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append({"url": url, "headers": headers,
                           "payload": payload, "timeout": timeout})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


cfg, planner, app = load()
c = TestClient(app)
GOOD = (200, model_reply({"table": "customers", "filter": {"status": "inactive"},
                          "reason": "remove inactive customers"}))

# --- Valid plan: proposed only, key in header, model sees schema + task only
fake = FakeModel(GOOD)
planner._transport = fake
planner.rate_limiter.reset()
r = c.post("/agent/plan", json={"task": "Remove inactive customers"}, headers=GH)
check(r.status_code == 200, f"valid plan 200 ({r.text})")
check(r.json()["proposed_action"] == {"action": "delete_rows", "table": "customers",
                                      "filter": {"status": "inactive"},
                                      "reason": "remove inactive customers"},
      "valid plan returns the proposed action")
check(cfg.pending == {} and cfg.applied == {} and not os.path.exists("audit.log"),
      "plan ran/approved nothing (no pending, no applied, no audit log)")
call = fake.calls[0]
check(call["headers"].get("x-goog-api-key") == "test-gemini-key-local"
      and "test-gemini-key-local" not in call["url"],
      "Gemini key sent in x-goog-api-key header, never in URL")
check(call["url"].endswith("/models/gemini-2.5-flash:generateContent"),
      f"default model in URL path ({call['url']})")
payload_text = json.dumps(call["payload"])
check("customers" in payload_text and "orders" in payload_text and "status" in payload_text
      and "Remove inactive customers" in payload_text,
      "model sees task + allowed tables/columns")
check(all(k not in payload_text for k in
          ("test-gemini-key-local", "test-agent-key-local", "test-approval-key-local")),
      "model payload contains no keys")
decl = call["payload"]["tools"][0]["functionDeclarations"]
check(len(decl) == 1 and decl[0]["name"] == "delete_rows"
      and call["payload"]["toolConfig"]["functionCallingConfig"]["mode"] == "ANY",
      "one fixed delete_rows tool, forced function calling")
check(call["timeout"] == planner.MODEL_TIMEOUT_SECONDS, "model call has a timeout")
props = decl[0]["parameters"]["properties"]
check(props["filter"]["properties"]["status"]["enum"] ==
      ["closed", "inactive", "open", "real", "test"],
      "status enum in tool schema is the union of allowed values")
check(decl[0]["parameters"]["required"] == ["table", "filter", "reason"],
      "reason is required in tool schema")
prompt = call["payload"]["contents"][0]["parts"][0]["text"]
check("customers.status one of: closed, inactive" in prompt
      and "orders.status one of: open, real, test" in prompt,
      "prompt states allowed values per table.column")
check("'closed' means closed accounts" in prompt and "not the same as 'inactive'" in prompt
      and "differs from the original task" in prompt and "in reason" in prompt,
      "prompt explains closed vs inactive and differing-action reason")

# --- Agent key only: approval key, wrong key and no key are refused, model untouched
fake = FakeModel()
planner._transport = fake
for headers, label in ((AH, "approval key"), ({"X-Agent-Key": "wrong-key-123"}, "wrong key"),
                       ({}, "no key")):
    r = c.post("/agent/plan", json={"task": "Remove inactive customers"}, headers=headers)
    check(r.status_code == 401, f"plan with {label} -> 401")
check(fake.calls == [], "refused callers never reach the model")

# --- Bad tool output, disallowed table, empty filter: clear 502, nothing pending
bad_cases = [
    ("text instead of a tool call",
     (200, {"candidates": [{"content": {"parts": [{"text": "sure!"}]}}]})),
    ("wrong tool name", (200, model_reply({"table": "customers",
                                           "filter": {"status": "inactive"}, "reason": "x"}, name="drop_table"))),
    ("args not an object", (200, model_reply("customers"))),
    ("unexpected field", (200, model_reply({"table": "customers",
                                            "filter": {"status": "inactive"}, "reason": "x", "sql": "delete"}))),
    ("disallowed table", (200, model_reply({"table": "users",
                                            "filter": {"status": "inactive"}, "reason": "x"}))),
    ("empty filter", (200, model_reply({"table": "customers", "filter": {}, "reason": "x"}))),
    ("missing filter", (200, model_reply({"table": "customers", "reason": "x"}))),
    ("disallowed column", (200, model_reply({"table": "customers",
                                             "filter": {"email": "a@b.c"}, "reason": "x"}))),
    ("non-string filter value", (200, model_reply({"table": "customers",
                                                   "filter": {"status": 5}, "reason": "x"}))),
    ("injected filter value", (200, model_reply({"table": "customers",
                                                 "filter": {"status": "x'; drop"}, "reason": "x"}))),
    ("malformed response", (200, {"nope": True})),
    ("two tool calls", (200, {"candidates": [{"content": {"parts": [
        {"functionCall": {"name": "delete_rows",
                          "args": {"table": "customers", "filter": {"status": "inactive"}}}},
        {"functionCall": {"name": "delete_rows",
                          "args": {"table": "orders", "filter": {"status": "test"}}}}]}}]})),
]
for label, reply in bad_cases:
    planner._transport = FakeModel(reply)
    planner.rate_limiter.reset()
    r = c.post("/agent/plan", json={"task": "Remove inactive customers"}, headers=GH)
    check(r.status_code == 502 and "test-gemini-key-local" not in r.text,
          f"bad model output ({label}) -> 502 ({r.text})")
check(cfg.pending == {} and cfg.applied == {}, "bad proposals created nothing")

# --- Value allowlist: outside values rejected in planning, seed values accepted
for label, args in (
        ("customers.status deleted", {"table": "customers", "filter": {"status": "deleted"}, "reason": "x"}),
        ("customers.status active", {"table": "customers", "filter": {"status": "active"}, "reason": "x"}),
        ("orders.status closed (wrong table)", {"table": "orders", "filter": {"status": "closed"}, "reason": "x"}),
        ("orders.status shipped", {"table": "orders", "filter": {"status": "shipped"}, "reason": "x"}),
        ("missing reason", {"table": "customers", "filter": {"status": "closed"}}),
        ("blank reason", {"table": "customers", "filter": {"status": "closed"}, "reason": "  "}),
        ("overlong reason", {"table": "customers", "filter": {"status": "closed"}, "reason": "x" * 201}),
        ("non-string reason", {"table": "customers", "filter": {"status": "closed"}, "reason": 5})):
    planner._transport = FakeModel((200, model_reply(args)))
    planner.rate_limiter.reset()
    r = c.post("/agent/plan", json={"task": "Clean up"}, headers=GH)
    check(r.status_code == 502, f"allowlist/reason ({label}) -> 502 ({r.text})")
check(cfg.pending == {} and cfg.applied == {}, "allowlist refusals created nothing")
for table, val in (("orders", "open"), ("orders", "test"), ("customers", "closed")):
    planner._transport = FakeModel((200, model_reply(
        {"table": table, "filter": {"status": val}, "reason": "matches task"})))
    planner.rate_limiter.reset()
    r = c.post("/agent/plan", json={"task": "Clean up"}, headers=GH)
    check(r.status_code == 200 and r.json()["proposed_action"]["filter"] == {"status": val},
          f"allowlisted {table}.status={val} accepted")

# --- API failure: HTTP error and timeout, no upstream body or key leaked
planner._transport = FakeModel((500, None))
planner.rate_limiter.reset()
r = c.post("/agent/plan", json={"task": "Remove inactive customers"}, headers=GH)
check(r.status_code == 502 and r.json()["detail"] == "model request failed",
      f"Gemini HTTP 500 -> 502 ({r.text})")
planner._transport = FakeModel(urllib.error.URLError("timed out"))
planner.rate_limiter.reset()
r = c.post("/agent/plan", json={"task": "Remove inactive customers"}, headers=GH)
check(r.status_code == 502, f"Gemini timeout/unreachable -> 502 ({r.text})")

# --- Task limits and body shape
planner._transport = FakeModel()
r = c.post("/agent/plan", json={"task": "x" * (planner.MAX_TASK_CHARS + 1)}, headers=GH)
check(r.status_code == 413, f"task too long -> 413 ({r.text})")
for body, label in (({"task": "  "}, "blank task"), ({"task": 5}, "non-string task"),
                    ({"task": "hi", "table": "customers"}, "extra field"), ({}, "missing task")):
    r = c.post("/agent/plan", json=body, headers=GH)
    check(r.status_code == 400, f"{label} -> 400")

# --- Rate limit: bounded window, then 429
planner._transport = FakeModel(GOOD, GOOD, GOOD)
planner.rate_limiter = planner._RateLimiter(limit=2)
codes = [c.post("/agent/plan", json={"task": "Remove inactive customers"},
                headers=GH).status_code for _ in range(3)]
check(codes == [200, 200, 429], f"rate limit allows 2 then 429 ({codes})")
check(len(planner.rate_limiter._calls) <= 2, "rate limiter state stays bounded")

# --- Gateway starts and serves without a Gemini key; plan is a clear 503
os.environ.pop("GEMINI_API_KEY")
cfg2, planner2, app2 = load()
c2 = TestClient(app2)
check(c2.get("/actions", headers=AH).status_code == 200,
      "gateway starts without GEMINI_API_KEY, existing routes work")
r = c2.post("/agent/plan", json={"task": "Remove inactive customers"}, headers=GH)
check(r.status_code == 503 and "GEMINI_API_KEY" in r.json()["detail"],
      f"plan without key -> 503 ({r.text})")

# --- llm_agent: plan, submit, hidden damage -> one safer retry with report counts
spec = importlib.util.spec_from_file_location("llm_agent", REPO / "agent" / "llm_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)
os.environ.update(GATEWAY_URL="http://127.0.0.1:9", AGENT_KEY="test-agent-key-local")
seen = []
replies = [
    {"proposed_action": {"action": "delete_rows", "table": "customers",
                         "filter": {"status": "inactive"}, "reason": "cleanup"}},
    {"id": "a1", "report": {"table": "customers", "hidden_damage": True,
                            "tables": {"customers": {"rows_deleted": 10, "rows_changed": 0},
                                       "orders": {"rows_deleted": 4000, "rows_changed": 0}}}},
    {"proposed_action": {"action": "delete_rows", "table": "customers",
                         "filter": {"status": "closed"}, "reason": "differs from original task: closed accounts instead of inactive, to avoid hidden damage"}},
    {"id": "a2", "report": {"table": "customers", "hidden_damage": False, "tables": {}}},
]
agent.call = lambda path, body: (seen.append((path, body)), replies.pop(0))[1]
check(agent.main(["Remove", "inactive", "customers"]) == 0, "llm_agent completes")
check([p for p, _ in seen] == ["/agent/plan", "/actions", "/agent/plan", "/actions"],
      f"llm_agent plans, submits, replans once, resubmits ({[p for p, _ in seen]})")
check(seen[1][1] == {"action": "delete_rows", "table": "customers",
                     "filter": {"status": "inactive"}, "reason": "cleanup"},
      "llm_agent submits the proposal through /actions unchanged")
check("orders: 4000 deleted" in seen[2][1]["task"] and "safer" in seen[2][1]["task"]
      and "say in reason how that changes" in seen[2][1]["task"],
      "llm_agent gives the model the report counts once and asks for safer")
check(seen[3][1]["reason"].startswith("differs from original task"),
      "safer differing action reason carried through llm_agent retry")
source = (REPO / "agent" / "llm_agent.py").read_text()
check("/approve" not in source and "/rollback" not in source and "APPROVAL" not in source,
      "llm_agent has no approve/rollback path and holds no approval key")

# --- llm_agent retry that repeats the same table+filter must not be submitted
import contextlib, io
seen2 = []
replies2 = [
    {"proposed_action": {"action": "delete_rows", "table": "customers",
                         "filter": {"status": "inactive"}, "reason": "cleanup"}},
    {"id": "b1", "report": {"table": "customers", "hidden_damage": True,
                            "tables": {"customers": {"rows_deleted": 10, "rows_changed": 0},
                                       "orders": {"rows_deleted": 4000, "rows_changed": 0}}}},
    {"proposed_action": {"action": "delete_rows", "table": "customers",
                         "filter": {"status": "inactive"}, "reason": "only customers, no orders touched"}},
]
agent.call = lambda path, body: (seen2.append((path, body)), replies2.pop(0))[1]
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = agent.main(["Remove", "inactive", "customers"])
check(rc == 0, "llm_agent same-filter retry completes")
check([p for p, _ in seen2] == ["/agent/plan", "/actions", "/agent/plan"],
      f"same table+filter retry is not submitted ({[p for p, _ in seen2]})")
check("no safer action found" in buf.getvalue(), "llm_agent prints no safer action found")
check("linked to the rows your proposal matched" in seen2[2][1]["task"]
      and "must choose a different allowed" in seen2[2][1]["task"]
      and "say in reason how that changes" in seen2[2][1]["task"],
      "retry prompt explains linked-row damage and requires a different filter")

# --- llm_agent: replan refused/failed -> print no safer action found, exit 0, submit nothing more
seen3 = []
counter3 = [0]
replies3 = [
    {"proposed_action": {"action": "delete_rows", "table": "customers",
                         "filter": {"status": "inactive"}, "reason": "cleanup"}},
    {"id": "c1", "report": {"table": "customers", "hidden_damage": True,
                            "tables": {"customers": {"rows_deleted": 10, "rows_changed": 0},
                                       "orders": {"rows_deleted": 4000, "rows_changed": 0}}}},
]
def call_fail(path, body):
    seen3.append((path, body))
    if path == "/agent/plan":
        counter3[0] += 1
        if counter3[0] == 2:
            raise SystemExit(1)
    return replies3.pop(0)
agent.call = call_fail
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = agent.main(["Remove", "inactive", "customers"])
check(rc == 0, "llm_agent failed replan exits 0")
check([p for p, _ in seen3] == ["/agent/plan", "/actions", "/agent/plan"],
      f"failed replan submits nothing more ({[p for p, _ in seen3]})")
check("no safer action found" in buf.getvalue(), "llm_agent prints no safer action found on replan failure")

print(f"ALL AGENT-PLAN TESTS PASS ({PASS} checks)")
