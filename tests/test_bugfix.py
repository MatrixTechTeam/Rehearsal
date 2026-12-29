"""Regression tests for the bugfix branch.

Covers clear missing-key startup errors, scripted-agent network failures
without retries, and cwd-independent DB_FILE resolution shared by the
gateway and demo. Synthetic keys and temp directories only.

Run (from repo root): python tests/test_bugfix.py
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
APPROVAL = "synthetic-approval-key"
AGENT = "synthetic-agent-key"
PASS = 0


def check(cond, label):
    global PASS
    if not cond:
        print(f"FAIL {label}")
        raise SystemExit(1)
    PASS += 1
    print(f"PASS {label}")


def run_config(env_over, cwd):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd / "home"),
        "PYTHONPATH": str(REPO),
        "DB_ID": "initial-db",
        "APPROVAL_KEY": APPROVAL,
        "AGENT_KEY": AGENT,
        "DB_FILE": str(cwd / "state" / "current_db.txt"),
    }
    (cwd / "home").mkdir(parents=True, exist_ok=True)
    (cwd / "state").mkdir(parents=True, exist_ok=True)
    for key, value in env_over.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return subprocess.run(
        [sys.executable, "-c",
         "from gateway_app import config; "
         "print(config.DB_FILE); print(config.DB_ID)"],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=30)


with tempfile.TemporaryDirectory(prefix="bugfix-config-") as td:
    root = Path(td)
    for var in ("APPROVAL_KEY", "AGENT_KEY"):
        for label, value in (("missing", None), ("blank", "  ")):
            proc = run_config({var: value}, root)
            out = proc.stdout + proc.stderr
            check(proc.returncode != 0 and f"{var} is not set" in out
                  and "Traceback" not in out and "KeyError" not in out,
                  f"{label} {var} refused clearly")
            check(APPROVAL not in out and AGENT not in out,
                  f"{label} {var} error prints no key value")

    # Relative DB_FILE: same resolved file from different working folders,
    # anchored at HOME so an existing ~/current_db.txt is found.
    home = root / "home"
    home.mkdir(exist_ok=True)
    (home / "current_db.txt").write_text("rollback-db\n")
    cwd_a, cwd_b = root / "a", root / "b"
    cwd_a.mkdir(); cwd_b.mkdir()
    results = []
    for cwd in (cwd_a, cwd_b):
        proc = run_config({"DB_FILE": "current_db.txt",
                           "HOME": str(home)}, cwd)
        check(proc.returncode == 0, f"relative DB_FILE loads from {cwd.name}")
        results.append(proc.stdout.splitlines())
    check(results[0] == results[1]
          and results[0][0] == str(home / "current_db.txt")
          and results[0][1] == "rollback-db",
          "relative DB_FILE resolves to ~/current_db.txt from any cwd")

    # A new relative path is created under HOME, not the cwd.
    proc = run_config({"DB_FILE": "state/current_db.txt",
                       "HOME": str(home)}, cwd_a)
    lines = proc.stdout.splitlines()
    check(proc.returncode == 0
          and lines[0] == str(home / "state" / "current_db.txt")
          and (home / "state" / "current_db.txt").read_text().strip()
          == "initial-db"
          and not (cwd_a / "state" / "current_db.txt").exists(),
          "new relative DB_FILE created under HOME")

    # Absolute DB_FILE is unchanged.
    absolute = root / "elsewhere" / "db.txt"
    absolute.parent.mkdir()
    absolute.write_text("absolute-db\n")
    proc = run_config({"DB_FILE": str(absolute)}, cwd_b)
    lines = proc.stdout.splitlines()
    check(proc.returncode == 0 and lines == [str(absolute), "absolute-db"],
          "absolute DB_FILE unchanged")


# --- scripted agent network failures -------------------------------------
spec = importlib.util.spec_from_file_location(
    "scripted_agent", REPO / "agent" / "scripted_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)
os.environ["GATEWAY_URL"] = "http://127.0.0.1:9"
os.environ["AGENT_KEY"] = AGENT


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


def run_agent(side_effects):
    attempts = []

    def fake_urlopen(req, timeout=None):
        attempts.append(req.full_url)
        effect = side_effects[len(attempts) - 1]
        if isinstance(effect, BaseException):
            raise effect
        return FakeResponse(effect)

    original = agent.urllib.request.urlopen
    agent.urllib.request.urlopen = fake_urlopen
    out, err = io.StringIO(), io.StringIO()
    code = None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = agent.main()
    except SystemExit as e:
        code = e.code
    finally:
        agent.urllib.request.urlopen = original
    return code, out.getvalue(), err.getvalue(), attempts


first = {"id": "a" * 32, "report": {"hidden_damage": True}}

code, out, err, attempts = run_agent(
    [urllib.error.URLError("connection refused")])
check(code == 1 and len(attempts) == 1 and "unreachable" in err
      and "not retrying" in err and "Traceback" not in err,
      "scripted agent: unreachable gateway, clear message, no retry")

code, out, err, attempts = run_agent([TimeoutError("timed out")])
check(code == 1 and len(attempts) == 1 and "timed out" in err
      and "may have" in err and "Traceback" not in err,
      "scripted agent: timeout, clear message, no retry")

code, out, err, attempts = run_agent(
    [first, urllib.error.URLError(TimeoutError("timed out"))])
check(code == 1 and len(attempts) == 2 and "timed out" in err
      and ("a" * 32) in (out + err) and "already submitted" in err,
      "scripted agent: second submission failure prints first pending id")

print(f"ALL BUGFIX TESTS PASS ({PASS} checks)")
