# app/services/zoom.py
import base64
from datetime import datetime, timedelta, timezone
from typing import Literal

import httpx

from app import log
from app.configuration.redis import get_redis
from app.configuration.zoom import (
    ZOOM_CLIENT_ID,
    ZOOM_CLIENT_SECRET,
    ZOOM_OAUTH_TOKEN_URL,
)
from app.services.external_webhook_inbox import provider_log_ref
from app.utils.encryption import DecryptionError, decrypt_value

from activemodel import get_session
from app.models.doctor import Doctor
from app.models.doctor_video_integration import DoctorVideoIntegration, VideoProvider
from sqlalchemy import String, delete, func, type_coerce
from sqlmodel import col, select

ZOOM_API_BASE = "https://api.zoom.us/v2"
ZOOM_OAUTH_REVOKE_URL = "https://zoom.us/oauth/revoke"

# Defensive timeout for outbound Zoom API calls. See note in recall.py.
_HTTPX_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_DROPPED_AT = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TOKEN_EXPIRY_BUFFER = timedelta(minutes=5)
# Surfaces an unexpected disconnect to the doctor on next app load. 7 days
# is enough for the doctor to come back from a weekend off and still see
# the alert; if they never come back, the flag self-cleans.
_REVOKED_FLAG_TTL = timedelta(days=7)

ZoomOperation = Literal[
    "delete_meeting",
    "get_meeting",
    "get_user_meetings",
    "get_user_profile",
    "get_obf_token",
    "refresh_token",
    "revoke_token",
]


def zoom_revoked_redis_key(doctor_id: str) -> str:
    return f"doctor:{doctor_id}:zoom_revoked"


class ZoomIntegrationInvalid(Exception):
    """Raised when the doctor's Zoom OAuth grant is no longer valid.

    Indicates that Zoom returned ``invalid_grant`` on a refresh — almost
    always because the user revoked the app from marketplace.zoom.us, or
    the refresh_token was rotated by a parallel refresh. The integration
    row has been removed; callers should treat the doctor as not connected
    and skip Zoom-dependent work cleanly instead of bubbling a 500.
    """


def zoom_integration_is_active(integration: DoctorVideoIntegration) -> bool:
    """True when the row still holds usable OAuth credentials."""
    return bool(integration.refresh_token)


def get_zoom_integration_row(doctor: Doctor) -> DoctorVideoIntegration | None:
    """Return the Zoom integration row if present, including inactive rows."""
    if doctor.deleted_at is not None:
        return None
    return DoctorVideoIntegration.get(doctor_id=doctor.id, provider=VideoProvider.zoom)


def get_zoom_integration(doctor: Doctor) -> DoctorVideoIntegration | None:
    integration = get_zoom_integration_row(doctor)
    if integration is None or not zoom_integration_is_active(integration):
        return None
    return integration


def zoom_connection_state(
    doctor: Doctor,
) -> Literal["missing", "connected", "dropped", "incomplete"]:
    try:
        row = get_zoom_integration_row(doctor)
    except DecryptionError:
        return "incomplete"
    if row is None:
        return "missing"
    if row.access_token and row.refresh_token:
        return "connected"
    if (
        not row.refresh_token
        and not row.access_token
        and row.token_expires_at == _DROPPED_AT
    ):
        return "dropped"
    return "incomplete"


def _basic_auth_header() -> str:
    credentials = f"{ZOOM_CLIENT_ID}:{ZOOM_CLIENT_SECRET}"
    return "Basic " + base64.b64encode(credentials.encode()).decode()


