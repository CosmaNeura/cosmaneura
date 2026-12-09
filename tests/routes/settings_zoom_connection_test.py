"""Settings Zoom connection fields for the reconnect banner."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi import status
from fastapi.testclient import TestClient
from redis.exceptions import RedisError

from app.configuration.redis import get_redis
from app.server import api_app
from app.services import zoom as zoom_service
from app.services.zoom import (
    zoom_revoked_redis_key,
)

from activemodel import get_session
from app.models.doctor import Doctor
from app.models.doctor_video_integration import DoctorVideoIntegration, VideoProvider
from sqlalchemy import text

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


def _make_integration(
    doctor: Doctor, *, expired: bool = True
) -> DoctorVideoIntegration:
    existing = DoctorVideoIntegration.get(
        doctor_id=doctor.id, provider=VideoProvider.zoom
    )
    if existing is not None:
        existing.delete()
    lifetime = timedelta(minutes=-1) if expired else timedelta(hours=1)
    return DoctorVideoIntegration(
        doctor_id=doctor.id,
        provider=VideoProvider.zoom,
        provider_user_id="zoom_banner_host",
        access_token="access_token",
        refresh_token="refresh_token",
        token_expires_at=datetime.now(timezone.utc) + lifetime,
    ).save()


def _expired_refresh_response(*, status_code: int, body: dict) -> httpx.Response:
    return httpx.Response(
        status_code, json=body, request=httpx.Request("POST", "https://zoom.invalid")
    )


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
    _make_integration(doctor, expired=False)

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

    assert zoom_service.get_zoom_integration_row(doctor) is None
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is False
    assert data["zoom_revoked"] is True


def test_settings_rejected_token_keeps_inactive_row_and_shows_banner(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    integration = _make_integration(doctor)

    with patch("app.services.zoom.httpx.Client") as mock_client:
        mock_client.return_value.__enter__.return_value.post.return_value = (
            _expired_refresh_response(
                status_code=400,
                body={"error": "invalid_request", "reason": "Invalid Token!"},
            )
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
    _make_integration(doctor, expired=False)

    with patch("app.services.zoom.httpx.Client") as mock_client:
        mock_client.return_value.__enter__.return_value.post.return_value = (
            httpx.Response(200)
        )
        response = authenticated_client.delete(api_app.url_path_for("zoom_disconnect"))

    mock_client.return_value.__enter__.return_value.post.assert_called_once_with(
        zoom_service.ZOOM_OAUTH_REVOKE_URL,
        headers={"Authorization": zoom_service._basic_auth_header()},
        data={"token": "refresh_token"},
    )
    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert zoom_service.get_zoom_integration_row(doctor) is None
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is False


def test_settings_disconnect_after_unplanned_drop_deletes_inactive_row(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    integration = _make_integration(doctor, expired=False)
    with patch("app.services.zoom.httpx.Client") as client:
        client.return_value.__enter__.return_value.post.return_value = (
            _expired_refresh_response(status_code=400, body={"error": "invalid_token"})
        )
        with pytest.raises(httpx.HTTPStatusError):
            zoom_service._get_doctor_token(integration, force=True)

    assert zoom_service.get_zoom_integration_row(doctor) is not None

    with patch("app.services.zoom.httpx.Client") as client:
        response = authenticated_client.delete(api_app.url_path_for("zoom_disconnect"))
        client.assert_not_called()
    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert zoom_service.get_zoom_integration_row(doctor) is None
    resp = authenticated_client.get(api_app.url_path_for("settings_data"))
    data = resp.json()
    assert data["zoom_connected"] is False
    assert data["zoom_had_connection"] is False
    assert data["zoom_revoked"] is False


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


@pytest.mark.parametrize("provider_result", [httpx.ReadTimeout("timeout"), 400])
def test_disconnect_completes_when_zoom_revoke_fails(
    authenticated_client, provider_result
):
    doctor = _authed_doctor()
    _make_integration(doctor)
    with patch("app.services.zoom.httpx.Client") as client:
        post = client.return_value.__enter__.return_value.post
        if isinstance(provider_result, Exception):
            post.side_effect = provider_result
        else:
            post.return_value = httpx.Response(provider_result)
        response = authenticated_client.delete(api_app.url_path_for("zoom_disconnect"))
        post.assert_called_once()
    assert response.status_code == 204
    assert zoom_service.get_zoom_integration_row(doctor) is None


def test_disconnect_with_unreadable_token_and_unavailable_toast_cache(
    authenticated_client,
):
    doctor = _authed_doctor()
    integration = _make_integration(doctor)
    with get_session() as session:
        session.execute(
            text(
                "UPDATE doctor_video_integration SET refresh_token = 'unreadable' WHERE id = :id"
            ),
            {"id": integration.id.uuid},
        )
        session.commit()
    settings = authenticated_client.get(api_app.url_path_for("settings_data"))
    assert settings.status_code == 200
    assert settings.json()["zoom_can_disconnect"] is True
    assert settings.json()["zoom_had_connection"] is False
    with (
        patch("app.services.zoom.httpx.Client") as client,
        patch("app.routes.internal.get_redis") as cache,
    ):
        cache.return_value.delete.side_effect = RedisError()
        response = authenticated_client.delete(api_app.url_path_for("zoom_disconnect"))
        client.assert_not_called()
    assert response.status_code == 204
    assert zoom_service.get_zoom_integration_row(doctor) is None


def test_incomplete_credentials_do_not_imply_an_unexpected_drop(authenticated_client):
    doctor = _authed_doctor()
    integration = _make_integration(doctor)
    integration.refresh_token = ""
    integration.save()

    settings = authenticated_client.get(api_app.url_path_for("settings_data")).json()
    assert settings["zoom_can_disconnect"] is True
    assert settings["zoom_connected"] is False
    assert settings["zoom_had_connection"] is False
    with patch("app.services.zoom.httpx.Client") as client:
        assert (
            authenticated_client.delete(
                api_app.url_path_for("zoom_disconnect")
            ).status_code
            == 204
        )
        client.assert_not_called()
    assert zoom_service.get_zoom_integration_row(doctor) is None


@pytest.mark.parametrize("failure", [429, 503, httpx.ReadTimeout("timeout")])
def test_temporary_failure_retries_existing_grant(authenticated_client, failure):
    doctor = _authed_doctor()
    row = _make_integration(doctor)
    response = httpx.Response(
        200,
        json={
            "access_token": "new-access",
            "refresh_token": "rotated",
            "expires_in": 3600,
        },
        request=httpx.Request("POST", "https://zoom.invalid"),
    )
    with patch("app.services.zoom.httpx.Client") as client:
        post = client.return_value.__enter__.return_value.post
        post.side_effect = [
            failure
            if isinstance(failure, Exception)
            else httpx.Response(failure, request=response.request),
            response,
        ]
        with pytest.raises(httpx.HTTPError):
            zoom_service._get_doctor_token(row)
        settings = authenticated_client.get(
            api_app.url_path_for("settings_data")
        ).json()
        assert settings["zoom_connected"] and not settings["zoom_had_connection"]
        assert zoom_service._get_doctor_token(row) == "new-access"
        assert [c.kwargs["data"]["refresh_token"] for c in post.call_args_list] == [
            "refresh_token"
        ] * 2


@pytest.mark.committed_database
@pytest.mark.parametrize("reply", ["invalid_grant", "invalid_token", "success"])
def test_reconnect_during_refresh_preserves_new_credentials(
    authenticated_client, reply
):
    doctor = _authed_doctor()
    row = _make_integration(doctor)

    def reconnect_then_reply(*args, **kwargs):
        fresh = DoctorVideoIntegration.one(id=row.id)
        fresh.access_token, fresh.refresh_token = (
            "reconnected-access",
            "reconnected-refresh",
        )
        fresh.save()
        return (
            httpx.Response(
                200,
                json={
                    "access_token": "stale",
                    "refresh_token": "stale",
                    "expires_in": 3600,
                },
            )
            if reply == "success"
            else _expired_refresh_response(status_code=400, body={"error": reply})
        )

    with patch("app.services.zoom.httpx.Client") as client:
        client.return_value.__enter__.return_value.post.side_effect = (
            reconnect_then_reply
        )
        with pytest.raises(zoom_service.ZoomIntegrationInvalid):
            zoom_service._get_doctor_token(row)
    fresh = DoctorVideoIntegration.one(id=row.id)
    assert (fresh.access_token, fresh.refresh_token) == (
        "reconnected-access",
        "reconnected-refresh",
    )


def test_two_expired_snapshots_share_one_refresh():
    first = _make_integration(_authed_doctor())
    waiting = DoctorVideoIntegration.one(id=first.id)
    with patch("app.services.zoom.httpx.Client") as client:
        post = client.return_value.__enter__.return_value.post
        post.return_value = httpx.Response(
            200,
            json={
                "access_token": "renewed",
                "refresh_token": "rotated",
                "expires_in": 3600,
            },
        )
        assert zoom_service._get_doctor_token(first) == "renewed"
        assert zoom_service._get_doctor_token(waiting) == "renewed"
        assert waiting.refresh_token == "rotated"
        post.assert_called_once()
