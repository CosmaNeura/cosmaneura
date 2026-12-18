"""Contract for bounded manual and extracted lab results.

These tests fail while one admitted request can carry an unbounded results
list, a non-finite value, or a body larger than the signed-webhook limit, and
while that request writes lab rows. They pass once those inputs are refused
before any LabPanel or LabResult row is saved.

The clinical ceiling is part of the contract: a panel of this many results is
valid, and one more is not. The body ceiling is the signed webhook limit.
"""

import asyncio
from collections.abc import Callable
from urllib.parse import urlparse

import pytest
from fastapi import status
from fastapi.testclient import TestClient

import app.jobs.extract_labs as extract_labs
import app.services.reference_labs_gate as lab_gate
import app.services.reference_toolkit_gate as toolkit_gate
from app.routes.webhooks import MAX_WEBHOOK_BODY_BYTES
from app.server import api_app

from app.models.doctor import Doctor
from app.models.lab_panel import LabPanel, LabPanelSource, LabPanelStatus
from app.models.lab_result import LabResult
from app.models.patient import Patient

from tests.factories import PatientFactory
from tests.routes.utils import base_server_url, get_clerk_dev_user

# Fifteen registry markers fit comfortably under this, and a single request
# this size cannot exhaust the shared API process or its database.
CLINICAL_RESULT_LIMIT = 100
_CHUNK = 8 * 1024


def _doctor() -> Doctor:
    _, _, clerk_user = get_clerk_dev_user()
    return Doctor.find_or_create_by(clerk_id=clerk_user.id)


def _result(index: int) -> dict[str, object]:
    return {"name": f"Marker {index}", "value": index + 1, "unit": "mg/dL"}


def _panel_body(count: int) -> dict[str, object]:
    return {"collected_on": "2026-07-01", "results": [_result(i) for i in range(count)]}


def _rows(patient: Patient) -> tuple[int, int]:
    panels = LabPanel.where(LabPanel.patient_id == patient.id).count()
    results = LabResult.where(LabResult.patient_id == patient.id).count()
    return panels, results


@pytest.fixture
def admitted_lab_client(
    authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """Latch on, staging cohort, and the signed-in clinician is on that list."""

    monkeypatch.setattr(lab_gate, "REFERENCE_LABS_ENABLED", True)
    monkeypatch.setattr(toolkit_gate, "is_staging", lambda: True)
    doctor = _doctor()
    assert doctor.email
    monkeypatch.setattr(
        toolkit_gate,
        "STAGING_REFERENCE_TOOLKIT_EMAILS",
        frozenset({doctor.email.strip().lower()}),
    )
    patient = PatientFactory.build(doctor_id=doctor.id).save()
    return authenticated_client, doctor, patient


def _create(client: TestClient, patient: Patient, **kwargs: object):
    return client.post(
        api_app.url_path_for("lab_panel_create", patient_id=str(patient.id)),
        **kwargs,
    )


def test_clinical_maximum_is_accepted(admitted_lab_client):
    client, _, patient = admitted_lab_client
    response = _create(client, patient, json=_panel_body(CLINICAL_RESULT_LIMIT))
    assert response.status_code == status.HTTP_200_OK
    assert len(response.json()["results"]) == CLINICAL_RESULT_LIMIT
    assert _rows(patient) == (1, CLINICAL_RESULT_LIMIT)


def test_one_result_past_the_clinical_maximum_writes_nothing(admitted_lab_client):
    client, _, patient = admitted_lab_client
    before = _rows(patient)
    response = _create(client, patient, json=_panel_body(CLINICAL_RESULT_LIMIT + 1))
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert _rows(patient) == before


@pytest.mark.parametrize("literal", [b"NaN", b"Infinity", b"-Infinity"])
def test_non_finite_result_writes_nothing(admitted_lab_client, literal: bytes):
    client, _, patient = admitted_lab_client
    before = _rows(patient)
    body = b'{"results":[{"name":"TSH","value":' + literal + b"}]}"
    response = _create(
        client,
        patient,
        content=body,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert _rows(patient) == before


def test_body_over_the_webhook_limit_writes_nothing(admitted_lab_client):
    client, _, patient = admitted_lab_client
    before = _rows(patient)
    payload = b'{"results":[{"name":"TSH","value":1}]}'
    padding = MAX_WEBHOOK_BODY_BYTES + 1 - len(payload)
    response = _create(
        client,
        patient,
        content=payload + b" " * padding,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert _rows(patient) == before


def test_body_at_the_webhook_limit_is_still_a_normal_panel(admitted_lab_client):
    client, _, patient = admitted_lab_client
    payload = b'{"results":[{"name":"TSH","value":1}]}'
    padding = MAX_WEBHOOK_BODY_BYTES - len(payload)
    response = _create(
        client,
        patient,
        content=payload + b" " * padding,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == status.HTTP_200_OK
    assert _rows(patient) == (1, 1)


def _scope(path: str, headers: list[tuple[bytes, bytes]]) -> dict:
    parsed = urlparse(base_server_url())
    host = parsed.netloc.encode()
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": parsed.scheme,
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", host), *headers],
        "server": (parsed.hostname or "test", parsed.port or 443),
        "client": ("127.0.0.1", 9),
    }


def _call_app(scope: dict, receive: Callable):
    messages: list[dict] = []

    async def send(message: dict) -> None:
        messages.append(message)

    asyncio.run(api_app(scope, receive, send))
    start = next(
        message for message in messages if message["type"] == "http.response.start"
    )
    return start["status"], messages


def test_anonymous_oversized_body_is_refused_before_it_is_read():
    """The body is buffered before auth today, so a signed-out caller can exhaust memory."""

    path = "/internal/v1/patients/patient_synthetic/lab-panels"
    reads = 0

    async def receive():
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"{}", "more_body": False}

    status_code, _ = _call_app(
        _scope(
            path,
            [
                (b"content-type", b"application/json"),
                (b"content-length", str(MAX_WEBHOOK_BODY_BYTES + 1).encode()),
                (b"x-cosmaneura-view-as-binding", b"inactive"),
            ],
        ),
        receive,
    )
    assert status_code in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_413_CONTENT_TOO_LARGE,
    )
    assert reads == 0


def test_declared_oversized_body_is_refused_before_it_is_read(admitted_lab_client):
    _, _, patient = admitted_lab_client
    before = _rows(patient)
    path = api_app.url_path_for("lab_panel_create", patient_id=str(patient.id))
    reads = 0

    async def receive():
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"{}", "more_body": False}

    status_code, _ = _call_app(
        _scope(
            path,
            [
                (b"content-type", b"application/json"),
                (b"content-length", str(MAX_WEBHOOK_BODY_BYTES + 1).encode()),
                (b"x-cosmaneura-view-as-binding", b"inactive"),
            ],
        ),
        receive,
    )
    assert status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert reads == 0
    assert _rows(patient) == before


