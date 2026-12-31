"""Loopback-only HTTP host. Each URL maps to a single digest-checked site, never an API."""

import contextlib
import secrets
import threading
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from app.errors import AppError
from app.harness.files import checked, fingerprint, manifest, sha

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".wav": "audio/wav",
    ".txt": "text/plain; charset=utf-8",
}


@dataclass(frozen=True)
class Site:
    root: Path
    hashes: dict[str, str]


class Handler(BaseHTTPRequestHandler):
    server_version = "H5"
    sys_version = ""

    def log_message(self, *args):
        return

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        try:
            if self.headers.get("Host") != self.server.host:
                self.send_error(403)
                return
            token, sep, name = unquote(urlsplit(self.path).path).lstrip("/").partition("/")
            site = self.server.sites.get(token)
            name = name or "index.html"
            if not sep or not site or name not in site.hashes:
                self.send_error(404)
                return
            path = checked(site.root, name)
            if path.suffix not in MIME or path.stat().st_size > 64_000_000:
                self.send_error(403)
                return
            data = path.read_bytes()
            if sha(data) != site.hashes[name]:
                self.send_error(409)
                return
            prefix = f"http://{self.server.host}/{token}/"
            self.send_response(200)
            self.send_header("Content-Type", MIME[path.suffix])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()"
            )
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; script-src {prefix}; style-src {prefix} 'unsafe-inline'; "
                f"img-src {prefix} data: blob:; media-src {prefix} data: blob:; connect-src {prefix}; "
                "form-action 'none'; base-uri 'none'; object-src 'none'; frame-src 'none'; worker-src 'none'",
            )
            self.end_headers()
            if not head:
                self.wfile.write(data)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            return
        except (ValueError, OSError, AppError):
            self.send_error(404)


class PreviewHost:
    def __init__(self):
        self.lock = threading.Lock()
        self.sites: dict[str, Site] = {}
        self.keys: dict[tuple[Path, str], str] = {}
        self.server = None
        self.thread = None

    def expose(self, root: Path, digest: str) -> str:
        hashes = manifest(root)
        if "index.html" not in hashes or fingerprint(hashes) != digest:
            raise AppError(409, "preview_digest", "预览目录不完整或内容已变化")
        with self.lock:
            if not self.server:
                server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                server.host = f"127.0.0.1:{server.server_port}"
                server.sites = self.sites
                self.server = server
                self.thread = threading.Thread(
                    target=server.serve_forever, args=(0.1,), daemon=True
                )
                self.thread.start()
            token = self.keys.setdefault((root, digest), secrets.token_hex(24))
            self.sites[token] = Site(root, hashes)
            return f"http://{self.server.host}/{token}/index.html"

    def close(self):
        with self.lock:
            if self.server:
                self.server.shutdown()
                self.server.server_close()
                self.thread.join(timeout=5)
                self.server = None
                self.keys.clear()
                self.sites.clear()


class PreviewPool:
    """Give each embedded game its own origin so canvas pixels stay readable without sharing DOM/storage."""

    def __init__(self, capacity: int = 24):
        self.capacity = capacity
        self.hosts: OrderedDict[tuple[Path, str], PreviewHost] = OrderedDict()
        self.lock = threading.Lock()

    def expose(self, root: Path, digest: str) -> str:
        with self.lock:
            key = (root, digest)
            host = self.hosts.get(key) or PreviewHost()
            url = host.expose(root, digest)
            self.hosts[key] = host
            self.hosts.move_to_end(key)
            if len(self.hosts) > self.capacity:
                self.hosts.popitem(last=False)[1].close()
            return url

    def close(self):
        with self.lock:
            while self.hosts:
                self.hosts.popitem()[1].close()


@contextlib.contextmanager
def isolated_site(root: Path, digest: str) -> Iterator[str]:
    host = PreviewHost()
    try:
        yield host.expose(root, digest)
    finally:
        host.close()
