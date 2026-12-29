"""Fake-vx tests for demo/run-demo.sh: preflight order and failure cases.

Hermetic: temp copy of demo/ + agent/scripted_agent.py, fake `vx` and
`ip` on PATH, stub gateway on loopback, synthetic keys only. Asserts
the demo stops on failure, runs every check before RESET/seed, always
prints already-submitted pending IDs, and never prints a key.

Run (from repo root): python tests/test_demo_fake_vx.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
APPROVAL = "synthetic-approval-key"
VIRTAX = "synthetic-virtax-key"
ID1 = "a" * 32
ID2 = "b" * 32
PASS = 0


def check(cond, label):
    global PASS
    if not cond:
        print(f"FAIL {label}")
        raise SystemExit(1)
    PASS += 1
    print(f"PASS {label}")


# --- stub gateway -------------------------------------------------------
class Gateway:
    pending = 2  # includes the two submitted ids, so deadlines resolve

    @classmethod
    def handler(cls):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.headers.get("X-Approval-Key") != APPROVAL:
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"detail":"wrong key"}')
                    return
                now = time.time()
                items = [{"id": ID1, "expires_at": now + 600, "expires_in": 600},
                         {"id": ID2, "expires_at": now + 600, "expires_in": 600}]
                items += [{"id": f"{i:032x}", "expires_at": now + 600,
                           "expires_in": 600}
                          for i in range(max(0, cls.pending - 2))]
                body = json.dumps(items[:cls.pending]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        return H


server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway.handler())
threading.Thread(target=server.serve_forever, daemon=True).start()
GATEWAY_URL = f"http://127.0.0.1:{server.server_address[1]}"

FAKE_VX = r'''#!/usr/bin/env python3
import hashlib, json, os, sys
log = os.environ["FAKE_VX_LOG"]
state = os.environ["FAKE_VX_STATE"]
fail = os.environ.get("FAKE_VX_FAIL", "")
args = sys.argv[1:]
def note(text):
    with open(log, "a") as f:
        f.write(text + "\n")
if args[:2] == ["machine", "list"]:
    note("list")
    print(json.dumps({"machines": [
        {"id": "db-1", "name": "db-main"},
        {"id": "agent-1-id", "name": "agent-1"}]}))
    raise SystemExit(0)
if args[:3] == ["machine", "fs", "write"]:
    note("copy " + args[3])
    if fail == "copy":
        print("copy failed", file=sys.stderr); raise SystemExit(1)
    src = args[args.index("--input") + 1]
    digest = hashlib.sha256(open(src, "rb").read()).hexdigest()
    open(os.path.join(state, "copied.sha"), "w").write(digest)
    raise SystemExit(0)
if args[:2] == ["machine", "exec"]:
    target, cmd = args[2], args[4:]
    joined = " ".join(cmd)
    if cmd[0] == "psql" and "ON_ERROR_STOP" in joined:
        note("SEED " + target)
        if fail == "seed":
            print("seed boom", file=sys.stderr); raise SystemExit(1)
        open(os.path.join(state, "seeded"), "w").write("1")
        raise SystemExit(0)
    if cmd[0] == "psql" and "to_regclass" in joined:
        note("counts-pre " + target)
        if fail == "counts":
            print("counts boom", file=sys.stderr); raise SystemExit(1)
        print("customers=3 orders=7"); raise SystemExit(0)
    if cmd[0] == "psql":
        note("counts-post " + target)
        seeded = os.path.exists(os.path.join(state, "seeded"))
        print("customers=15 orders=4000" if seeded else "customers=3 orders=7")
        raise SystemExit(0)
    if cmd[0] == "sync":
        note("sync " + target); raise SystemExit(0)
    if cmd[0] == "sha256sum":
        note("hash " + target)
        digest = open(os.path.join(state, "copied.sha")).read()
        if fail == "hash":
            digest = "0" * 64
        print(digest + "  " + cmd[1]); raise SystemExit(0)
    if cmd[:2] == ["python3", "-c"]:
        note("agent-env " + target)
        if fail == "agentenv":
            print("agent VM missing env: AGENT_KEY", file=sys.stderr)
            raise SystemExit(1)
        raise SystemExit(0)
    if cmd == ["python3", "/root/scripted_agent.py"]:
        note("agent-run " + target)
        mode = os.environ.get("FAKE_AGENT_MODE", "ok")
        if mode == "fail":
            print("gateway unreachable", file=sys.stderr); raise SystemExit(3)
        print(json.dumps({"id": "a" * 32, "report": {"hidden_damage": True}}, indent=2))
        if mode == "second-fails":
            print("gateway /actions -> HTTP 429: too many pending", file=sys.stderr)
            raise SystemExit(1)
        print("hidden damage reported - requesting the safer delete instead")
        print(json.dumps({"id": "b" * 32, "report": {"hidden_damage": False}}, indent=2))
        raise SystemExit(0)
note("other " + " ".join(args))
raise SystemExit(1)
'''

FAKE_IP = """#!/bin/sh
echo '2: eth0    inet 10.0.0.5/24 brd 10.0.0.255 scope global eth0'
"""


def make_root():
    root = Path(tempfile.mkdtemp(prefix="demo-test-"))
    (root / "demo").mkdir()
    (root / "agent").mkdir()
    (root / "bin").mkdir()
    (root / "home" / ".virtax-state").mkdir(parents=True)
    (root / "state").mkdir()
    shutil.copy(REPO / "demo" / "run-demo.sh", root / "demo" / "run-demo.sh")
    shutil.copy(REPO / "demo" / "seed.sql", root / "demo" / "seed.sql")
    shutil.copy(REPO / "agent" / "scripted_agent.py",
                root / "agent" / "scripted_agent.py")
    (root / "home" / ".virtax-state" / "api-key").write_text(VIRTAX + "\n")
    (root / "current_db.txt").write_text("db-1\n")
    (root / "agent-machine-id.txt").write_text("agent-1-id\n")
    for name, content in (("vx", FAKE_VX), ("ip", FAKE_IP)):
        path = root / "bin" / name
        path.write_text(content)
        path.chmod(0o755)
    return root


def run(root, stdin="RESET\n", pending=2, **env_over):
    Gateway.pending = pending
    log = root / "vx.log"
    log.write_text("")
    env = {
        "PATH": f"{root / 'bin'}:/usr/bin:/bin",
        "HOME": str(root / "home"),
        "APPROVAL_KEY": APPROVAL,
        "DEMO_GATEWAY_URL": GATEWAY_URL,
        "FAKE_VX_LOG": str(log),
        "FAKE_VX_STATE": str(root / "state"),
        "TMPDIR": str(root),
    }
    env.update(env_over)
    proc = subprocess.run(["bash", "demo/run-demo.sh"], cwd=root, env=env,
                          input=stdin, capture_output=True, text=True,
                          timeout=60)
    out = proc.stdout + proc.stderr
    check(APPROVAL not in out and VIRTAX not in out,
          "no key printed")
    return proc, out, log.read_text()


# Happy path
root = make_root()
proc, out, log = run(root)
check(proc.returncode == 0, f"happy path exit 0 (rc={proc.returncode})")
check("database: db-main (db-1)" in out, "database identity shown")
check("current rows on db-main: customers=3 orders=7" in out,
      "current counts shown before RESET")
check("customers=15 orders=4000" in out, "seed verified 15/4000")
check(ID1 in out and ID2 in out, "pending IDs printed")
check("expires at" in out, "expiry deadline printed")
check("demo/local-proxy.py 9222 9100" in out, "local-proxy step printed")
check("http://127.0.0.1:9222" in out, "screen URL printed")
check(log.index("copy") < log.index("SEED") < log.index("agent-run"),
      "copy before seed before agent run")

# RESET not typed: no seed
root = make_root()
proc, out, log = run(root, stdin="no\n")
check(proc.returncode != 0 and "SEED" not in log and "agent-run" not in log,
      "RESET not typed aborts without seed")

# Seed failure stops, agent never runs
root = make_root()
proc, out, log = run(root, FAKE_VX_FAIL="seed")
check(proc.returncode != 0 and "agent-run" not in log,
      "seed failure stops before agent")

# Copy failure stops before seed (no stale script, no wipe)
root = make_root()
proc, out, log = run(root, FAKE_VX_FAIL="copy")
check(proc.returncode != 0 and "SEED" not in log and "agent-run" not in log,
      "copy failure stops before seed")

# Hash mismatch stops before seed
root = make_root()
proc, out, log = run(root, FAKE_VX_FAIL="hash")
check(proc.returncode != 0 and "SEED" not in log,
      "hash mismatch stops before seed")

# Agent env missing stops before seed
root = make_root()
proc, out, log = run(root, FAKE_VX_FAIL="agentenv")
check(proc.returncode != 0 and "SEED" not in log,
      "agent env failure stops before seed")

# Counts failure stops before seed
root = make_root()
proc, out, log = run(root, FAKE_VX_FAIL="counts")
check(proc.returncode != 0 and "SEED" not in log,
      "counts failure stops before seed")

# Missing / empty current_db.txt stops before everything destructive
for label, setup in (("missing", lambda r: (r / "current_db.txt").unlink()),
                     ("empty", lambda r: (r / "current_db.txt").write_text("\n"))):
    root = make_root()
    setup(root)
    proc, out, log = run(root)
    check(proc.returncode != 0 and "SEED" not in log and "agent-run" not in log,
          f"{label} current_db.txt stops demo")

# Database equals agent VM refused
root = make_root()
(root / "current_db.txt").write_text("agent-1-id\n")
proc, out, log = run(root)
check(proc.returncode != 0 and "SEED" not in log and "same machine" in out,
      "database == agent VM refused")

# Gateway down stops before copy and seed
root = make_root()
proc, out, log = run(root, DEMO_GATEWAY_URL="http://127.0.0.1:1")
check(proc.returncode != 0 and "SEED" not in log and "copy" not in log,
      "gateway down stops before copy/seed")

# Wrong approval key stops before seed, key not printed (checked in run)
root = make_root()
proc, out, log = run(root, APPROVAL_KEY="wrong-synthetic-key")
check(proc.returncode != 0 and "SEED" not in log,
      "wrong approval key stops before seed")

# Pending cap full stops before copy and seed
root = make_root()
proc, out, log = run(root, pending=20)
check(proc.returncode != 0 and "SEED" not in log and "copy" not in log
      and "pending slot" in out,
      "pending cap full stops before seed")

# 19 pending also refused at preflight (demo needs 2 slots)
root = make_root()
proc, out, log = run(root, pending=19)
check(proc.returncode != 0 and "SEED" not in log,
      "19 pending refused at preflight")

# Race: room at preflight, second submission 429s. First ID still printed.
root = make_root()
proc, out, log = run(root, pending=18, FAKE_AGENT_MODE="second-fails")
check(proc.returncode == 1 and ID1 in out and "still pending" in out,
      "second-submission failure prints first pending ID, exits nonzero")

# Agent failure with no submissions
root = make_root()
proc, out, log = run(root, FAKE_AGENT_MODE="fail")
check(proc.returncode == 3 and "No request IDs" in out,
      "agent failure with no IDs reported, exit code kept")

# DB_FILE resolution agrees with the gateway: ~/current_db.txt is found
# even with no repo-root file, and wins over a stale repo-root file.
root = make_root()
(root / "current_db.txt").unlink()
(root / "home" / "current_db.txt").write_text("db-1\n")
proc, out, log = run(root)
check(proc.returncode == 0 and "database: db-main (db-1)" in out,
      "~/current_db.txt found by demo")
root = make_root()
(root / "current_db.txt").write_text("agent-1-id\n")
(root / "home" / "current_db.txt").write_text("db-1\n")
proc, out, log = run(root)
check(proc.returncode == 0 and "database: db-main (db-1)" in out,
      "~/current_db.txt wins over stale repo-root file")
# Relative DB_FILE resolves under HOME in the demo too.
root = make_root()
(root / "current_db.txt").unlink()
(root / "home" / "state").mkdir()
(root / "home" / "state" / "db.txt").write_text("db-1\n")
proc, out, log = run(root, DB_FILE="state/db.txt")
check(proc.returncode == 0 and "database: db-main (db-1)" in out,
      "relative DB_FILE resolves under HOME in demo")

server.shutdown()
print(f"ALL DEMO FAKE-VX TESTS PASS ({PASS} checks)")
