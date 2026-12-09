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


def test_production_everyone_on_opens_toolkit(monkeypatch):
    monkeypatch.setattr(gate, "is_staging", lambda: False)
    monkeypatch.setattr(gate, "is_production", lambda: True)
    monkeypatch.setattr(gate, "REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE", True)

    assert reference_toolkit_enabled_for("pilot-a@example.test") is True
    assert reference_toolkit_enabled_for("stranger@example.com") is True


def test_production_off_switch_restores_empty_list(monkeypatch):
    monkeypatch.setattr(gate, "is_staging", lambda: False)
    monkeypatch.setattr(gate, "is_production", lambda: True)
    monkeypatch.setattr(gate, "REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE", False)
    monkeypatch.setattr(
        gate,
        "STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS",
        frozenset({email_digest("pilot-a@example.test")}),
    )

    assert gate.PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS == frozenset()
    assert reference_toolkit_enabled_for("pilot-a@example.test") is False
    assert reference_toolkit_enabled_for("stranger@example.com") is False


def test_synthetic_emails_are_not_in_staging_cohort(monkeypatch):
    monkeypatch.setattr(gate, "is_staging", lambda: True)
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


def test_everyone_on_defaults_true_in_source():
    from pathlib import Path

    text = Path(gate.__file__).read_text()
    assert 'default=True' in text
    assert "REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE" in text
