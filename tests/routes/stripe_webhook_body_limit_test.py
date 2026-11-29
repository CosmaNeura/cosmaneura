"""Stripe webhook ingress must cap the body before signature verification.

These tests fail while ``stripe_webhook`` buffers the request with
``Request.body()`` and pass once that handler rejects oversized bodies with
the same bounded reader Zoom and Recall already use. The signature check
stays after the size check, and it has to cover the same bytes that are
parsed and enqueued.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
import uvicorn
from fastapi import status
from starlette.types import Message, Scope

from app.routes import webhooks
from app.routes.middleware import allowed_hosts
from app.server import api_app

STRIPE_WEBHOOK_PATH = "/external/v1/webhooks/stripe"
CHUNK = 32 * 1024
PLACEHOLDER_SIGNATURE = "t=1700000000,v1=placeholder"
ACCEPTED_EVENT = b'{"id":"evt_test","type":"customer.subscription.updated"}'


def _host() -> str:
    return allowed_hosts()[0]


def _header_block(
    *pairs: tuple[str, str],
) -> list[tuple[bytes, bytes]]:
    headers = [
        (b"host", _host().encode("ascii")),
        (b"content-type", b"application/json"),
    ]
    headers.extend(
        (name.encode("ascii"), value.encode("ascii")) for name, value in pairs
    )
    return headers


def _oversized_stream() -> tuple[list[tuple[bytes, bool]], int]:
    """Exactly one byte past the cap, then more bytes a bounded reader must not pull."""

    parts: list[tuple[bytes, bool]] = []
    stored = 0
    piece = b"x" * CHUNK
    while stored + CHUNK <= webhooks.MAX_WEBHOOK_BODY_BYTES:
        parts.append((piece, True))
        stored += CHUNK
    assert stored == webhooks.MAX_WEBHOOK_BODY_BYTES
    parts.append((b"y", True))
    extra = b"z" * CHUNK
    for _ in range(4):
        parts.append((extra, True))
    parts[-1] = (parts[-1][0], False)
    offered = sum(len(body) for body, _more in parts)
    return parts, offered


async def _post(
    parts: list[tuple[bytes, bool]],
    headers: list[tuple[bytes, bytes]],
) -> tuple[int, bytes, int]:
    """Run the mounted app and count request bytes pulled before the response."""

    pulled = 0
    index = 0

    async def receive() -> Message:
        nonlocal pulled, index
        if index >= len(parts):
            return {"type": "http.request", "body": b"", "more_body": False}
        body, more_body = parts[index]
        index += 1
        pulled += len(body)
        return {"type": "http.request", "body": body, "more_body": more_body}

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": STRIPE_WEBHOOK_PATH,
        "raw_path": STRIPE_WEBHOOK_PATH.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": ("203.0.113.5", 4430),
        "server": (_host(), 443),
        "state": {},
    }
    status_code = 0
    response = bytearray()

    async def send(message: Message) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
        elif message["type"] == "http.response.body":
            response.extend(message.get("body", b""))

    await api_app(scope, receive, send)
    return status_code, bytes(response), pulled


class _Calls:
    def __init__(self) -> None:
        self.order: list[str] = []
        self.payload: bytes | None = None
        self.signature: str | None = None
        self.event: dict[str, Any] | None = None

    def install(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        configured: bool,
        accept: Callable[[bytes], bool] | None = None,
    ) -> None:
        monkeypatch.setattr(
            webhooks.stripe_config,
            "stripe_webhook_configured",
            lambda: configured,
        )

        def verify(
            payload: bytes, signature_header: str | None, **_kwargs: Any
        ) -> bool:
            self.order.append("verify")
            self.payload = payload
            self.signature = signature_header
            return bool(accept and accept(payload))

        def enqueue(event: dict[str, Any]) -> tuple[None, bool]:
            self.order.append("enqueue")
            self.event = event
            return None, False

        monkeypatch.setattr(webhooks.stripe_billing, "verify_webhook_signature", verify)
        monkeypatch.setattr(webhooks.stripe_billing, "enqueue_stripe_event", enqueue)


def _assert_too_large(
    status_code: int, response: bytes, pulled: int, offered: int
) -> None:
    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert json.loads(response) == {"status": "payload too large"}
    assert pulled <= webhooks.MAX_WEBHOOK_BODY_BYTES + 1
    assert pulled < offered


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    recorded = _Calls()
    recorded.install(monkeypatch, configured=True)
    return recorded


def test_stripe_webhook_rejects_oversized_content_length_before_buffering(
    calls: _Calls,
) -> None:
    offered = webhooks.MAX_WEBHOOK_BODY_BYTES + 1
    parts = [(b"x" * offered, False)]
    status_code, response, pulled = asyncio.run(
        _post(
            parts,
            _header_block(
                ("content-length", str(offered)),
                ("stripe-signature", PLACEHOLDER_SIGNATURE),
            ),
        )
    )
    _assert_too_large(status_code, response, pulled, offered)
    assert pulled == 0
    assert calls.order == []


def test_stripe_webhook_rejects_chunked_body_before_reading_the_rest(
    calls: _Calls,
) -> None:
    parts, offered = _oversized_stream()
    status_code, response, pulled = asyncio.run(
        _post(parts, _header_block(("stripe-signature", PLACEHOLDER_SIGNATURE)))
    )
    _assert_too_large(status_code, response, pulled, offered)
    assert pulled == webhooks.MAX_WEBHOOK_BODY_BYTES + 1
    assert calls.order == []


def test_stripe_webhook_rechecks_the_stream_after_a_small_content_length(
    calls: _Calls,
) -> None:
    """A declared length under the cap must not authorize a larger stream."""

    parts, offered = _oversized_stream()
    status_code, response, pulled = asyncio.run(
        _post(
            parts,
            _header_block(
                ("content-length", "8"),
                ("stripe-signature", PLACEHOLDER_SIGNATURE),
            ),
        )
    )
    _assert_too_large(status_code, response, pulled, offered)
    assert pulled == webhooks.MAX_WEBHOOK_BODY_BYTES + 1
    assert calls.order == []


@pytest.mark.parametrize("declared", ["nope", "-1", ""])
def test_stripe_webhook_rejects_invalid_content_length_before_buffering(
    calls: _Calls, declared: str
) -> None:
    parts, offered = _oversized_stream()
    status_code, response, pulled = asyncio.run(
        _post(
            parts,
            _header_block(
                ("content-length", declared),
                ("stripe-signature", PLACEHOLDER_SIGNATURE),
            ),
        )
    )
    assert status_code == status.HTTP_400_BAD_REQUEST
    assert json.loads(response) == {"status": "invalid request"}
    assert pulled == 0
    assert calls.order == []


def test_stripe_webhook_checks_the_same_bytes_it_enqueues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _Calls()
    recorded.install(
        monkeypatch,
        configured=True,
        accept=lambda payload: payload == ACCEPTED_EVENT,
    )
    status_code, response, pulled = asyncio.run(
        _post(
            [(ACCEPTED_EVENT, False)],
            _header_block(("stripe-signature", PLACEHOLDER_SIGNATURE)),
        )
    )
    assert status_code == status.HTTP_200_OK
    assert json.loads(response)["status"] == "ok"
    assert recorded.order == ["verify", "enqueue"]
    assert recorded.payload == ACCEPTED_EVENT
    assert recorded.signature == PLACEHOLDER_SIGNATURE
    assert recorded.event == json.loads(ACCEPTED_EVENT)
    assert pulled == len(ACCEPTED_EVENT)


def test_stripe_webhook_sends_an_exact_cap_body_to_signature_verification(
    calls: _Calls,
) -> None:
    body = b"x" * webhooks.MAX_WEBHOOK_BODY_BYTES
    status_code, response, pulled = asyncio.run(
        _post(
            [(body, False)],
            _header_block(
                ("content-length", str(len(body))),
                ("stripe-signature", PLACEHOLDER_SIGNATURE),
            ),
        )
    )
    assert status_code == status.HTTP_401_UNAUTHORIZED
    assert json.loads(response) == {"status": "invalid signature"}
    assert calls.order == ["verify"]
    assert calls.payload == body
    assert calls.signature == PLACEHOLDER_SIGNATURE
    assert pulled == len(body)


def test_stripe_webhook_unconfigured_still_rejects_oversized_before_buffering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _Calls()
    recorded.install(monkeypatch, configured=False)
    small_status, small_body, _pulled = asyncio.run(
        _post([(b"{}", False)], _header_block())
    )
    assert small_status == status.HTTP_503_SERVICE_UNAVAILABLE
    assert json.loads(small_body) == {"status": "billing webhook not configured"}
    assert recorded.order == []

    parts, offered = _oversized_stream()
    status_code, response, pulled = asyncio.run(_post(parts, _header_block()))
    _assert_too_large(status_code, response, pulled, offered)
    assert recorded.order == []


@asynccontextmanager
async def _httptools_server() -> AsyncIterator[int]:
    """Serve ``api_app`` the way ``main.py`` does: uvicorn with httptools."""

    config = uvicorn.Config(
        api_app,
        host="127.0.0.1",
        port=0,
        log_config=None,
        access_log=False,
        lifespan="off",
        http="httptools",
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        else:
            raise RuntimeError("uvicorn did not start")
        sockets = server.servers[0].sockets
        assert sockets is not None
        yield int(sockets[0].getsockname()[1])
    finally:
        server.should_exit = True
        await task


async def _read_status_line(port: int, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(request)
        await writer.drain()
        try:
            return await asyncio.wait_for(reader.readline(), timeout=2)
        except TimeoutError:
            return b""
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except ConnectionError:
            pass


def _request_head(*header_lines: str) -> bytes:
    lines = [
        f"POST {STRIPE_WEBHOOK_PATH} HTTP/1.1",
        f"Host: {_host()}",
        "Content-Type: application/json",
        *header_lines,
        "",
        "",
    ]
    return ("\r\n".join(lines)).encode("ascii")


async def test_httptools_rejects_chunked_body_before_the_client_finishes() -> None:
    chunk = b"x" * CHUNK
    framing = f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
    # One full cap, then one more chunk, and no terminating zero chunk.
    repeats = (webhooks.MAX_WEBHOOK_BODY_BYTES // CHUNK) + 1
    request = _request_head("Transfer-Encoding: chunked") + framing * repeats
    async with _httptools_server() as port:
        line = await _read_status_line(port, request)
    assert line.startswith(b"HTTP/1.1 413 ")


async def test_httptools_rejects_declared_oversized_body_before_any_body_byte() -> None:
    declared = webhooks.MAX_WEBHOOK_BODY_BYTES + (1024 * 1024)
    request = _request_head(f"Content-Length: {declared}")
    async with _httptools_server() as port:
        line = await _read_status_line(port, request)
    assert line.startswith(b"HTTP/1.1 413 ")
