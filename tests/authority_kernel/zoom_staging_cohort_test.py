"""Staging Zoom cohort stays narrow; production everyone-on with list fallback."""

import pytest

from app.services import zoom_webhooks
from app.services.email_allowlist import email_digest

OWNER_DIGEST = "98b2d6355547e19446f010500cfb3df8ce41f89f7df64c885422a9cca7303971"
SYNTHETIC_OWNER = "pilot-owner@example.test"
SYNTHETIC_EXTRAS = ("pilot-a@example.test", "pilot-b@example.test")

LAB_EMAILS = (
    "scribe-lab-a+clerk_test@cosmaneura.com",
    "scribe-lab-b+clerk_test@cosmaneura.com",
)


@pytest.mark.parametrize("email", LAB_EMAILS)
def test_lab_accounts_are_staging_only(monkeypatch, email):
    monkeypatch.setattr(zoom_webhooks, "is_staging", lambda: True)
    monkeypatch.setattr(zoom_webhooks, "is_production", lambda: False)
    assert zoom_webhooks.zoom_bot_email_allowed(email)
    assert zoom_webhooks.zoom_bot_email_allowed(f" {email.upper()} ")
    monkeypatch.setattr(zoom_webhooks, "is_staging", lambda: False)
    monkeypatch.setattr(zoom_webhooks, "is_production", lambda: True)
    assert not zoom_webhooks.zoom_bot_email_allowed(email)


def test_staging_preserves_reviewer_and_denies_every_other_account(monkeypatch):
    monkeypatch.setattr(zoom_webhooks, "is_staging", lambda: True)
    monkeypatch.setattr(zoom_webhooks, "is_production", lambda: False)
    assert zoom_webhooks.STAGING_ZOOM_EMAILS == frozenset(
        ("zoom-reviewer@cosmaneura.com", *LAB_EMAILS)
    )
    assert zoom_webhooks.zoom_bot_email_allowed("zoom-reviewer@cosmaneura.com")
    for email in (
        None,
        "",
        "scribe-lab-c+clerk_test@cosmaneura.com",
        "scribe-lab-a+clerk_test@cosmaneura.com.invalid",
        "unknown@example.com",
        SYNTHETIC_OWNER,
    ):
        assert not zoom_webhooks.zoom_bot_email_allowed(email)


def _production(monkeypatch, *, open_for_everyone: bool = True):
    monkeypatch.setattr(zoom_webhooks, "is_staging", lambda: False)
    monkeypatch.setattr(zoom_webhooks, "is_production", lambda: True)
    monkeypatch.setattr(
        zoom_webhooks, "ZOOM_PROD_OPEN_FOR_EVERYONE", open_for_everyone
    )


def test_production_everyone_on_allows_any_account_except_staging_only(
    monkeypatch,
):
    _production(monkeypatch, open_for_everyone=True)
    assert zoom_webhooks.zoom_bot_email_allowed("new-signup@example.test")
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_OWNER)
    assert zoom_webhooks.zoom_bot_email_allowed("random@example.test")
    assert not zoom_webhooks.zoom_bot_email_allowed("zoom-reviewer@cosmaneura.com")
    for email in LAB_EMAILS:
        assert not zoom_webhooks.zoom_bot_email_allowed(email)
    assert not zoom_webhooks.zoom_bot_email_allowed(None)
    assert not zoom_webhooks.zoom_bot_email_allowed("")


def test_production_built_in_entry_is_allowed_when_everyone_off(monkeypatch):
    _production(monkeypatch, open_for_everyone=False)
    monkeypatch.setattr(
        zoom_webhooks,
        "PROD_ZOOM_EMAIL_DIGESTS",
        frozenset({email_digest(SYNTHETIC_OWNER)}),
    )
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_OWNER)
    assert zoom_webhooks.zoom_bot_email_allowed(f" {SYNTHETIC_OWNER.upper()} ")
    assert not zoom_webhooks.zoom_bot_email_allowed("zoom-reviewer@cosmaneura.com")
    assert not zoom_webhooks.zoom_bot_email_allowed("unknown@example.com")


def test_production_off_switch_restores_exactly_one_account_when_extras_unset(
    monkeypatch,
):
    """Off switch restores today's cut; never an empty grant of 'nobody'."""
    _production(monkeypatch, open_for_everyone=False)
    assert zoom_webhooks.PROD_ZOOM_EMAIL_DIGESTS == frozenset({OWNER_DIGEST})
    assert zoom_webhooks.ZOOM_PROD_EXTRA_EMAIL_DIGESTS == frozenset()
    assert zoom_webhooks.production_zoom_fallback_digests() == frozenset(
        {OWNER_DIGEST}
    )
    for email in (*SYNTHETIC_EXTRAS, SYNTHETIC_OWNER, None, ""):
        assert not zoom_webhooks.zoom_bot_email_allowed(email)


def test_production_off_switch_config_adds_exactly_the_listed_accounts(
    monkeypatch,
):
    _production(monkeypatch, open_for_everyone=False)
    monkeypatch.setattr(
        zoom_webhooks,
        "ZOOM_PROD_EXTRA_EMAIL_DIGESTS",
        frozenset(email_digest(email) for email in SYNTHETIC_EXTRAS),
    )
    for email in SYNTHETIC_EXTRAS:
        assert zoom_webhooks.zoom_bot_email_allowed(email)
        assert zoom_webhooks.zoom_bot_email_allowed(f" {email.upper()} ")
    assert not zoom_webhooks.zoom_bot_email_allowed("pilot-c@example.test")
    assert not zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_OWNER)
    assert not zoom_webhooks.zoom_bot_email_allowed(None)
    assert not zoom_webhooks.zoom_bot_email_allowed("")


def test_production_config_does_not_widen_staging(monkeypatch):
    monkeypatch.setattr(zoom_webhooks, "is_staging", lambda: True)
    monkeypatch.setattr(zoom_webhooks, "is_production", lambda: False)
    monkeypatch.setattr(zoom_webhooks, "ZOOM_PROD_OPEN_FOR_EVERYONE", True)
    monkeypatch.setattr(
        zoom_webhooks,
        "ZOOM_PROD_EXTRA_EMAIL_DIGESTS",
        frozenset(email_digest(email) for email in SYNTHETIC_EXTRAS),
    )
    for email in SYNTHETIC_EXTRAS:
        assert not zoom_webhooks.zoom_bot_email_allowed(email)


def test_list_members_never_lose_access_when_everyone_on_or_off(monkeypatch):
    """Mixed-version / rollback safety: allowlist members stay allowed."""
    _production(monkeypatch, open_for_everyone=False)
    monkeypatch.setattr(
        zoom_webhooks,
        "PROD_ZOOM_EMAIL_DIGESTS",
        frozenset({email_digest(SYNTHETIC_OWNER)}),
    )
    monkeypatch.setattr(
        zoom_webhooks,
        "ZOOM_PROD_EXTRA_EMAIL_DIGESTS",
        frozenset({email_digest(SYNTHETIC_EXTRAS[0])}),
    )
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_OWNER)
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_EXTRAS[0])

    monkeypatch.setattr(zoom_webhooks, "ZOOM_PROD_OPEN_FOR_EVERYONE", True)
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_OWNER)
    assert zoom_webhooks.zoom_bot_email_allowed(SYNTHETIC_EXTRAS[0])
    assert zoom_webhooks.zoom_bot_email_allowed("another@example.test")