def _get_doctor_token(
    integration: DoctorVideoIntegration, *, force: bool = False
) -> str:
    """Return a valid access token for this integration, refreshing if needed.

    Refreshes proactively if the token expires within 5 minutes, or immediately
    when force=True (e.g. after a 401 response).
    """
    now = datetime.now(timezone.utc)

    # token_expires_at may be naive or aware depending on DB driver
    expires_at = integration.token_expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if (
        not force
        and integration.access_token
        and expires_at > now + _TOKEN_EXPIRY_BUFFER
    ):
        return integration.access_token

    provider_user_id = integration.provider_user_id
    with get_session() as session:
        # Zoom rotates refresh tokens. Only one worker may exchange this row's
        # token at a time. Disconnect and the OAuth callback can still proceed.
        session.exec(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(f"zoom-refresh:{integration.id}", 0)
                )
            )
        ).one()
        lookup = (
            select(DoctorVideoIntegration)
            .where(col(DoctorVideoIntegration.id) == integration.id)
            .execution_options(populate_existing=True)
        )

        current = session.exec(lookup).one_or_none()
        if (
            current is None
            or not current.refresh_token
            or current.provider_user_id != provider_user_id
        ):
            raise ZoomIntegrationInvalid("Zoom connection changed before refresh")
        original_grant = (
            current.access_token,
            current.refresh_token,
            current.token_expires_at,
        )
        if (
            current.access_token
            and current.token_expires_at
            > datetime.now(timezone.utc) + _TOKEN_EXPIRY_BUFFER
            and (not force or current.access_token != integration.access_token)
        ):
            # A preceding worker already renewed the token for this Zoom user.
            (
                integration.access_token,
                integration.refresh_token,
                integration.token_expires_at,
            ) = original_grant
            return current.access_token
        with httpx.Client(timeout=_HTTPX_TIMEOUT) as client:
            response = client.post(
                ZOOM_OAUTH_TOKEN_URL,
                headers={"Authorization": _basic_auth_header()},
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": current.refresh_token,
                },
            )

        if not response.is_success:
            log.warning(
                "zoom token refresh failed",
                doctor_ref=provider_log_ref(str(integration.doctor_id)),
                operation="refresh_token",
                status="failed",
                provider_status=response.status_code,
            )
        error_code = None
        if response.status_code in (400, 401):
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                error_code = body.get("error")
                if (
                    error_code == "invalid_request"
                    and body.get("reason") == "Invalid Token!"
                ):
                    error_code = "invalid_token"

        if not response.is_success and error_code not in (
            "invalid_grant",
            "invalid_token",
        ):
            # An outage, throttling, or client configuration error says nothing
            # about this doctor's grant. The next caller can retry the same token.
            response.raise_for_status()

        current = session.exec(lookup.with_for_update()).one_or_none()
        if (
            current is None
            or current.provider_user_id != provider_user_id
            or (current.access_token, current.refresh_token, current.token_expires_at)
            != original_grant
        ):
            raise ZoomIntegrationInvalid("Zoom connection changed during refresh")
        if response.is_success:
            data = response.json()
            current.access_token = data["access_token"]
            current.refresh_token = data["refresh_token"]
            current.token_expires_at = now + timedelta(seconds=data["expires_in"])
            # The caller may immediately force another refresh after a 401.
            integration.access_token = current.access_token
            integration.refresh_token = current.refresh_token
            integration.token_expires_at = current.token_expires_at
        elif error_code == "invalid_grant":
            session.delete(current)
        else:
            current.access_token = current.refresh_token = ""
            current.token_expires_at = _DROPPED_AT
        session.commit()

    if not response.is_success:
        get_redis().set(
            zoom_revoked_redis_key(str(integration.doctor_id)),
            "1",
            ex=_REVOKED_FLAG_TTL,
        )
        if error_code == "invalid_grant":
            raise ZoomIntegrationInvalid("Zoom OAuth grant was revoked")
        response.raise_for_status()

    log.info(
        "zoom token refreshed",
        doctor_ref=provider_log_ref(str(integration.doctor_id)),
        operation="refresh_token",
        status="succeeded",
        provider_status=response.status_code,
    )
    return integration.access_token


def _zoom_request(
    method: str,
    path: str,
    *,
    integration: DoctorVideoIntegration,
    operation: ZoomOperation,
    params: dict | None = None,
) -> httpx.Response:
    """Make an authenticated Zoom API request, retrying once on 401 with a fresh token."""
    token = _get_doctor_token(integration)

    with httpx.Client(timeout=_HTTPX_TIMEOUT) as client:
        response = client.request(
            method,
            f"{ZOOM_API_BASE}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
        )

    if response.status_code == httpx.codes.UNAUTHORIZED:
        log.info(
            "zoom token rejected, refreshing",
            doctor_ref=provider_log_ref(str(integration.doctor_id)),
            operation=operation,
            status="retrying",
            provider_status=response.status_code,
            error_type="unauthorized",
        )
        token = _get_doctor_token(integration, force=True)
        with httpx.Client(timeout=_HTTPX_TIMEOUT) as client:
            response = client.request(
                method,
                f"{ZOOM_API_BASE}{path}",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )

    if not response.is_success:
        log.warning(
            "zoom provider request failed",
            doctor_ref=provider_log_ref(str(integration.doctor_id)),
            operation=operation,
            status="failed",
            provider_status=response.status_code,
            error_type="provider_http_error",
        )
    return response


def _zoom_get(
    path: str,
    *,
    integration: DoctorVideoIntegration,
    operation: ZoomOperation,
    params: dict | None = None,
) -> dict:
    response = _zoom_request(
        "GET", path, integration=integration, operation=operation, params=params
    )
    response.raise_for_status()
    return response.json()


