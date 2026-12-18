"""Bounds for patient names stored by external intake and visit-audio registration.

These tests are the spec for the missing limit. They fail while a caller can
store an unbounded patient name, or while the external intake route reads an
oversized body before refusing it.
"""

import json
from types import SimpleNamespace

import pytest
from fastapi import status
from starlette.requests import Request
from starlette.requests import json as starlette_json

from app.server import api_app

from app.models.appointment import Appointment
from app.models.patient import Patient

from tests.factories import AppointmentRequestFactory, DoctorFactory
from tests.routes.conftest import INACTIVE_VIEW_AS_BINDING, VIEW_AS_BINDING_HEADER
from tests.routes.utils import provision_practice_in_force

# Same ceiling as provider-entered patient names (companion_record_contract.Label).
PATIENT_NAME_MAX_LENGTH = 200
# Same ceiling as other external ingress (app.routes.webhooks.MAX_WEBHOOK_BODY_BYTES).
EXTERNAL_INTAKE_MAX_BODY_BYTES = 256 * 1024
STREAM_CHUNK_BYTES = 8 * 1024


@pytest.fixture(autouse=True)
def _do_not_queue_intake_questions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.commands.intake.create.queue_question_generation",
        lambda *_args, **_kwargs: None,
    )


def _clinician(payload: dict):
    user = DoctorFactory.build(email=payload["doctor_email"])
    user.generate_api_key()
    user.save()
    provision_practice_in_force(user)
    return user


def _auth(user) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {user.api_key}",
        VIEW_AS_BINDING_HEADER: INACTIVE_VIEW_AS_BINDING,
    }


def _reloaded_patient_names(name: str) -> list[str]:
    stored = list(Patient.where(Patient.name == name).all())
    reloaded: list[str] = []
    for row in stored:
        fresh = Patient.get(row.id)
        assert fresh is not None
        reloaded.append(fresh.name)
        for appointment in Appointment.where(Appointment.patient_id == row.id).all():
            reloaded.append(appointment.patient_name)
    return reloaded


def _post_intake(client, user, payload: dict):
    return client.post(
        api_app.url_path_for("create_intake"),
        headers=_auth(user),
        json=payload,
    )


def test_external_intake_stores_a_patient_name_at_the_shared_maximum(client):
    payload = AppointmentRequestFactory.build_json()
    name = "S" * PATIENT_NAME_MAX_LENGTH
    payload["patient"]["name"] = name
    user = _clinician(payload)

    response = _post_intake(client, user, payload)

    assert response.status_code == status.HTTP_200_OK
    assert _reloaded_patient_names(name) == [name, name]


def test_external_intake_rejects_patient_name_over_the_shared_maximum(client):
    payload = AppointmentRequestFactory.build_json()
    name = "S" * (PATIENT_NAME_MAX_LENGTH + 1)
    payload["patient"]["name"] = name
    raw = json.dumps(payload).encode()
    assert len(raw) < EXTERNAL_INTAKE_MAX_BODY_BYTES
    user = _clinician(payload)

    response = _post_intake(client, user, payload)

    assert _reloaded_patient_names(name) == []
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert any(
        tuple(err.get("loc", ())) == ("body", "patient", "name")
        for err in response.json()["detail"]
    )


def test_external_intake_does_not_store_a_patient_name_larger_than_the_body_cap(
    client,
):
    payload = AppointmentRequestFactory.build_json()
    name = "S" * 200_000
    payload["patient"]["name"] = name
    raw = json.dumps(payload).encode()
    assert (
        PATIENT_NAME_MAX_LENGTH < len(name) < len(raw) < EXTERNAL_INTAKE_MAX_BODY_BYTES
    )
    user = _clinician(payload)

    response = _post_intake(client, user, payload)

    assert [len(value) for value in _reloaded_patient_names(name)] == []
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def _oversized_intake_body() -> tuple[dict, bytes]:
    payload = AppointmentRequestFactory.build_json()
    payload["patient"]["name"] = "Synthetic Patient"
    payload["intake_json"] = {"pad": ""}
    raw = json.dumps(payload).encode()
    # Two chunks past the cap, so a reader that consumes the whole stream is
    # distinguishable from one that stops on the first overflowing chunk.
    pad = EXTERNAL_INTAKE_MAX_BODY_BYTES + (2 * STREAM_CHUNK_BYTES) + 1 - len(raw)
    payload["intake_json"] = {"pad": "A" * pad}
    raw = json.dumps(payload).encode()
    assert len(raw) > EXTERNAL_INTAKE_MAX_BODY_BYTES + (2 * STREAM_CHUNK_BYTES)
    return payload, raw


