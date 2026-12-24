#!/usr/bin/env python3
"""Egress proxy for crawls — runs on oracle2 so crawl traffic leaves via its IP.

Why this exists:
  * contabo1 owns the schedule and the data (hosting rule: services live on contabo1).
  * The fetches must not egress from contabo1's own IP — blocked crawler traffic would
    tar the rest of that host's outbound reputation with it.
  * oracle1 holds the persistent Oracle public IP (144.24.242.160); oracle2 has its own
    ephemeral public IP (152.67.86.81) with no DNS pointing at it, so egress there is
    cheap to rotate and change.

Behaviour: HTTP forward proxy (absolute-URI GET/POST rewritten to origin form) plus
HTTPS CONNECT tunnelling. Optional shared-secret auth via Proxy-Authorization.
Bound to 0.0.0.0:8888 but the OCI Security List only admits contabo1's IP.

Usage (on oracle2):
  python3 egress_proxy.py --listen 0.0.0.0:8888 --secret "$(cat ~/.egress/secret)"
"""

from __future__ import annotations

import argparse
import base64
import select
import socket
import socketserver
import sys
import urllib.parse

BUFSIZE = 65536


def log(msg: str) -> None:
    print(msg, flush=True)


class Proxy(socketserver.BaseRequestHandler):
    secret: str = ""

    # ---------------------------------------------------------------- helpers
    def _auth_ok(self, header_blob: str) -> bool:
        if not self.secret:
            return True
        for line in header_blob.split("\r\n"):
            if line.lower().startswith("proxy-authorization:"):
                val = line.split(":", 1)[1].strip()
                if val.lower().startswith("basic "):
                    try:
                        dec = base64.b64decode(val[6:]).decode()
                    except Exception:
                        return False
                    return dec.split(":", 1)[-1] == self.secret
        return False

    def _fail(self, code: int, reason: str) -> None:
        try:
            self.request.sendall(
                f"HTTP/1.1 {code} {reason}\r\nContent-Length: 0\r\n\r\n".encode()
            )
        except OSError:
            pass

    # ------------------------------------------------------------------ main
    def handle(self) -> None:
        data = self.request.recv(BUFSIZE)
        if not data:
            return
        head, sep, rest = data.partition(b"\r\n\r\n")
        head_s = head.decode("latin-1")
        lines = head_s.split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            return
        method, target = parts[0].upper(), parts[1]
        header_blob = "\r\n".join(lines[1:])

        if not self._auth_ok(header_blob):
            self._fail(407, "Proxy Authentication Required")
            return

        if method == "CONNECT":
            host, _, port = target.partition(":")
            try:
                up = socket.create_connection((host, int(port or 443)), timeout=30)
            except OSError as e:
                log(f"CONNECT {target} failed: {e}")
                self._fail(502, "Bad Gateway")
                return
            self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if rest:
                up.sendall(rest)
            _splice(self.request, up)
            return

        # Plain HTTP: absolute-URI -> origin-form
        url = urllib.parse.urlsplit(target)
        host, port = url.hostname, url.port or 80
        if not host:
            self._fail(400, "Bad Request")
            return
        path = (url.path or "/") + (f"?{url.query}" if url.query else "")
        try:
            up = socket.create_connection((host, port), timeout=30)
        except OSError as e:
            log(f"{method} {host}:{port} failed: {e}")
            self._fail(502, "Bad Gateway")
            return
        kept = [
            l for l in lines[1:]
            if l and not l.lower().startswith("proxy-")
        ]
        req = f"{method} {path} {parts[2] if len(parts) > 2 else 'HTTP/1.1'}\r\n"
        req += "\r\n".join(kept) + "\r\n\r\n"
        up.sendall(req.encode("latin-1") + rest)
        _splice(self.request, up)


def _splice(a: socket.socket, b: socket.socket) -> None:
    """Shuttle bytes both ways until either side closes."""
    socks = [a, b]
    try:
        while True:
            try:
                r, _, x = select.select(socks, [], socks, 120)
            except OSError:
                return
            if x or not r:
                return
            for s in r:
                other = b if s is a else a
                try:
                    chunk = s.recv(BUFSIZE)
                except OSError:
                    return
                if not chunk:
                    return
                try:
                    other.sendall(chunk)
                except OSError:
                    return
    finally:
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", default="0.0.0.0:8888")
    ap.add_argument("--secret", default="")
    a = ap.parse_args()
    host, _, port = a.listen.rpartition(":")
    Proxy.secret = a.secret
    srv = Server((host or "0.0.0.0", int(port)), Proxy)
    log(f"egress proxy on {a.listen} auth={'on' if a.secret else 'OFF'}")
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
