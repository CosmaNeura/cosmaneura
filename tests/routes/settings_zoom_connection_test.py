"""Settings Zoom connection fields for the reconnect banner."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi import status
from fastapi.testclient import TestClient

from app.configuration.redis import get_redis
from app.server import api_app
from app.services import zoom as zoom_service
from app.services.zoom import (
    mark_zoom_integration_unplanned_drop,
    zoom_revoked_redis_key,
)

from app.models.doctor import Doctor
from app.models.doctor_video_integration import DoctorVideoIntegration, VideoProvider

from tests.routes.utils import get_clerk_dev_user


def _authed_doctor() -> Doctor:
    _, _, clerk_user = get_clerk_dev_user()
    doctor = Doctor.find_or_create_by(clerk_id=clerk_user.id)
    if not doctor.email:
        doctor.email = "dev@example.com"
        doctor.save()
    if doctor.onboarding_completed_at is None:
        doctor.onboarding_completed_at = datetime.now(timezone.utc)
        doctor.save()
    return doctor


def _make_integration(doctor: Doctor) -> DoctorVideoIntegration:
    existing = DoctorVideoIntegration.get(
        doctor_id=doctor.id, provider=VideoProvider.zoom
    )
    if existing is not None:
        existing.delete()
    return DoctorVideoIntegration(
        doctor_id=doctor.id,
        provider=VideoProvider.zoom,
        provider_user_id="zoom_banner_host",
        access_token="access_token",
        refresh_token="refresh_token",
        # Force refresh on next token fetch.
        token_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    ).save()


def _expired_refresh_response(*, status_code: int, body: dict | None) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.is_success = 200 <= status_code < 300
    if body is None:
        response.json.side_effect = ValueError("no json")
    else:
        response.json.return_value = body
    response.raise_for_status.side_effect = httpx.HTTPStatusError(
        "refresh failed",
        request=MagicMock(),
        response=response,
    )
    return response


def test_settings_never_connected_has_no_had_connection(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    existing = DoctorVideoIntegration.get(
        doctor_id=doctor.id, provider=VideoProvider.zoom
    )
    if existing is not None:
        existing.delete()
    get_redis().delete(zoom_revoked_redis_key(str(doctor.id)))

    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is False
    assert data["zoom_revoked"] is False


def test_settings_connected_has_no_had_connection_flag(
    authenticated_client: TestClient,
):
    """Active rows are connected; had-connection is only for kept inactive rows."""
    doctor = _authed_doctor()
    DoctorVideoIntegration(
        doctor_id=doctor.id,
        provider=VideoProvider.zoom,
        provider_user_id="zoom_banner_host",
        access_token="access_token",
        refresh_token="refresh_token",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    ).save()

    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["zoom_connected"] is True
    assert data["zoom_had_connection"] is False


def test_settings_invalid_grant_deletes_row_no_banner(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    integration = _make_integration(doctor)

    with patch("app.services.zoom.httpx.Client") as mock_client:
        mock_client.return_value.__enter__.return_value.post.return_value = (
            _expired_refresh_response(status_code=400, body={"error": "invalid_grant"})
        )
        with pytest.raises(zoom_service.ZoomIntegrationInvalid):
            zoom_service._get_doctor_token(integration, force=True)

    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is None
    )
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is False
    assert data["zoom_revoked"] is True


def test_settings_other_refresh_failure_keeps_inactive_row_and_had_connection(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    integration = _make_integration(doctor)

    with patch("app.services.zoom.httpx.Client") as mock_client:
        mock_client.return_value.__enter__.return_value.post.return_value = (
            _expired_refresh_response(status_code=503, body={"error": "server_error"})
        )
        with pytest.raises(httpx.HTTPStatusError):
            zoom_service._get_doctor_token(integration, force=True)

    row = DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
    assert row is not None
    assert row.refresh_token == ""
    assert row.access_token == ""

    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is True
    assert data["zoom_revoked"] is True


def test_settings_intentional_disconnect_deletes_row_no_banner(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    DoctorVideoIntegration(
        doctor_id=doctor.id,
        provider=VideoProvider.zoom,
        provider_user_id="zoom_banner_host",
        access_token="access_token",
        refresh_token="refresh_token",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    ).save()

    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.status_code = 200
    with patch("app.services.zoom.httpx.Client") as mock_client:
        mock_client.return_value.__enter__.return_value.post.return_value = (
            mock_response
        )
        response = authenticated_client.delete(api_app.url_path_for("zoom_disconnect"))

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is None
    )
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is False


def test_settings_disconnect_after_unplanned_drop_deletes_inactive_row(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    integration = DoctorVideoIntegration(
        doctor_id=doctor.id,
        provider=VideoProvider.zoom,
        provider_user_id="zoom_banner_host",
        access_token="access_token",
        refresh_token="refresh_token",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    ).save()
    mark_zoom_integration_unplanned_drop(integration)

    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is not None
    )

    response = authenticated_client.delete(api_app.url_path_for("zoom_disconnect"))
    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is None
    )
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is False


def test_settings_disconnect_with_no_row_succeeds(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    existing = DoctorVideoIntegration.get(
        doctor_id=doctor.id, provider=VideoProvider.zoom
    )
    if existing is not None:
        existing.delete()

    response = authenticated_client.delete(api_app.url_path_for("zoom_disconnect"))
    assert response.status_code == status.HTTP_204_NO_CONTENT


def test_settings_always_includes_zoom_had_connection_field(
    authenticated_client: TestClient,
):
    _authed_doctor()
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    assert "zoom_had_connection" in resp.json()
