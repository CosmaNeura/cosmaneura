"""Pure unit coverage for sticky denial vs positive consent clearing."""

from datetime import UTC, datetime, timedelta

import pytest

from app.services.zoom_capture_bindings import resolve_projected_terminal_status
from app.services.zoom_unused_capture_mount import grounded_zoom_source_terminal_ok

T0 = datetime(2026, 10, 26, 20, 21, 43, tzinfo=UTC)
T1 = T0 + timedelta(seconds=1)
T2 = T0 + timedelta(seconds=2)


@pytest.mark.parametrize(
    ("previous", "incoming", "previous_at", "incoming_at", "expected"),
    [
        (None, "permission_denied", None, T0, "permission_denied"),
        (None, "ended", None, T0, "ended"),
        (None, "failed", None, T0, "failed"),
        ("permission_denied", "permission_denied", T0, T1, "permission_denied"),
        # Genuine denial stays sticky against later call_ended / done.
        ("permission_denied", "ended", T0, T1, "permission_denied"),
        ("permission_denied", "failed", T0, T1, "permission_denied"),
        # Positive consent clears only when incoming stamp is strictly newer.
        ("permission_denied", "recording_permission_allowed", T0, T1, None),
        ("permission_denied", "in_call_recording", T0, T1, None),
        # Fail closed: missing, equal, or older stamps do not clear.
        (
            "permission_denied",
            "recording_permission_allowed",
            T0,
            T0,
            "permission_denied",
        ),
        ("permission_denied", "in_call_recording", T1, T0, "permission_denied"),
        (
            "permission_denied",
            "recording_permission_allowed",
            None,
            T1,
            "permission_denied",
        ),
        ("permission_denied", "in_call_recording", T0, None, "permission_denied"),
        (None, "recording_permission_allowed", None, T0, None),
        ("ended", "recording_permission_allowed", T0, T1, "ended"),
        ("failed", "in_call_recording", T0, T1, "failed"),
        # Late denial must not overwrite a completed outcome.
        ("ended", "permission_denied", T0, T1, "ended"),
        ("ended", "ended", T0, T1, "ended"),
        ("ended", "failed", T0, T1, "failed"),
        ("failed", "ended", T0, T1, "failed"),
        ("failed", "permission_denied", T0, T1, "failed"),
        ("failed", "failed", T0, T1, "failed"),
    ],
)
def test_resolve_projected_terminal_status(
    previous, incoming, previous_at, incoming_at, expected
):
    assert (
        resolve_projected_terminal_status(
            previous,
            incoming,
            previous_updated_at=previous_at,
            incoming_updated_at=incoming_at,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("terminal_status", "recording_digest", "expected"),
    [
        (None, "d" * 64, True),
        ("ended", "d" * 64, True),
        # Mid-call revocation after recording started still blocks.
        ("permission_denied", "d" * 64, False),
        ("failed", "d" * 64, False),
        ("permission_denied", None, False),
        ("ended", None, False),
        (None, None, False),
    ],
)
def test_grounded_zoom_source_terminal_ok(terminal_status, recording_digest, expected):
    assert (
        grounded_zoom_source_terminal_ok(terminal_status, recording_digest) is expected
    )
