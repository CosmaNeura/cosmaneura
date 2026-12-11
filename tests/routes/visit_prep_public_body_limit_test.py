"""Public visit-prep bodies must be bounded before they are parsed.

These tests fail while confirm, response, create, and question-set publish
load the request body before they decide the caller is allowed to send one.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import pytest
from decouple import config
from fastapi import status
from pydantic import ValidationError

from app.configuration.visit_prep import VisitPrepSettings
from app.routes.visit_prep_core import ResponseBody
from app.server import api_app

# A 2000-character answer and its JSON envelope fit. Anything larger is refused
# before JSON parsing.
MAX_PUBLIC_VISIT_PREP_BODY_BYTES = 8 * 1024
_CHUNK = 1024
_OVERSIZED = 64 * 1024
# Shape placeholder only. It is not a credential issued by the application.
_SHAPE_ONLY_BEARER = "vp1_" + ("a" * 43)
_PUBLIC_POSTS = (
    "/external/v1/visit-prep/confirm",
    "/external/v1/visit-prep/responses",
)
_PROVIDER_POSTS = (
    "/internal/v1/visit-prep/preps",
    "/internal/v1/visit-prep/question-sets/visit_prep_question_set_01hzzzzzzzzzzzzzzzzzzzzzzz/versions",
)
_TINY_JSON = b'{"first_name":"A","role":"patient"}'
_ANSWER_LIMIT = 2000


def _host() -> bytes:
    return urlparse(config("VITE_PYTHON_URL", cast=str)).netloc.encode("ascii")


def _flags(*, enabled: bool) -> VisitPrepSettings:
    return VisitPrepSettings(
        enabled=enabled,
        public_api_enabled=enabled,
        require_synthetic_recipients=True,
    )


def _install_flags(monkeypatch: pytest.MonkeyPatch, *, enabled: bool) -> None:
    settings = _flags(enabled=enabled)
    for module in (
        "app.configuration.visit_prep",
        "app.routes.visit_prep_core",
        "app.services.visit_prep_journey",
        "app.services.visit_prep_access",
    ):
        monkeypatch.setattr(f"{module}.VISIT_PREP_SETTINGS", settings, raising=False)


def _install_existing_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the token lookup succeed without storing a credential."""

    class _ExistingCredential:
        credential_revoked_at = None
        credential_expires_at = datetime.now(UTC) + timedelta(days=1)

    def _found(*_args, **_kwargs):
        return _ExistingCredential()

    monkeypatch.setattr("app.services.visit_prep_journey.VisitPrep.get", _found)
    monkeypatch.setattr("app.models.visit_prep.VisitPrep.get", _found)


