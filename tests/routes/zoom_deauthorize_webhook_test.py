"""Zoom marketplace app_deauthorized webhook: signature + connection delete."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from httpx import Response

from app.routes import webhooks

from app.models.doctor import Doctor
from app.models.doctor_video_integration import DoctorVideoIntegration, VideoProvider

ZOOM_DEAUTHORIZE_PATH = "/external/v1/webhooks/zoom/deauthorize"
TEST_ZOOM_SECRET = "test-zoom-deauthorize-secret-token"
SYNTHETIC_ZOOM_USER_ID = "zoom_user_synthetic_1"
UNKNOWN_ZOOM_USER_ID = "zoom_user_synthetic_unknown"


def _zoom_sign(body: bytes, timestamp: str, secret: str = TEST_ZOOM_SECRET) -> str:
    message = b"v0:" + timestamp.encode() + b":" + body
    digest = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return f"v0={digest}"


def _deauthorize_body(user_id: str = SYNTHETIC_ZOOM_USER_ID) -> bytes:
    return json.dumps(
        {
            "event": "app_deauthorized",
            "payload": {
                "account_id": "account_synthetic_1",
                "user_id": user_id,
                "signature": "signature_synthetic_1",
                "deauthorization_time": "2019-06-17T13:52:28.632Z",
                "client_id": "client_synthetic_1",
            },
        }
    ).encode()


@pytest.fixture
def zoom_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webhooks, "ZOOM_SECRET_TOKEN", TEST_ZOOM_SECRET)


def _post_signed(
    client: TestClient,
    body: bytes,
    *,
    timestamp: str | None = None,
    signature: str | None = None,
) -> Response:
    ts = timestamp if timestamp is not None else str(int(time.time()))
    headers = {
        "x-zm-request-timestamp": ts,
        "content-type": "application/json",
    }
    if signature is None:
        headers["x-zm-signature"] = _zoom_sign(body, ts)
    elif signature:
        headers["x-zm-signature"] = signature
    return client.post(ZOOM_DEAUTHORIZE_PATH, content=body, headers=headers)


def _make_doctor_with_zoom(provider_user_id: str = SYNTHETIC_ZOOM_USER_ID) -> Doctor:
    doctor = Doctor(
        clerk_id=f"user_synthetic_deauth_{provider_user_id}",
        email=f"{provider_user_id}@example.test",
        biography=None,
    ).save()
    DoctorVideoIntegration(
        doctor_id=doctor.id,
        provider=VideoProvider.zoom,
        provider_user_id=provider_user_id,
        access_token="access_token_synthetic",
        refresh_token="refresh_token_synthetic",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    ).save()
    return doctor


@pytest.mark.usefixtures("zoom_secret", "global_session")
def test_zoom_deauthorize_valid_signature_deletes_connection(
    client: TestClient,
) -> None:
    doctor = _make_doctor_with_zoom()
    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is not None
    )

    other_doctor = _make_doctor_with_zoom("zoom_user_synthetic_2")
    body = _deauthorize_body()
    response = _post_signed(client, body)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"status": "ok", "duplicate": False}
    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is None
    )
    assert _post_signed(client, body).status_code == status.HTTP_200_OK
    assert (
        DoctorVideoIntegration.get(
            doctor_id=other_doctor.id, provider=VideoProvider.zoom
        )
        is not None
    )


@pytest.mark.usefixtures("zoom_secret", "global_session")
def test_zoom_deauthorize_rejects_bad_signature_without_delete(
    client: TestClient,
) -> None:
    doctor = _make_doctor_with_zoom()
    body = _deauthorize_body()

    response = _post_signed(client, body, signature="v0=deadbeef")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is not None
    )


@pytest.mark.usefixtures("zoom_secret", "global_session")
def test_zoom_deauthorize_signature_is_bound_to_the_user_in_the_body(
    client: TestClient,
) -> None:
    doctor = _make_doctor_with_zoom()
    timestamp = str(int(time.time()))
    signature = _zoom_sign(_deauthorize_body(UNKNOWN_ZOOM_USER_ID), timestamp)

    response = _post_signed(
        client, _deauthorize_body(), timestamp=timestamp, signature=signature
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is not None
    )


@pytest.mark.usefixtures("zoom_secret", "global_session")
def test_zoom_deauthorize_rejects_missing_signature_without_delete(
    client: TestClient,
) -> None:
    doctor = _make_doctor_with_zoom()
    body = _deauthorize_body()
    ts = str(int(time.time()))

    response = client.post(
        ZOOM_DEAUTHORIZE_PATH,
        content=body,
        headers={
            "x-zm-request-timestamp": ts,
            "content-type": "application/json",
        },
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is not None
    )


@pytest.mark.usefixtures("zoom_secret", "global_session")
def test_zoom_deauthorize_unknown_user_is_idempotent_noop(client: TestClient) -> None:
    doctor = _make_doctor_with_zoom()
    response = _post_signed(client, _deauthorize_body(UNKNOWN_ZOOM_USER_ID))

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"status": "ok", "duplicate": False}
    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is not None
    )


@pytest.mark.usefixtures("zoom_secret", "global_session")
def test_zoom_deauthorize_rejects_stale_timestamp_without_delete(
    client: TestClient,
) -> None:
    doctor = _make_doctor_with_zoom()
    body = _deauthorize_body()
    stale_ts = str(int(time.time()) - 3600)

    response = _post_signed(client, body, timestamp=stale_ts)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is not None
    )


@pytest.mark.usefixtures("zoom_secret")
def test_zoom_deauthorize_url_validation_challenge(client: TestClient) -> None:
    plain_token = "plain_token_synthetic_1"
    body = json.dumps(
        {"event": "endpoint.url_validation", "payload": {"plainToken": plain_token}}
    ).encode()

    response = _post_signed(client, body)

    assert response.status_code == status.HTTP_200_OK
    expected = hmac.new(
        TEST_ZOOM_SECRET.encode(), plain_token.encode(), hashlib.sha256
    ).hexdigest()
    assert response.json() == {"plainToken": plain_token, "encryptedToken": expected}