def test_invalid_content_length_is_refused_before_the_body_is_read(admitted_lab_client):
    _, _, patient = admitted_lab_client
    before = _rows(patient)
    path = api_app.url_path_for("lab_panel_create", patient_id=str(patient.id))
    reads = 0

    async def receive():
        nonlocal reads
        reads += 1
        return {
            "type": "http.request",
            "body": b'{"results":[{"name":"TSH","value":1}]}',
            "more_body": False,
        }

    status_code, _ = _call_app(
        _scope(
            path,
            [
                (b"content-type", b"application/json"),
                (b"content-length", b"-1"),
                (b"x-cosmaneura-view-as-binding", b"inactive"),
            ],
        ),
        receive,
    )
    assert status_code == status.HTTP_400_BAD_REQUEST
    assert reads == 0
    assert _rows(patient) == before


def test_chunked_body_stops_at_the_webhook_limit_and_writes_nothing(
    admitted_lab_client,
):
    _, _, patient = admitted_lab_client
    before = _rows(patient)
    path = api_app.url_path_for("lab_panel_create", patient_id=str(patient.id))
    delivered = 0
    offered = MAX_WEBHOOK_BODY_BYTES + (64 * 1024)

    async def receive():
        nonlocal delivered
        if delivered >= offered:
            return {"type": "http.request", "body": b"", "more_body": False}
        take = min(_CHUNK, offered - delivered)
        delivered += take
        return {
            "type": "http.request",
            "body": b"{" * take,
            "more_body": delivered < offered,
        }

    status_code, _ = _call_app(
        _scope(
            path,
            [
                (b"content-type", b"application/json"),
                (b"x-cosmaneura-view-as-binding", b"inactive"),
            ],
        ),
        receive,
    )
    assert status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert delivered <= MAX_WEBHOOK_BODY_BYTES + _CHUNK
    assert _rows(patient) == before


def test_extracted_results_over_the_clinical_maximum_write_nothing(admitted_lab_client):
    _, doctor, patient = admitted_lab_client
    panel = LabPanel(
        doctor_id=doctor.id,
        patient_id=patient.id,
        source=LabPanelSource.upload,
        status=LabPanelStatus.pending,
    ).save()
    before = LabResult.where(LabResult.lab_panel_id == panel.id).count()
    items = [
        {"name": f"Marker {index}", "value": index + 1, "unit": "mg/dL"}
        for index in range(CLINICAL_RESULT_LIMIT + 1)
    ]
    written = _persist_or_refuse(panel, items)
    assert written == 0
    assert LabResult.where(LabResult.lab_panel_id == panel.id).count() == before
    assert panel.status == LabPanelStatus.pending


def test_extracted_non_finite_values_write_nothing(admitted_lab_client):
    _, doctor, patient = admitted_lab_client
    panel = LabPanel(
        doctor_id=doctor.id,
        patient_id=patient.id,
        source=LabPanelSource.upload,
        status=LabPanelStatus.pending,
    ).save()
    for value in (float("nan"), float("inf"), float("-inf")):
        before = LabResult.where(LabResult.lab_panel_id == panel.id).count()
        written = _persist_or_refuse(panel, [{"name": "TSH", "value": value}])
        assert written == 0
        assert LabResult.where(LabResult.lab_panel_id == panel.id).count() == before


def _persist_or_refuse(panel: LabPanel, items: list[dict]) -> int:
    """A refusal may raise or return zero. Either way it must not write rows."""

    try:
        written = extract_labs.persist_results(panel, items)
    except Exception:
        return 0
    return written