async def _post(
    path: str,
    body: bytes,
    *,
    bearer: str | None,
    declare_length: bool,
    extra_headers: tuple[tuple[bytes, bytes], ...] = (),
) -> tuple[int, int, bytes]:
    delivered = 0
    pieces = [body[index : index + _CHUNK] for index in range(0, len(body), _CHUNK)]
    if not pieces:
        pieces = [b""]
    index = 0

    async def receive():
        nonlocal delivered, index
        if index >= len(pieces):
            return {"type": "http.request", "body": b"", "more_body": False}
        piece = pieces[index]
        index += 1
        delivered += len(piece)
        return {
            "type": "http.request",
            "body": piece,
            "more_body": index < len(pieces),
        }

    status_code: int | None = None
    payload = bytearray()

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            payload.extend(message.get("body") or b"")

    headers = [
        (b"host", _host()),
        (b"content-type", b"application/json"),
        *extra_headers,
    ]
    if bearer is not None:
        headers.append((b"authorization", f"Bearer {bearer}".encode()))
    if declare_length:
        headers.append((b"content-length", str(len(body)).encode("ascii")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": ("203.0.113.8", 443),
        "server": (_host().decode("ascii"), 443),
    }
    await api_app(scope, receive, send)
    assert status_code is not None
    return status_code, delivered, bytes(payload)


def _oversized_body() -> bytes:
    return b'{"answer":"' + (b"A" * _OVERSIZED) + b'"}'


@pytest.mark.parametrize("path", _PUBLIC_POSTS)
async def test_public_denial_reads_no_body_when_flags_are_off(
    path: str, monkeypatch: pytest.MonkeyPatch
):
    _install_flags(monkeypatch, enabled=False)
    status_code, delivered, _payload = await _post(
        path,
        _TINY_JSON,
        bearer=_SHAPE_ONLY_BEARER,
        declare_length=True,
    )
    assert delivered == 0
    assert status_code == status.HTTP_404_NOT_FOUND

    status_code, delivered, _payload = await _post(
        path,
        _oversized_body(),
        bearer=_SHAPE_ONLY_BEARER,
        declare_length=True,
    )
    assert delivered == 0
    assert status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("path", _PUBLIC_POSTS)
async def test_unknown_token_is_rejected_before_the_body_is_read(
    path: str, monkeypatch: pytest.MonkeyPatch
):
    _install_flags(monkeypatch, enabled=True)
    status_code, delivered, _payload = await _post(
        path,
        _oversized_body(),
        bearer=_SHAPE_ONLY_BEARER,
        declare_length=False,
    )
    assert delivered == 0
    assert status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("path", _PUBLIC_POSTS)
async def test_existing_token_rejects_declared_oversize_before_reading(
    path: str, monkeypatch: pytest.MonkeyPatch
):
    _install_flags(monkeypatch, enabled=True)
    _install_existing_token(monkeypatch)
    status_code, delivered, _payload = await _post(
        path,
        _oversized_body(),
        bearer=_SHAPE_ONLY_BEARER,
        declare_length=True,
    )
    assert delivered == 0
    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE


@pytest.mark.parametrize("path", _PUBLIC_POSTS)
async def test_existing_token_stops_a_chunked_body_at_the_cap(
    path: str, monkeypatch: pytest.MonkeyPatch
):
    _install_flags(monkeypatch, enabled=True)
    _install_existing_token(monkeypatch)
    body = _oversized_body()
    status_code, delivered, _payload = await _post(
        path,
        body,
        bearer=_SHAPE_ONLY_BEARER,
        declare_length=False,
    )
    assert delivered < len(body)
    assert delivered <= MAX_PUBLIC_VISIT_PREP_BODY_BYTES + _CHUNK
    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE


def test_response_model_rejects_an_answer_past_the_service_limit():
    accepted = ResponseBody(
        question_key="reason",
        response_kind="answered",
        answer="a" * _ANSWER_LIMIT,
    )
    assert accepted.answer == "a" * _ANSWER_LIMIT
    with pytest.raises(ValidationError):
        ResponseBody(
            question_key="reason",
            response_kind="answered",
            answer="a" * (_ANSWER_LIMIT + 1),
        )


@pytest.mark.parametrize("path", ("/external/v1/visit-prep/responses",))
async def test_overlong_answer_fails_request_validation(
    path: str, monkeypatch: pytest.MonkeyPatch
):
    _install_flags(monkeypatch, enabled=True)
    _install_existing_token(monkeypatch)
    answer = "a" * (_ANSWER_LIMIT + 1)
    body = (
        b'{"question_key":"reason","response_kind":"answered","answer":"'
        + answer.encode("ascii")
        + b'"}'
    )
    assert len(body) <= MAX_PUBLIC_VISIT_PREP_BODY_BYTES
    status_code, _delivered, payload = await _post(
        path,
        body,
        bearer=_SHAPE_ONLY_BEARER,
        declare_length=True,
        extra_headers=((b"idempotency-key", b"00000000-0000-4000-8000-000000000001"),),
    )
    assert status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    detail = json.loads(payload)["detail"]
    assert isinstance(detail, list)
    assert any(
        isinstance(item, dict) and item.get("loc", [None])[-1] == "answer"
        for item in detail
    )


@pytest.mark.parametrize("path", _PROVIDER_POSTS)
async def test_provider_posts_reject_anonymous_callers_before_reading_body(
    path: str,
):
    status_code, delivered, _payload = await _post(
        path,
        _TINY_JSON,
        bearer=None,
        declare_length=True,
    )
    assert delivered == 0
    assert status_code == status.HTTP_401_UNAUTHORIZED

    status_code, delivered, _payload = await _post(
        path,
        _oversized_body(),
        bearer=None,
        declare_length=False,
    )
    assert delivered == 0
    assert status_code == status.HTTP_401_UNAUTHORIZED
