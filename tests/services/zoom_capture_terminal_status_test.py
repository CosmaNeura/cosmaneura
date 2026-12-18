"""Pure unit coverage for provisional Zoom consent denial projection."""

import pytest

from app.services.zoom_capture_bindings import resolve_projected_terminal_status
from app.services.zoom_unused_capture_mount import grounded_zoom_source_terminal_ok


@pytest.mark.parametrize(
    ("previous", "incoming", "expected"),
    [
        (None, "permission_denied", "permission_denied"),
        (None, "ended", "ended"),
        (None, "failed", "failed"),
        ("permission_denied", "permission_denied", "permission_denied"),
        ("permission_denied", "ended", "ended"),
        ("permission_denied", "failed", "failed"),
        ("ended", "permission_denied", "ended"),
        ("ended", "ended", "ended"),
        ("ended", "failed", "failed"),
        ("failed", "ended", "failed"),
        ("failed", "permission_denied", "failed"),
        ("failed", "failed", "failed"),
    ],
)
def test_resolve_projected_terminal_status(previous, incoming, expected):
    assert resolve_projected_terminal_status(previous, incoming) == expected


@pytest.mark.parametrize(
    ("terminal_status", "recording_digest", "expected"),
    [
        (None, "d" * 64, True),
        ("ended", "d" * 64, True),
        ("permission_denied", "d" * 64, True),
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