def test_external_intake_rejects_declared_oversized_body_before_reading(
    client, monkeypatch: pytest.MonkeyPatch
):
    payload, raw = _oversized_intake_body()
    user = _clinician(payload)
    reads = {"count": 0}
    original = Request.body

    async def counting_body(self):
        reads["count"] += 1
        return await original(self)

    monkeypatch.setattr(Request, "body", counting_body)

    response = client.post(
        api_app.url_path_for("create_intake"),
        headers=_auth(user) | {"content-type": "application/json"},
        content=raw,
    )

    assert reads["count"] == 0
    assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert _reloaded_patient_names("Synthetic Patient") == []


def test_unauthenticated_oversized_intake_body_is_rejected_before_reading(
    client, monkeypatch: pytest.MonkeyPatch
):
    _payload, raw = _oversized_intake_body()
    reads = {"count": 0}
    original = Request.body

    async def counting_body(self):
        reads["count"] += 1
        return await original(self)

    monkeypatch.setattr(Request, "body", counting_body)

    response = client.post(
        api_app.url_path_for("create_intake"),
        headers={
            VIEW_AS_BINDING_HEADER: INACTIVE_VIEW_AS_BINDING,
            "content-type": "application/json",
        },
        content=raw,
    )

    assert reads["count"] == 0
    assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE


async def _post_streamed_intake(
    client, user, raw: bytes, *, content_length: int | None
):
    delivered = {"count": 0}
    chunks = [
        raw[index : index + STREAM_CHUNK_BYTES]
        for index in range(0, len(raw), STREAM_CHUNK_BYTES)
    ]
    parses = {"count": 0}
    original_loads = starlette_json.loads

    def counting_loads(*args, **kwargs):
        parses["count"] += 1
        return original_loads(*args, **kwargs)

    starlette_json.loads = counting_loads
    messages: list[dict] = []

    async def receive():
        if not chunks:
            return {"type": "http.request", "body": b"", "more_body": False}
        chunk = chunks.pop(0)
        delivered["count"] += len(chunk)
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": bool(chunks),
        }

    async def send(message):
        messages.append(message)

    headers = [
        (b"host", str(client.base_url.host).encode()),
        (b"content-type", b"application/json"),
        (
            VIEW_AS_BINDING_HEADER.lower().encode(),
            INACTIVE_VIEW_AS_BINDING.encode(),
        ),
        (b"authorization", f"Bearer {user.api_key}".encode()),
    ]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": client.base_url.scheme,
        "path": api_app.url_path_for("create_intake"),
        "raw_path": api_app.url_path_for("create_intake").encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "server": ("test", 443),
        "client": ("synthetic", 1),
    }
    try:
        await client.app(scope, receive, send)
    finally:
        starlette_json.loads = original_loads

    status_code = next(
        message["status"]
        for message in messages
        if message["type"] == "http.response.start"
    )
    return status_code, delivered["count"], parses["count"]


async def test_external_intake_stops_reading_a_chunked_body_over_the_cap(client):
    payload, raw = _oversized_intake_body()
    user = _clinician(payload)

    status_code, delivered, parses = await _post_streamed_intake(
        client, user, raw, content_length=None
    )

    assert delivered <= EXTERNAL_INTAKE_MAX_BODY_BYTES + STREAM_CHUNK_BYTES
    assert parses == 0
    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert _reloaded_patient_names("Synthetic Patient") == []


async def test_external_intake_does_not_trust_a_short_content_length(client):
    payload, raw = _oversized_intake_body()
    user = _clinician(payload)

    status_code, delivered, parses = await _post_streamed_intake(
        client, user, raw, content_length=len(b"{}")
    )

    assert delivered <= EXTERNAL_INTAKE_MAX_BODY_BYTES + STREAM_CHUNK_BYTES
    assert parses == 0
    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert _reloaded_patient_names("Synthetic Patient") == []


def test_visit_audio_registration_rejects_patient_name_over_the_shared_maximum(
    authenticated_client, monkeypatch: pytest.MonkeyPatch
):
    consumed = {"count": 0}

    def consume_upload(*_args, **_kwargs):
        consumed["count"] += 1
        return SimpleNamespace(blob_key="synthetic-unbounded.wav", claim_token="claim")

    monkeypatch.setattr(
        "app.routes.internal.app.commands.uploads.sas.consume_upload",
        consume_upload,
    )
    monkeypatch.setattr(
        "app.routes.internal.app.commands.uploads.sas.complete_upload",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr("app.jobs.transcribe.queue", lambda *_args, **_kwargs: None)

    name = "S" * (PATIENT_NAME_MAX_LENGTH + 1)
    response = authenticated_client.post(
        api_app.url_path_for("upload_visit_audio_file"),
        json={
            "registration_token": "A" * 43,
            "appointment_date": "2026-09-25T00:00:00",
            "patient_name": name,
            "date_of_birth": "2000-01-01T00:00:00",
        },
    )

    assert [len(value) for value in _reloaded_patient_names(name)] == []
    assert consumed["count"] == 0
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert any(
        tuple(err.get("loc", ())) == ("body", "patient_name")
        for err in response.json()["detail"]
    )
