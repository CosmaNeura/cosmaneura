"""Mixed-version and rollback contracts for Zoom everyone-on.

New backend + old web, and old backend + new web, must never shrink access for
accounts that today's allowlist already grants. Synthetic data only.
"""

from app.services import zoom_webhooks
from app.services.email_allowlist import email_digest

SYNTHETIC_OWNER = "pilot-owner@example.test"
SYNTHETIC_EXTRA = "pilot-a@example.test"
NEW_ACCOUNT = "new-signup@example.test"


def _production(monkeypatch, *, open_for_everyone: bool):
    monkeypatch.setattr(zoom_webhooks, "is_staging", lambda: False)
    monkeypatch.setattr(zoom_webhooks, "is_production", lambda: True)
    monkeypatch.setattr(
        zoom_webhooks, "ZOOM_PROD_OPEN_FOR_EVERYONE", open_for_everyone
    )
    monkeypatch.setattr(
        zoom_webhooks,
        "PROD_ZOOM_EMAIL_DIGESTS",
        frozenset({email_digest(SYNTHETIC_OWNER)}),
    )
    monkeypatch.setattr(
        zoom_webhooks,
        "ZOOM_PROD_EXTRA_EMAIL_DIGESTS",
        frozenset({email_digest(SYNTHETIC_EXTRA)}),
    )


def test_new_backend_everyone_on_keeps_list_members_and_adds_others(monkeypatch):
    """New backend: list members stay allowed; new accounts gain access."""
    _production(monkeypatch, open_for_everyone=True)
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_OWNER)
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_EXTRA)
    assert zoom_webhooks.zoom_bot_email_allowed(NEW_ACCOUNT)


def test_old_backend_behavior_via_off_switch_keeps_list_only(monkeypatch):
    """Old backend ≈ everyone-off: today's list exactly, never nobody."""
    _production(monkeypatch, open_for_everyone=False)
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_OWNER)
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_EXTRA)
    assert not zoom_webhooks.zoom_bot_email_allowed(NEW_ACCOUNT)
    assert zoom_webhooks.production_zoom_fallback_digests() == frozenset(
        {
            email_digest(SYNTHETIC_OWNER),
            email_digest(SYNTHETIC_EXTRA),
        }
    )


def test_rollback_off_switch_restores_today_without_empty_grant(monkeypatch):
    _production(monkeypatch, open_for_everyone=True)
    assert zoom_webhooks.zoom_bot_email_allowed(NEW_ACCOUNT)
    monkeypatch.setattr(zoom_webhooks, "ZOOM_PROD_OPEN_FOR_EVERYONE", False)
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_OWNER)
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_EXTRA)
    assert not zoom_webhooks.zoom_bot_email_allowed(NEW_ACCOUNT)