def revoke_token(doctor: Doctor) -> None:
    """Revoke the doctor's Zoom OAuth token (when present) and delete any row.

    Idempotent: missing or already-inactive rows succeed without error. Active
    rows also attempt remote revocation after local deletion.
    Errors from Zoom are logged but do not raise — the token may already be
    invalid.
    """
    if doctor.deleted_at is not None:
        return

    # Claim the row once, including one with unreadable credentials. A retry
    # or a slow provider response cannot delete a subsequent reconnection.
    with get_session() as session:
        ciphertext = session.execute(
            delete(DoctorVideoIntegration)
            .where(
                col(DoctorVideoIntegration.doctor_id) == doctor.id,
                col(DoctorVideoIntegration.provider) == VideoProvider.zoom,
            )
            .returning(type_coerce(col(DoctorVideoIntegration.refresh_token), String))
        ).scalar_one_or_none()
        session.commit()

    if ciphertext is None:
        return
    try:
        refresh_token = decrypt_value(ciphertext)
        if not refresh_token:
            return
        with httpx.Client(timeout=_HTTPX_TIMEOUT) as client:
            response = client.post(
                ZOOM_OAUTH_REVOKE_URL,
                headers={"Authorization": _basic_auth_header()},
                data={"token": refresh_token},
            )
    except (httpx.RequestError, DecryptionError):
        log.warning(
            "zoom revoke could not be completed after local disconnect",
            doctor_ref=provider_log_ref(str(doctor.id)),
            operation="revoke_token",
            status="failed",
        )
        return

    if not response.is_success:
        log.warning(
            "zoom token revoke returned error",
            doctor_ref=provider_log_ref(str(doctor.id)),
            operation="revoke_token",
            status="failed",
            provider_status=response.status_code,
            error_type="provider_http_error",
        )
    else:
        log.info(
            "zoom token revoked",
            doctor_ref=provider_log_ref(str(doctor.id)),
            operation="revoke_token",
            status="succeeded",
            provider_status=response.status_code,
        )


def get_obf_token(doctor: Doctor, meeting_id: str) -> str:
    integration = get_zoom_integration(doctor)
    if integration is None:
        raise ZoomIntegrationInvalid("doctor has no Zoom integration")

    data = _zoom_get(
        "/users/me/token",
        integration=integration,
        operation="get_obf_token",
        params={"type": "onbehalf", "meeting_id": meeting_id},
    )
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ValueError("Zoom did not return a usable OBF token")

    log.info(
        "zoom OBF token obtained",
        doctor_ref=provider_log_ref(str(doctor.id)),
        operation="get_obf_token",
        status="succeeded",
    )
    return token


def get_user_display_name(doctor: Doctor) -> str:
    integration = get_zoom_integration(doctor)
    assert integration, "doctor has no zoom integration"

    data = _zoom_get(
        f"/users/{integration.provider_user_id}",
        integration=integration,
        operation="get_user_profile",
    )
    return (
        f"{data.get('first_name', '')} {data.get('last_name', '')}".strip()
        or data.get("email", "")
    )


def get_meeting(doctor: Doctor, meeting_id: str) -> dict:
    integration = get_zoom_integration(doctor)
    assert integration, "doctor has no zoom integration"

    return _zoom_get(
        f"/meetings/{meeting_id}",
        integration=integration,
        operation="get_meeting",
    )


def get_meeting_join_url(doctor: Doctor, meeting_id: str) -> str:
    return get_meeting(doctor, meeting_id)["join_url"]


def get_user_meetings(doctor: Doctor) -> list[dict]:
    """Fetch upcoming and active meetings for the authenticated doctor.

    Zoom removes a meeting from ``upcoming`` after it starts. Fetch ``live`` as
    well so a meeting that begins before the next local sync still reaches the
    schedule. A meeting can briefly appear in both lists, so merge by provider
    ID and let the live payload refresh any overlapping fields.
    """
    integration = get_zoom_integration(doctor)
    assert integration, "doctor has no zoom integration"

    meetings_by_id: dict[str, dict] = {}
    for meeting_type in ("upcoming", "live"):
        data = _zoom_get(
            f"/users/{integration.provider_user_id}/meetings",
            integration=integration,
            operation="get_user_meetings",
            params={"type": meeting_type, "page_size": "100"},
        )
        for meeting in data.get("meetings", []):
            meeting_id = str(meeting["id"])
            meetings_by_id[meeting_id] = {
                **meetings_by_id.get(meeting_id, {}),
                **meeting,
            }

    meetings = list(meetings_by_id.values())
    log.info(
        "zoom meetings fetched",
        doctor_ref=provider_log_ref(str(doctor.id)),
        operation="get_user_meetings",
        status="succeeded",
        count=len(meetings),
    )
    return meetings


def delete_meeting(doctor: Doctor, zoom_meeting_id: str) -> None:
    """Cancel a Zoom meeting by ID."""
    integration = get_zoom_integration(doctor)
    assert integration, "doctor has no zoom integration"

    response = _zoom_request(
        "DELETE",
        f"/meetings/{zoom_meeting_id}",
        integration=integration,
        operation="delete_meeting",
    )
    response.raise_for_status()
    log.info(
        "zoom meeting deleted",
        doctor_ref=provider_log_ref(str(doctor.id)),
        meeting_ref=provider_log_ref(zoom_meeting_id),
        operation="delete_meeting",
        status="succeeded",
        provider_status=response.status_code,
    )
