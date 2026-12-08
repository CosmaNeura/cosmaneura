import app.services.reference_toolkit_gate as gate
from app.services.email_allowlist import email_digest
from app.services.reference_toolkit_gate import reference_toolkit_enabled_for


def test_dev_and_test_are_ungated():
    assert reference_toolkit_enabled_for("anyone@example.com") is True


def test_missing_email_is_blocked():
    assert reference_toolkit_enabled_for(None) is False
    assert reference_toolkit_enabled_for("") is False


def test_staging_allows_only_pilot_cohort(monkeypatch):
    # Synthetic cohort: the real entries are stored as digests, not addresses.
    monkeypatch.setattr(gate, "is_staging", lambda: True)
    monkeypatch.setattr(
        gate,
        "STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS",
        frozenset(
            email_digest(email)
            for email in ("pilot-a@example.test", "pilot-b@example.test")
        ),
    )

    assert reference_toolkit_enabled_for("pilot-a@example.test") is True
    assert reference_toolkit_enabled_for("PILOT-B@example.test") is True
    assert reference_toolkit_enabled_for("stranger@example.com") is False


def test_production_is_locked_until_pilot_validates(monkeypatch):
    monkeypatch.setattr(gate, "is_production", lambda: True)
    monkeypatch.setattr(
        gate,
        "STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS",
        frozenset({email_digest("pilot-a@example.test")}),
    )

    assert reference_toolkit_enabled_for("pilot-a@example.test") is False


def test_synthetic_emails_are_not_in_any_environment_cohort(monkeypatch):
    monkeypatch.setattr(gate, "is_staging", lambda: True)
    assert reference_toolkit_enabled_for("pilot-a@example.test") is False

    monkeypatch.setattr(gate, "is_staging", lambda: False)
    monkeypatch.setattr(gate, "is_production", lambda: True)
    assert reference_toolkit_enabled_for("pilot-a@example.test") is False


def test_cohorts_are_one_way_digests_and_match_case_insensitively(monkeypatch):
    assert len(gate.STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS) == 4
    assert all(len(d) == 64 for d in gate.STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS)

    monkeypatch.setattr(gate, "is_staging", lambda: True)
    monkeypatch.setattr(
        gate,
        "STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS",
        frozenset({email_digest("pilot-a@example.test")}),
    )
    assert reference_toolkit_enabled_for("Pilot-A@Example.Test") is True
    assert reference_toolkit_enabled_for("pilot-b@example.test") is False
