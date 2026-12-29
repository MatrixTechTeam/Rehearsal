"""Tests for demo/local-proxy.py: loopback only, logs nothing, fresh
upstream connection per request.

Run (from repo root): python tests/test_local_proxy.py
"""
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PROXY = REPO / "demo" / "local-proxy.py"
PASS = 0


def check(cond, label):
    global PASS
    if not cond:
        print(f"FAIL {label}")
        raise SystemExit(1)
    PASS += 1
    print(f"PASS {label}")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Upstream:
    """Raw HTTP upstream counting connections, echoing method + body."""

    def __init__(self, chunked=False):
        self.chunked = chunked
        self.connections = 0
        self.requests = []
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._handle, args=(conn,),
                             daemon=True).start()

    def _handle(self, conn):
        with conn:
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                raw += chunk
            head, body = raw.split(b"\r\n\r\n", 1)
            length = 0
            for line in head.split(b"\r\n")[1:]:
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            while len(body) < length:
                body += conn.recv(65536)
            self.requests.append((head.split(b"\r\n")[0], body))
            payload = b"echo:" + body
            if self.chunked:
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                             b"Connection: close\r\n\r\n"
                             + b"%x\r\n%s\r\n0\r\n\r\n" % (len(payload), payload))
            else:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n"
                             b"Connection: close\r\n\r\n%s"
                             % (len(payload), payload))


def request(port, raw):
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(raw)
        out = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return out
            out += chunk


def start_proxy(upstream_port):
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(PROXY), str(port), str(upstream_port)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for _ in range(100):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                break
        except OSError:
            if proc.poll() is not None:
                raise RuntimeError("proxy exited early")
            time.sleep(0.05)
    return proc, port


# Non-loopback bind refused
proc = subprocess.run([sys.executable, str(PROXY), "--host", "0.0.0.0"],
                      capture_output=True, text=True, timeout=10)
check(proc.returncode == 2 and "127.0.0.1" in proc.stderr,
      "non-loopback bind refused")

upstream = Upstream()
proc, port = start_proxy(upstream.port)
try:
    before = upstream.connections
    r1 = request(port, b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
    r2 = request(port, b"POST /actions/x/approve HTTP/1.1\r\n"
                       b"Host: 127.0.0.1\r\nContent-Length: 7\r\n"
                       b"X-Approval-Key: synthetic-key\r\n\r\n"
                       b'{"a":1}')
    check(b"200 OK" in r1 and b"echo:" in r1, "GET forwarded")
    check(b'echo:{"a":1}' in r2, "POST body forwarded")
    check(upstream.connections - before == 2,
          "fresh upstream connection per request")
    check(upstream.requests[-1][0].startswith(b"POST /actions/x/approve"),
          "method and path preserved")
finally:
    proc.terminate()
    out, err = proc.communicate(timeout=10)
check(out == "" and err == "", "proxy logs nothing")
check("synthetic-key" not in out + err, "key never logged")

# Chunked upstream response relayed
upstream = Upstream(chunked=True)
proc, port = start_proxy(upstream.port)
try:
    r = request(port, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
    check(b"chunked" in r.lower() and b"echo:" in r,
          "chunked response relayed")
finally:
    proc.terminate()
    proc.communicate(timeout=10)

# Upstream down: clean 502, no request headers leaked back
proc, port = start_proxy(free_port())
try:
    r = request(port, b"GET / HTTP/1.1\r\nHost: x\r\n"
                      b"X-Approval-Key: synthetic-key\r\n\r\n")
    check(b"502" in r and b"synthetic-key" not in r,
          "upstream down gives clean 502 without leaking headers")
finally:
    proc.terminate()
    out, err = proc.communicate(timeout=10)
check(out == "" and err == "", "proxy logs nothing on upstream failure")

print(f"ALL LOCAL-PROXY TESTS PASS ({PASS} checks)")
