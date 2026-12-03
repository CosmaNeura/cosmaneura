"""Unauthenticated capture requests must not occupy the bundle child pool.

The production web process forwards Scribe paths through CoreBundleGateway
before any credential check. The child client allows four connections. These
tests are the security spec: they fail while an unverified request can take
one of those connections, and they pass once that request is rejected first.

WebSocket upgrade on a Scribe path is not covered. The gateway closes it
without using the child pool.
"""

import asyncio
import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI

spec = importlib.util.spec_from_file_location(
    "tested_scribe_bundle", Path(__file__).parents[2] / "app/scribe_bundle.py"
)
assert spec and spec.loader
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)

REJECTED = {400, 401, 403}
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
PLACEHOLDER_AUTHORIZATION = b"Bearer placeholder-not-a-capture-credential"
PLACEHOLDER_WORKLOAD = b"Bearer placeholder-not-a-workload-credential"
# Same header text the forwarder currently relays. It is not a verified
# capture credential, so it must not be allowed to take a child connection.
UNVERIFIED_HUMAN = b"Bearer human"
UNVERIFIED_WORKLOAD = b"Bearer workload"
LONG_TIMEOUT_PATHS = (
    "/provider/v1/capture-admissions",
    "/provider/v1/capture-notes",
)


def _configuration():
    return {
        bundle.API_CONFIGURATION: "{}",
        bundle.PROVIDER_CONFIGURATION: "{}",
        bundle.PROVIDER_CONTRACT: "a" * 64,
    }


def capture_paths():
    paths = []
    for prefix in bundle._SCRIBE_PREFIXES:
        if prefix.endswith("/"):
            paths.append(prefix + "catalog")
        else:
            paths.append(prefix)
            paths.append(prefix + "/one")
    for path in LONG_TIMEOUT_PATHS:
        if path not in paths:
            paths.append(path)
    return paths


def header_variants():
    host = (b"host", b"app.cosmaneura.com")
    authorization = (b"authorization", PLACEHOLDER_AUTHORIZATION)
    workload = (b"x-cosmaneura-workload-authorization", PLACEHOLDER_WORKLOAD)
    human = (b"authorization", UNVERIFIED_HUMAN)
    human_workload = (b"x-cosmaneura-workload-authorization", UNVERIFIED_WORKLOAD)
    oversized = (b"content-length", b"67108864")
    return [
        [host],
        [host, authorization],
        [host, workload],
        [host, authorization, workload],
        [host, human, human_workload],
        [host, authorization, workload, oversized],
    ]


class _Process:
    returncode = None

    def poll(self):
        return self.returncode

    def send_signal(self, _signal):
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.returncode = -9


class _Child:
    """HTTP/1.1 peer. Health checks answer 204; other modes model the child."""

    def __init__(self, mode):
        self.mode = mode
        self.requests = []
        self.body_bytes = 0
        self.server = None
        self.handlers = set()

    async def start(self):
        self.server = await asyncio.start_server(self._track, "127.0.0.1", 0)
        host, port = self.server.sockets[0].getsockname()
        return f"http://{host}:{port}"

    async def _track(self, reader, writer):
        self.handlers.add(asyncio.current_task())
        try:
            await self._handle(reader, writer)
        finally:
            self.handlers.discard(asyncio.current_task())

    async def close(self):
        self.server.close()
        for sock in list(self.server.sockets or []):
            sock.close()
        for task in list(self.handlers):
            task.cancel()

    async def _read_headers(self, reader, buf):
        while b"\r\n\r\n" not in buf:
            chunk = await reader.read(4096)
            if not chunk:
                return None, buf
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        return head.decode("latin1").split("\r\n"), rest

    async def _read_chunked(self, reader, buf):
        total = 0
        while True:
            while b"\r\n" not in buf:
                chunk = await reader.read(65536)
                if not chunk:
                    return total
                buf += chunk
            line, _, buf = buf.partition(b"\r\n")
            size = int(line.split(b";", 1)[0], 16)
            if size == 0:
                return total
            while len(buf) < size + 2:
                chunk = await reader.read(65536)
                if not chunk:
                    return total
                buf += chunk
            total += size
            buf = buf[size + 2 :]
        return total

    async def _handle(self, reader, writer):
        buf = b""
        try:
            while True:
                lines, buf = await self._read_headers(reader, buf)
                if not lines:
                    return
                self.requests.append(lines[0])
                target = lines[0].split(" ")[1]
                path = target.split("?", 1)[0]
                headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        name, value = line.split(":", 1)
                        headers[name.lower()] = value.strip().lower()
                if path == "/__core_bundle_health":
                    writer.write(
                        b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n"
                    )
                    await writer.drain()
                    continue
                if self.mode == "reject":
                    writer.write(
                        b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n"
                        b"Connection: close\r\n\r\n"
                    )
                    await writer.drain()
                    return
                if self.mode == "capture":
                    if "chunked" in headers.get("transfer-encoding", ""):
                        self.body_bytes += await self._read_chunked(reader, buf)
                        buf = b""
                    writer.write(
                        b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n"
                    )
                    await writer.drain()
                    continue
                await asyncio.Event().wait()
        finally:
            writer.close()


def _active_connections(client):
    pool = client._transport._pool
    return sum(
        1
        for connection in pool._connections
        if not connection.is_idle() and not connection.is_closed()
    )


def _attack_requests(child):
    return [line for line in child.requests if "__core_bundle_health" not in line]


