"""Visit-upload patient names must stay within the person-name bound.

These tests are the spec for the unbounded ``patient_name`` on visit-upload
completion. They fail while a signed-in clinician can submit a name longer
than the patient ``Label`` bound, have it stored, and have later patient and
visit reads load it back. A fix has to refuse that name before the upload
registration is consumed and before an oversized body is fully read.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import get_args
from uuid import uuid4

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient

import app.commands.uploads.sas as upload_sas
import app.jobs.transcribe as transcribe_job
from app.commands.uploads.upload_visit_audio_file import perform
from app.server import api_app
from app.services.companion_record_contract import Label

from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.models.visit_audio_file import VisitAudioFile

from tests.routes.utils import base_server_url, provision_practice_in_force

VIEW_AS_BINDING_HEADER = "X-Cosmaneura-View-As-Binding"
INACTIVE_VIEW_AS_BINDING = "inactive"
# A completion is four short JSON fields. 8 KiB covers a maximum-length
# person name plus the registration token and timestamps, and is the most
# the route may buffer before refusing the rest.
MAX_COMPLETION_BODY_BYTES = 8 * 1024
CHUNK_BYTES = 1024
OVERSIZED_NAME_CHARS = 1_000_000


def _person_name_max() -> int:
    for annotated in get_args(Label)[1:]:
        pieces = [annotated, *getattr(annotated, "metadata", ())]
        for piece in pieces:
            max_length = getattr(piece, "max_length", None)
            if isinstance(max_length, int):
                return max_length
    raise RuntimeError("patient Label has no maximum length")


PERSON_NAME_MAX = _person_name_max()


def _name(length: int) -> str:
    prefix = "Synthetic "
    if length < len(prefix):
        raise ValueError("name length is shorter than the synthetic prefix")
    return prefix + ("N" * (length - len(prefix)))


def _completion_body(patient_name: str) -> dict[str, str]:
    return {
        "registration_token": "A" * 43,
        "appointment_date": "2026-09-25T15:00:00",
        "patient_name": patient_name,
        "date_of_birth": "2000-01-01T00:00:00",
    }


def _completion_bytes(patient_name: str) -> bytes:
    return json.dumps(_completion_body(patient_name), separators=(",", ":")).encode()


class _CountingBody:
    def __init__(self, payload: bytes, chunk_size: int) -> None:
        self.payload = payload
        self.chunk_size = chunk_size
        self.sent = 0

    async def _chunks(self) -> AsyncIterator[bytes]:
        while self.sent < len(self.payload):
            chunk = self.payload[self.sent : self.sent + self.chunk_size]
            self.sent += len(chunk)
            yield chunk

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._chunks()


@pytest.fixture
def upload_actor(monkeypatch: pytest.MonkeyPatch):
    suffix = uuid4().hex
    # The test-only bearer bypass accepts this Clerk id shape and no other.
    clerk_id = f"user_test_{suffix}"
    doctor = Doctor(
        clerk_id=clerk_id,
        email=f"visit-name-{suffix}@example.com",
        biography=None,
    ).save()
    provision_practice_in_force(doctor)
    consumed: list[tuple[object, ...]] = []

    def consume_upload(*args: object, **kwargs: object):
        consumed.append(args)
        return SimpleNamespace(
            blob_key=f"visit_{suffix}.wav",
            claim_token="B" * 43,
        )

    monkeypatch.setattr(upload_sas, "consume_upload", consume_upload)
    monkeypatch.setattr(upload_sas, "complete_upload", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        upload_sas, "release_upload_claim", lambda *_args, **_kwargs: True
    )
    monkeypatch.setattr(transcribe_job, "queue", lambda *_args, **_kwargs: None)
    actor = SimpleNamespace(
        doctor=doctor,
        consumed=consumed,
        headers={
            VIEW_AS_BINDING_HEADER: INACTIVE_VIEW_AS_BINDING,
            "Authorization": f"Bearer test:{clerk_id}",
        },
    )
    yield actor


def _rows_for(doctor: Doctor, patient_name: str) -> tuple[int, int, int]:
    return (
        Patient.where(
            Patient.doctor_id == doctor.id, Patient.name == patient_name
        ).count(),
        Appointment.where(Appointment.doctor_id == doctor.id).count(),
        VisitAudioFile.where(VisitAudioFile.doctor_id == doctor.id).count(),
    )


def test_completion_accepts_a_patient_name_at_the_person_name_bound(upload_actor):
    patient_name = _name(PERSON_NAME_MAX)
    assert len(_completion_bytes(patient_name)) <= MAX_COMPLETION_BODY_BYTES
    from fastapi.testclient import TestClient

    with TestClient(api_app, base_url=base_server_url()) as client:
        client.headers.update(upload_actor.headers)
        response = client.post(
            api_app.url_path_for("upload_visit_audio_file"),
            json=_completion_body(patient_name),
        )
        assert response.status_code == status.HTTP_200_OK
        patients = client.get(api_app.url_path_for("patient_list"))
        notes = client.get(api_app.url_path_for("note_list"))
    assert patients.status_code == status.HTTP_200_OK
    assert notes.status_code == status.HTTP_200_OK
    assert patient_name in patients.text
    assert patient_name in notes.text
    assert _rows_for(upload_actor.doctor, patient_name) == (1, 1, 1)
    assert upload_actor.consumed


def test_completion_refuses_a_patient_name_over_the_person_name_bound(upload_actor):
    patient_name = _name(PERSON_NAME_MAX + 1)
    from fastapi.testclient import TestClient

    with TestClient(api_app, base_url=base_server_url()) as client:
        client.headers.update(upload_actor.headers)
        response = client.post(
            api_app.url_path_for("upload_visit_audio_file"),
            json=_completion_body(patient_name),
        )
        patients = client.get(api_app.url_path_for("patient_list"))
        notes = client.get(api_app.url_path_for("note_list"))
    assert response.status_code in {
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
    }
    assert upload_actor.consumed == []
    assert _rows_for(upload_actor.doctor, patient_name) == (0, 0, 0)
    assert patients.status_code == status.HTTP_200_OK
    assert notes.status_code == status.HTTP_200_OK
    assert patient_name not in patients.text
    assert patient_name not in notes.text


@pytest.mark.asyncio
async def test_completion_stops_reading_a_declared_oversized_body(upload_actor):
    payload = _completion_bytes(_name(OVERSIZED_NAME_CHARS))
    body = _CountingBody(payload, CHUNK_BYTES)
    headers = {
        **upload_actor.headers,
        "content-type": "application/json",
        "content-length": str(len(payload)),
    }
    async with AsyncClient(
        transport=ASGITransport(app=api_app),
        base_url=base_server_url(),
    ) as client:
        response = await client.post(
            api_app.url_path_for("upload_visit_audio_file"),
            content=body,
            headers=headers,
        )
    assert response.status_code in {
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
    }
    assert body.sent <= MAX_COMPLETION_BODY_BYTES + CHUNK_BYTES
    assert body.sent < len(payload)
    assert upload_actor.consumed == []
    assert _rows_for(upload_actor.doctor, _name(OVERSIZED_NAME_CHARS)) == (0, 0, 0)


@pytest.mark.asyncio
async def test_completion_stops_reading_a_chunked_oversized_body(upload_actor):
    patient_name = _name(OVERSIZED_NAME_CHARS)
    payload = _completion_bytes(patient_name)
    body = _CountingBody(payload, CHUNK_BYTES)
    async with AsyncClient(
        transport=ASGITransport(app=api_app),
        base_url=base_server_url(),
    ) as client:
        response = await client.post(
            api_app.url_path_for("upload_visit_audio_file"),
            content=body,
            headers={
                **upload_actor.headers,
                "content-type": "application/json",
            },
        )
        patients = await client.get(
            api_app.url_path_for("patient_list"),
            headers=upload_actor.headers,
        )
        notes = await client.get(
            api_app.url_path_for("note_list"),
            headers=upload_actor.headers,
        )
    assert response.status_code in {
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
    }
    assert body.sent <= MAX_COMPLETION_BODY_BYTES + CHUNK_BYTES
    assert body.sent < len(payload)
    assert upload_actor.consumed == []
    assert _rows_for(upload_actor.doctor, patient_name) == (0, 0, 0)
    assert patients.status_code == status.HTTP_200_OK
    assert notes.status_code == status.HTTP_200_OK
    reloaded = patient_name[:24]
    assert reloaded not in patients.text
    assert reloaded not in notes.text


def test_perform_does_not_persist_a_patient_name_over_the_bound(
    upload_actor, monkeypatch: pytest.MonkeyPatch
):
    queued: list[object] = []
    monkeypatch.setattr(transcribe_job, "queue", queued.append)
    patient_name = _name(PERSON_NAME_MAX + 1)
    with pytest.raises(Exception):
        perform(
            doctor=upload_actor.doctor,
            file_name=f"visit_{uuid4().hex}.wav",
            patient_name=patient_name,
            appointment_date=datetime(2026, 9, 25, 15, 0),
            date_of_birth=datetime(2000, 1, 1),
        )
    assert _rows_for(upload_actor.doctor, patient_name) == (0, 0, 0)
    assert queued == []
