"""Bounds for the external intake appointment id and request body.

POST /external/v1/intake must reject an external appointment id longer than
128 characters, and must apply the signed-webhook body cap, before it creates
a patient, appointment, or intake. These tests fail while that input is
stored and read back on a later create for the same clinician.

Not covered here: patient.name is a separate unbounded string persisted by
the same command, and appointment_type is unbounded on the request model but
is not written to the appointment. Other Appointment constructors set
external_id to null or to an operator-owned seed key.
"""

import json
from urllib.parse import urlparse

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from app.routes.webhooks import MAX_WEBHOOK_BODY_BYTES
from app.server import api_app

from activemodel.session_manager import get_session
from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.intake.intake import Intake
from app.models.patient import Patient
from sqlmodel import select

from tests.factories import AppointmentRequestFactory, DoctorFactory
from tests.routes.utils import provision_practice_in_force

# Identifiers, not documents. Matches other appointment id bounds in the app.
MAX_EXTERNAL_APPOINTMENT_ID_CHARS = 128
INTAKE_PATH = api_app.url_path_for("create_intake")


def _clinician() -> tuple[Doctor, dict]:
    payload = AppointmentRequestFactory.build_json()
    doctor = DoctorFactory.build(email=payload["doctor_email"])
    doctor.generate_api_key()
    provision_practice_in_force(doctor)
    return doctor, payload


def _counts() -> tuple[int, int, int]:
    return (Appointment.count(), Patient.count(), Intake.count())


def _stored_external_id_lengths(doctor_id: object) -> list[int]:
    with get_session() as session:
        rows = session.exec(
            select(Appointment.external_id).where(Appointment.doctor_id == doctor_id)
        ).all()
    return [len(value) for value in rows if isinstance(value, str)]


def _stored_intake_blob_lengths(doctor_id: object) -> list[int]:
    with get_session() as session:
        rows = session.exec(
            select(Intake.external_intake_data).where(Intake.doctor_id == doctor_id)
        ).all()
    lengths: list[int] = []
    for row in rows:
        blob = row.get("blob") if isinstance(row, dict) else None
        lengths.append(len(blob) if isinstance(blob, str) else 0)
    return lengths


def _bearer(doctor: Doctor) -> dict[str, str]:
    return {"Authorization": f"Bearer {doctor.api_key}"}


def _assert_rejected_before_write(
    doctor: Doctor,
    before: tuple[int, int, int],
    response_status: int,
    expected_status: int,
) -> None:
    stored_lengths = _stored_external_id_lengths(doctor.id)
    intake_blob_lengths = _stored_intake_blob_lengths(doctor.id)
    assert response_status == expected_status, (
        f"status={response_status} stored_external_id_lengths={stored_lengths} "
        f"stored_intake_blob_lengths={intake_blob_lengths}"
    )
    assert _counts() == before, (
        f"rows changed status={response_status} "
        f"stored_external_id_lengths={stored_lengths} "
        f"stored_intake_blob_lengths={intake_blob_lengths}"
    )
    assert stored_lengths == []


@pytest.mark.usefixtures("sync_celery")
def test_intake_rejects_external_appointment_id_longer_than_128_before_any_write(
    client: TestClient,
):
    doctor, payload = _clinician()
    payload["id"] = "a" * (MAX_EXTERNAL_APPOINTMENT_ID_CHARS + 1)
    before = _counts()

    response = client.post(INTAKE_PATH, headers=_bearer(doctor), json=payload)

    _assert_rejected_before_write(
        doctor, before, response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY
    )


@pytest.mark.usefixtures("sync_celery")
def test_intake_rejects_large_external_appointment_id_before_any_write(
    client: TestClient,
):
    """A long id that still fits under the body cap must be rejected too."""

    doctor, payload = _clinician()
    payload["id"] = "f" * 200_000
    raw = json.dumps(payload).encode()
    assert len(raw) < MAX_WEBHOOK_BODY_BYTES
    before = _counts()

    response = client.post(INTAKE_PATH, headers=_bearer(doctor), json=payload)

    _assert_rejected_before_write(
        doctor, before, response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY
    )


@pytest.mark.usefixtures("sync_celery")
def test_repeated_oversized_external_appointment_id_is_never_stored_for_lookup(
    client: TestClient,
):
    """A second create must not find, return, or retain an oversized id."""

    doctor, payload = _clinician()
    payload["id"] = "b" * (MAX_EXTERNAL_APPOINTMENT_ID_CHARS + 1)
    before = _counts()

    first = client.post(INTAKE_PATH, headers=_bearer(doctor), json=payload)
    second = client.post(INTAKE_PATH, headers=_bearer(doctor), json=payload)

    _assert_rejected_before_write(
        doctor, before, first.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY
    )
    _assert_rejected_before_write(
        doctor, before, second.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY
    )
    assert "url" not in first.json()
    assert "url" not in second.json()


