"""Loopback-only OpenAI-compatible HTTP boundary for API, Worker and browser tests."""

import base64
import io
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from uuid import uuid4

from PIL import Image

from tests.test_gateway import sse

FIRST = "isolated-llm-secret-8123"
SECOND = "isolated-alt-secret-7531"
IMAGE = "isolated-paint-secret-2468"


def png():
    fp = io.BytesIO()
    Image.new("RGB", (48, 48), "#654add").save(fp, format="PNG")
    return fp.getvalue()


class Service:
    def __init__(self):
        self.requests = []
        self.base = ""
        self.wait = Event()
        self.accepted = Event()
        self.release = Event()

    def respond(self, path, key, body):
        self.requests.append((path, key, body))
        if "/redirect/" in path:
            return 307, {}, {"Location": self.base + "/leak"}
        if "/error/" in path:
            return 401, {"error": {"message": key}}, {}
        if "/broken/" in path:
            return 200, {"private": key}, {}
        if "/empty/" in path:
            return 200, {"data": []}, {}
        if "/quota/" in path:
            return 429, {"error": {"message": key, "code": "insufficient_quota"}}, {}
        if "/limit/" in path:
            return 429, {"error": {"message": key, "type": "rate_limit_exceeded"}}, {}
        if "/malformed/" in path:
            return 403, {"error": {"code": [key], "type": key}}, {}
        if "/oversized/" in path:
            return 400, {"error": {"message": key * 1200, "code": "invalid_api_key"}}, {}
        if "/absent/" in path:
            return 404, {"error": {"message": key, "code": "model_not_found"}}, {}
        if "/slow/" in path:
            self.release.wait(3)
        if not key or path.endswith("/leak"):
            return 403, {"error": {"message": "private error"}}, {}
        if path.endswith("/models"):
            return (
                200,
                {
                    "data": [
                        {"id": "text-alpha"},
                        {"id": "vision-beta"},
                        {"id": "paint-one"},
                        {"id": "text-alpha"},
                        {"id": key},
                        {"id": " "},
                    ]
                },
                {},
            )
        if path.endswith("/chat/completions"):
            if self.wait.is_set():
                self.accepted.set()
                self.release.wait(30)
            if not body.get("stream"):
                return 400, {}, {}
            answer = "OK"
            last = body["messages"][-1]["content"]
            if isinstance(last, list):
                data = base64.b64decode(last[-1]["image_url"]["url"].split(",")[1])
                with Image.open(io.BytesIO(data)) as image:
                    rgb = image.getpixel((0, 0))
                    answer = ("red", "green", "blue")[rgb.index(max(rgb))]
                if "/blind/" in path:
                    answer = "not supported"
            content = sse([{"content": answer}], message_id="chat-" + uuid4().hex).content
            return 200, content, {"Content-Type": "text/event-stream"}
        if path.endswith("/images/generations"):
            result = base64.b64encode(png()).decode()
            return 200, {"data": [{"b64_json": result}]}, {"x-request-id": uuid4().hex}
        if "/receipts/" in path:
            return 202, {}, {}
        return 404, {}, {}


@contextmanager
def provider_server():
    service = Service()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            size = int(self.headers.get("content-length", "0"))
            body = json.loads(self.rfile.read(size)) if size else {}
            key = self.headers.get("authorization", "").removeprefix("Bearer ")
            status, result, headers = service.respond(self.path, key, body)
            data = result if isinstance(result, bytes) else json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            for name, value in {"Content-Type": "application/json", **headers}.items():
                self.send_header(name, value)
            try:
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        service.base = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield service
        finally:
            service.release.set()
            server.shutdown()
            thread.join(5)
