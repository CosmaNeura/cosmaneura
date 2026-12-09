"""Settings Zoom connection fields for the reconnect banner."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from fastapi import status
from fastapi.testclient import TestClient

from app.configuration.redis import get_redis
from app.server import api_app
from app.services.zoom import (
    delete_zoom_integration,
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
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    ).save()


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


def test_settings_connected_reports_had_connection(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    _make_integration(doctor)

    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["zoom_connected"] is True
    assert data["zoom_had_connection"] is True


def test_settings_intentional_disconnect_deletes_row_no_banner(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    _make_integration(doctor)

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


def test_settings_deauthorize_or_revoke_deletes_row_no_banner(
    authenticated_client: TestClient,
):
    """Marketplace deauthorize / revoke compliance deletes the row (no banner)."""
    doctor = _authed_doctor()
    integration = _make_integration(doctor)
    delete_zoom_integration(integration)

    assert (
        DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
        is None
    )
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is False
    assert data["zoom_revoked"] is False


def test_settings_unplanned_drop_keeps_inactive_row_and_had_connection(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    integration = _make_integration(doctor)
    mark_zoom_integration_unplanned_drop(integration)

    row = DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)
    assert row is not None
    assert row.refresh_token == ""
    assert row.access_token == ""

    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is True
    assert data["zoom_revoked"] is True

    # Ack clears only the toast flag; the inactive row keeps had-connection.
    ack = authenticated_client.post(api_app.url_path_for("zoom_revoked_ack"))
    assert ack.status_code == status.HTTP_204_NO_CONTENT
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is True
    assert data["zoom_revoked"] is False


def test_settings_always_includes_zoom_had_connection_field(
    authenticated_client: TestClient,
):
    """New API field is present for mixed web/backend clients."""
    _authed_doctor()
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    assert "zoom_had_connection" in resp.json()
