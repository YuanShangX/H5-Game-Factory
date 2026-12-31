"""Optional HTTPX transport for hosts that require the operating system TLS stack."""

import asyncio
import contextlib
import json
import os
import shutil
import socket
import ssl
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.request import getproxies, proxy_bypass

import httpx2 as httpx

from app.config import local_provider


def safe_provider_code(value: object) -> str | None:
    """Allow only known diagnostic categories. Upstream messages may echo credentials."""
    if isinstance(value, str) and value in {
        "invalid_api_key",
        "model_not_found",
        "insufficient_quota",
        "rate_limit_exceeded",
        "unsupported_parameter",
        "invalid_model",
    }:
        return value
    return None


async def response_code(response: httpx.Response) -> str | None:
    """Read only a small error envelope. Failure must preserve the known HTTP status."""
    if not 400 <= response.status_code < 500:
        return None
    try:
        async with asyncio.timeout(0.75):
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                if len(raw) + len(chunk) > 16384:
                    return None
                raw.extend(chunk)
            body = json.loads(raw)
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict):
                return safe_provider_code(error.get("code")) or safe_provider_code(
                    error.get("type")
                )
    except (OSError, ValueError, RecursionError, httpx.HTTPError):
        pass
    return None


class RequestNotSent(httpx.ConnectError):
    """The transport failed before sending any HTTP request to the provider."""

    def __init__(self, reason: str):
        super().__init__("connection not established")
        self.reason = reason


def network_cause(exc: BaseException) -> str:
    """Reduce transport and SDK failures to safe categories, without including URL or headers."""
    for _ in range(10):
        if isinstance(exc, RequestNotSent):
            return exc.reason
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return "timeout"
        if isinstance(exc, ssl.SSLError):
            return "tls"
        if isinstance(exc, socket.gaierror):
            return "dns"
        if isinstance(exc, httpx.ProxyError):
            return "proxy"
        if isinstance(exc, httpx.ConnectError) and "CERTIFICATE_VERIFY_FAILED" in str(exc):
            return "tls"
        cause = exc.__cause__ or exc.__context__
        if not cause:
            break
        exc = cause
    return "connection"


def connection_failure(status: int) -> httpx.TransportError:
    # Only DNS, TCP setup or certificate verification before the first status line.
    # A reset, partial body or timeout gives no evidence about provider acceptance.
    if status in {5, 6, 7, 60}:
        return RequestNotSent({5: "proxy", 6: "dns", 7: "connection", 60: "tls"}[status])
    if status == 28:
        return httpx.ReadTimeout("provider timeout")
    return httpx.ConnectError("system transport failed")


class _Body(httpx.AsyncByteStream):
    def __init__(self, process: asyncio.subprocess.Process):
        self.process = process

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while block := await self.process.stdout.read(65536):
            yield block
        status = await self.process.wait()
        if status == 28:
            raise httpx.ReadTimeout("provider timeout")
        if status:
            raise httpx.ReadError("provider connection closed")

    async def aclose(self) -> None:
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()
            await self.process.communicate()


class SystemTransport(httpx.AsyncBaseTransport):
    """Stream a JSON request through curl. Keep credentials and payload off the command line."""

    def __init__(self, timeout: float):
        self.timeout = timeout

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET" and (
            request.method != "POST"
            or request.headers.get("content-type", "").split(";")[0] != "application/json"
        ):
            raise httpx.UnsupportedProtocol("only GET and JSON POST are supported")
        binary = (
            str(Path(os.environ["SYSTEMROOT"]) / "System32/curl.exe")
            if os.name == "nt"
            else shutil.which("curl")
        )
        if not binary or not Path(binary).is_file():
            raise RequestNotSent("curl")
        config = [("url", str(request.url))]
        # A machine-wide proxy can intercept even a loopback URL on Windows.
        if local_provider(str(request.url)):
            config.append(("noproxy", "*"))
        elif (proxy := getproxies().get(request.url.scheme)) and not proxy_bypass(request.url.host):
            config.append(("proxy", proxy))
        for name in (
            "authorization",
            "content-type",
            "accept",
            "idempotency-key",
            "x-client-request-id",
        ):
            if name in request.headers:
                config.append(("header", f"{name}: {request.headers[name]}"))
        payload = (await request.aread()).decode("utf-8")
        if request.method == "POST":
            if not payload.startswith("{") or len(payload.encode()) > 8_000_000:
                raise httpx.LocalProtocolError("invalid JSON request or too large")
            config.append(("data-binary", payload))
        body = "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in config).encode()
        process = await asyncio.create_subprocess_exec(
            binary,
            "-q",
            "--silent",
            "--globoff",
            "--no-buffer",
            "--include",
            "--suppress-connect-headers",
            "--max-time",
            str(self.timeout),
            "--header",
            "Expect:",
            "--config",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        stream = _Body(process)
        try:
            process.stdin.write(body)
            await process.stdin.drain()
            process.stdin.close()
            while True:
                status_line = await process.stdout.readline()
                if not status_line.startswith(b"HTTP/"):
                    raise connection_failure(await process.wait())
                status = int(status_line.split()[1])
                headers = []
                while line := (await process.stdout.readline()).strip():
                    name, value = line.split(b":", 1)
                    if name.lower() in (
                        b"content-type",
                        b"x-request-id",
                        b"retry-after",
                        b"content-encoding",
                    ):
                        headers.append((name, value.strip()))
                if status >= 200:
                    break
            return httpx.Response(status, headers=headers, stream=stream, request=request)
        except BaseException:
            await stream.aclose()
            raise
