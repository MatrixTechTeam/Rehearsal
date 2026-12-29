#!/usr/bin/env python3
"""Loopback-only proxy for viewing the Greybox approval screen.

Typical use, on your own machine, after an SSH tunnel forwards the
gateway to local port 9100:

    ssh -N -L 9100:127.0.0.1:9000 <gray-fawn ssh host>
    python3 demo/local-proxy.py 9222 9100
    # open http://127.0.0.1:9222

Safety properties:
  - listens on 127.0.0.1 only; any other bind address is refused
  - logs nothing: no request lines, headers, bodies or errors printed
  - one fresh upstream connection per request, closed afterwards
    (no connection pooling, no keep-alive reuse)
  - plain HTTP forwarding only; it does not intercept TLS and must
    only point at the SSH tunnel endpoint, never the public gateway

Stdlib only.
"""
import argparse
import socket
import sys
import threading

MAX_HEADER = 65536
RECV = 65536


def _read_until(sock, marker, limit):
    buf = b""
    while marker not in buf:
        chunk = sock.recv(RECV)
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit:
            raise ValueError("header too large")
    return buf


def _read_exact(sock, buf, count):
    while len(buf) < count:
        chunk = sock.recv(min(RECV, count - len(buf)))
        if not chunk:
            break
        buf += chunk
    return buf


def _read_chunked(sock, buf):
    """Return the raw chunked body (forwarded as-is)."""
    out = b""
    while True:
        while b"\r\n" not in buf:
            chunk = sock.recv(RECV)
            if not chunk:
                return out + buf
            buf += chunk
        line, buf = buf.split(b"\r\n", 1)
        out += line + b"\r\n"
        try:
            size = int(line.split(b";", 1)[0].strip(), 16)
        except ValueError:
            raise ValueError("bad chunk size")
        if size == 0:
            # Trailer part ends with an empty line.
            while not buf.startswith(b"\r\n") and b"\r\n\r\n" not in buf:
                chunk = sock.recv(RECV)
                if not chunk:
                    break
                buf += chunk
            if buf.startswith(b"\r\n"):
                out += b"\r\n"
            else:
                head, _, _ = buf.partition(b"\r\n\r\n")
                out += head + b"\r\n\r\n"
            return out
        need = size + 2  # chunk data + CRLF
        buf = _read_exact(sock, buf, need)
        out += buf[:need]
        buf = buf[need:]


def _parse_headers(head):
    lines = head.split(b"\r\n")
    headers = {}
    for line in lines[1:]:
        if b":" in line:
            name, value = line.split(b":", 1)
            headers[name.strip().lower()] = value.strip()
    return lines[0], headers


def handle(client, upstream_host, upstream_port):
    try:
        raw = _read_until(client, b"\r\n\r\n", MAX_HEADER)
        if b"\r\n\r\n" not in raw:
            return
        head, body = raw.split(b"\r\n\r\n", 1)
        request_line, headers = _parse_headers(head)
        if headers.get(b"transfer-encoding", b"").lower() == b"chunked":
            body = _read_chunked(client, body)
        else:
            try:
                length = int(headers.get(b"content-length", b"0"))
            except ValueError:
                length = 0
            if length < 0:
                length = 0
            body = _read_exact(client, body, length)

        # Rebuild the request with Connection: close so the upstream
        # response ends by EOF and nothing is pooled or reused.
        out_lines = [request_line]
        for line in head.split(b"\r\n")[1:]:
            name = line.split(b":", 1)[0].strip().lower()
            if name in (b"connection", b"proxy-connection", b"keep-alive"):
                continue
            out_lines.append(line)
        out_lines.append(b"Connection: close")
        request = b"\r\n".join(out_lines) + b"\r\n\r\n" + body

        try:
            upstream = socket.create_connection(
                (upstream_host, upstream_port), timeout=30)
        except OSError:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n"
                           b"Content-Length: 12\r\n"
                           b"Connection: close\r\n\r\n"
                           b"bad gateway\n")
            return
        with upstream:
            upstream.sendall(request)
            while True:
                chunk = upstream.recv(RECV)
                if not chunk:
                    break
                client.sendall(chunk)
    except (OSError, ValueError):
        # Log nothing; a clean close is the whole error report.
        pass
    finally:
        try:
            client.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        client.close()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Loopback-only proxy to the approval screen tunnel.")
    parser.add_argument("listen_port", nargs="?", type=int, default=9222)
    parser.add_argument("upstream_port", nargs="?", type=int, default=9100)
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (127.0.0.1 only)")
    parser.add_argument("--upstream-host", default="127.0.0.1")
    args = parser.parse_args(argv)

    if args.host != "127.0.0.1":
        print("local-proxy: refusing to listen on anything but 127.0.0.1",
              file=sys.stderr)
        return 2
    for port in (args.listen_port, args.upstream_port):
        if not 1 <= port <= 65535:
            print("local-proxy: port out of range", file=sys.stderr)
            return 2

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.listen_port))
    server.listen(64)
    try:
        while True:
            client, _ = server.accept()
            thread = threading.Thread(
                target=handle,
                args=(client, args.upstream_host, args.upstream_port),
                daemon=True)
            thread.start()
    except KeyboardInterrupt:
        return 0
    finally:
        server.close()


if __name__ == "__main__":
    raise SystemExit(main())