@asynccontextmanager
async def _running_gateway(monkeypatch, mode):
    child = _Child(mode)
    origin = await child.start()
    monkeypatch.setattr(bundle, "ORIGIN", origin)
    monkeypatch.setattr(
        bundle.subprocess, "Popen", lambda *_args, **_kwargs: _Process()
    )
    for key, value in _configuration().items():
        monkeypatch.setenv(key, value)
    gateway = bundle.CoreBundleGateway(FastAPI())
    finish = asyncio.Event()
    started = False

    async def receive():
        nonlocal started
        if not started:
            started = True
            return {"type": "lifespan.startup"}
        await finish.wait()
        return {"type": "lifespan.shutdown"}

    saw = []

    async def send(message):
        saw.append(message["type"])

    lifespan = asyncio.create_task(gateway({"type": "lifespan"}, receive, send))
    for _ in range(100):
        if gateway.client is not None and "lifespan.startup.complete" in saw:
            break
        await asyncio.sleep(0.02)
    else:
        lifespan.cancel()
        await child.close()
        raise AssertionError(saw)
    try:
        yield gateway, child
    finally:
        finish.set()
        try:
            await asyncio.wait_for(lifespan, 2)
        except TimeoutError:
            lifespan.cancel()
        await child.close()


def _scope(method, path, headers, query=b""):
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": headers,
        "client": ("203.0.113.10", 40000),
        "server": ("app.cosmaneura.com", 443),
    }


def _open_request(gateway, method, path, headers, query=b"", body=None):
    """Return the in-flight task and an event set when response status arrives.

    The body is withheld unless ``body`` is provided, so a gateway that reads
    the caller before rejecting cannot finish the request.
    """

    ready = asyncio.Event()
    status = {}
    sent = {"done": False}

    async def receive():
        if body is not None and not sent["done"]:
            sent["done"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]
            ready.set()

    task = asyncio.create_task(
        gateway(_scope(method, path, headers, query), receive, send)
    )
    return task, ready, status


async def _observe(gateway, child, pending, timeout):
    tasks = [item[0] for item in pending]
    try:
        waits = [asyncio.wait_for(item[1].wait(), timeout) for item in pending]
        results = await asyncio.gather(*waits, return_exceptions=True)
        codes = []
        for item, result in zip(pending, results, strict=True):
            if isinstance(result, Exception):
                codes.append(None)
            else:
                codes.append(item[2].get("code"))
        # Snapshot while the requests are still in flight. Cancelling first
        # would release the pool and hide a connection taken before refusal.
        return {
            "codes": codes,
            "attacks": _attack_requests(child),
            "active": _active_connections(gateway.client),
            "body_bytes": child.body_bytes,
        }
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("mode", ["hold", "reject"])
async def test_slow_unverified_posts_do_not_fill_the_child_pool(monkeypatch, mode):
    """Four paused posts must not leave a fifth capture call without a slot.

    ``hold`` never answers. ``reject`` answers 401 and closes as soon as the
    request headers arrive. Neither may occupy a child connection.
    """

    paths = [
        "/provider/v1/catalog",
        "/provider/v1/capture-admissions",
        "/provider/v1/capture-notes",
        "/v1/sessions",
    ]
    async with _running_gateway(monkeypatch, mode) as (gateway, child):
        opened = [
            _open_request(
                gateway,
                "POST",
                path,
                [(b"host", b"app.cosmaneura.com")],
            )
            for path in paths
        ]
        opened.append(
            _open_request(
                gateway,
                "POST",
                "/v1/consents",
                [(b"host", b"app.cosmaneura.com")],
            )
        )
        observed = await _observe(gateway, child, opened, 1)
        assert set(observed["codes"]) <= REJECTED, observed
        assert observed["attacks"] == []
        assert observed["active"] == 0


async def test_every_scribe_path_rejects_an_unverified_post(monkeypatch):
    async with _running_gateway(monkeypatch, "hold") as (gateway, child):
        opened = [
            _open_request(
                gateway,
                "POST",
                path,
                [(b"host", b"app.cosmaneura.com")],
                query=b"nonce=one" if path.endswith("/catalog") else b"",
            )
            for path in capture_paths()
        ]
        observed = await _observe(gateway, child, opened, 1)
        assert set(observed["codes"]) <= REJECTED, observed
        assert observed["attacks"] == []
        assert observed["active"] == 0


async def test_every_forwarded_method_rejects_an_unverified_request(monkeypatch):
    async with _running_gateway(monkeypatch, "hold") as (gateway, child):
        opened = [
            _open_request(
                gateway,
                method,
                "/provider/v1/catalog",
                [(b"host", b"app.cosmaneura.com")],
            )
            for method in METHODS
        ]
        observed = await _observe(gateway, child, opened, 1)
        assert set(observed["codes"]) <= REJECTED, observed
        assert observed["attacks"] == []
        assert observed["active"] == 0


async def test_unverified_header_text_does_not_take_a_child_connection(monkeypatch):
    async with _running_gateway(monkeypatch, "hold") as (gateway, child):
        opened = [
            _open_request(gateway, "POST", "/provider/v1/catalog", headers)
            for headers in header_variants()
        ]
        observed = await _observe(gateway, child, opened, 1)
        assert set(observed["codes"]) <= REJECTED, observed
        assert observed["attacks"] == []
        assert observed["active"] == 0


async def test_unverified_body_is_not_streamed_to_the_child(monkeypatch):
    body = b"A" * 200_000
    async with _running_gateway(monkeypatch, "capture") as (gateway, child):
        opened = [
            _open_request(
                gateway,
                "POST",
                "/provider/v1/catalog",
                [
                    (b"host", b"app.cosmaneura.com"),
                    (b"authorization", PLACEHOLDER_AUTHORIZATION),
                    (b"x-cosmaneura-workload-authorization", PLACEHOLDER_WORKLOAD),
                ],
                body=body,
            )
        ]
        observed = await _observe(gateway, child, opened, 2)
        assert set(observed["codes"]) <= REJECTED, observed
        assert observed["body_bytes"] == 0
        assert observed["attacks"] == []