@pytest.mark.usefixtures("sync_celery")
def test_intake_accepts_external_appointment_id_at_128_characters(
    client: TestClient,
):
    doctor, payload = _clinician()
    payload["id"] = "c" * MAX_EXTERNAL_APPOINTMENT_ID_CHARS
    before_appointments, before_patients, before_intakes = _counts()

    response = client.post(INTAKE_PATH, headers=_bearer(doctor), json=payload)

    assert response.status_code == status.HTTP_200_OK
    created = response.json()
    assert created["url"].startswith("https://")
    appointments, patients, intakes = _counts()
    assert appointments == before_appointments + 1
    assert patients == before_patients + 1
    assert intakes == before_intakes + 1
    assert _stored_external_id_lengths(doctor.id) == [MAX_EXTERNAL_APPOINTMENT_ID_CHARS]

    repeat = client.post(INTAKE_PATH, headers=_bearer(doctor), json=payload)

    assert repeat.status_code == status.HTTP_200_OK
    assert repeat.json()["id"] == created["id"]
    assert _counts() == (appointments, patients, intakes)


@pytest.mark.usefixtures("sync_celery")
def test_intake_rejects_body_over_signed_webhook_cap_before_any_write(
    client: TestClient,
):
    doctor, payload = _clinician()
    payload["id"] = "short-appointment-id"
    payload["intake_json"] = {"blob": "d" * (MAX_WEBHOOK_BODY_BYTES + 1)}
    raw = json.dumps(payload).encode()
    assert len(raw) > MAX_WEBHOOK_BODY_BYTES
    before = _counts()

    response = client.post(
        INTAKE_PATH,
        headers={**_bearer(doctor), "content-type": "application/json"},
        content=raw,
    )

    _assert_rejected_before_write(
        doctor,
        before,
        response.status_code,
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    )


async def _raw_intake(
    client: TestClient,
    doctor: Doctor,
    body: bytes,
    extra_headers: list[tuple[bytes, bytes]],
) -> int:
    parsed = urlparse(str(client.base_url))
    host = parsed.netloc.encode()
    sent: list[dict] = []
    chunks = [body[index : index + 32_768] for index in range(0, len(body), 32_768)]
    if not chunks:
        chunks = [b""]
    cursor = 0

    async def receive():
        nonlocal cursor
        if cursor >= len(chunks):
            return {"type": "http.disconnect"}
        chunk = chunks[cursor]
        cursor += 1
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": cursor < len(chunks),
        }

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": parsed.scheme,
        "path": INTAKE_PATH,
        "raw_path": INTAKE_PATH.encode(),
        "query_string": b"",
        "headers": [
            (b"host", host),
            (b"content-type", b"application/json"),
            (b"authorization", f"Bearer {doctor.api_key}".encode()),
            *extra_headers,
        ],
        "client": ("127.0.0.1", 50000),
        "server": (parsed.hostname or "localhost", parsed.port or 443),
    }

    async def send(message):
        sent.append(message)

    await client.app(scope, receive, send)
    start = next(
        message for message in sent if message["type"] == "http.response.start"
    )
    return int(start["status"])


@pytest.mark.usefixtures("sync_celery")
async def test_intake_rejects_declared_body_over_cap_before_any_write(
    client: TestClient,
):
    doctor, payload = _clinician()
    payload["id"] = "short-appointment-id"
    body = json.dumps(payload).encode()
    assert len(body) < MAX_WEBHOOK_BODY_BYTES
    before = _counts()

    response_status = await _raw_intake(
        client,
        doctor,
        body,
        [(b"content-length", str(MAX_WEBHOOK_BODY_BYTES + 1).encode())],
    )

    _assert_rejected_before_write(
        doctor,
        before,
        response_status,
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    )


@pytest.mark.usefixtures("sync_celery")
async def test_intake_rejects_stream_over_cap_when_content_length_is_under_cap(
    client: TestClient,
):
    doctor, payload = _clinician()
    payload["id"] = "short-appointment-id"
    payload["intake_json"] = {"blob": "e" * (MAX_WEBHOOK_BODY_BYTES + 1)}
    body = json.dumps(payload).encode()
    assert len(body) > MAX_WEBHOOK_BODY_BYTES
    declared = MAX_EXTERNAL_APPOINTMENT_ID_CHARS
    assert declared < MAX_WEBHOOK_BODY_BYTES
    before = _counts()

    response_status = await _raw_intake(
        client,
        doctor,
        body,
        [(b"content-length", str(declared).encode())],
    )

    _assert_rejected_before_write(
        doctor,
        before,
        response_status,
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    )


@pytest.mark.usefixtures("sync_celery")
async def test_intake_rejects_invalid_content_length_before_any_write(
    client: TestClient,
):
    doctor, payload = _clinician()
    payload["id"] = "short-appointment-id"
    body = json.dumps(payload).encode()
    before = _counts()

    response_status = await _raw_intake(
        client,
        doctor,
        body,
        [(b"content-length", b"not-a-length")],
    )

    _assert_rejected_before_write(
        doctor, before, response_status, status.HTTP_400_BAD_REQUEST
    )
