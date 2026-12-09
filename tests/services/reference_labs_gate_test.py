import runpy

import app.services.reference_labs_gate as labs
import app.services.reference_toolkit_gate as toolkit


def test_lab_latch_does_not_disable_other_reference_tools(monkeypatch):
    monkeypatch.setattr(labs, "REFERENCE_LABS_ENABLED", False)
    monkeypatch.setattr(toolkit, "is_staging", lambda: True)
    assert toolkit.reference_toolkit_enabled_for("john@cosmaneura.com")
    assert not labs.reference_labs_enabled_for("john@cosmaneura.com")


def test_lab_activation_does_not_expand_existing_cohort(monkeypatch):
    monkeypatch.setattr(labs, "REFERENCE_LABS_ENABLED", True)
    monkeypatch.setattr(labs, "is_staging", lambda: True)
    monkeypatch.setattr(labs, "is_production", lambda: False)
    assert labs.reference_labs_enabled_for("JOHN@cosmaneura.com")
    assert not labs.reference_labs_enabled_for("unlisted@example.com")
    assert not labs.reference_labs_enabled_for(None)


def test_labs_stay_off_while_toolkit_is_open_for_everyone(monkeypatch):
    """Toolkit everyone-on must not open Labs when the Labs latch is off."""
    monkeypatch.setattr(labs, "REFERENCE_LABS_ENABLED", False)
    monkeypatch.setattr(labs, "is_staging", lambda: False)
    monkeypatch.setattr(labs, "is_production", lambda: True)
    monkeypatch.setattr(toolkit, "is_staging", lambda: False)
    monkeypatch.setattr(toolkit, "is_production", lambda: True)
    monkeypatch.setattr(toolkit, "REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE", True)

    assert toolkit.reference_toolkit_enabled_for("stranger@example.com")
    assert not labs.reference_labs_enabled_for("stranger@example.com")
    assert not labs.reference_labs_enabled_for("john@cosmaneura.com")


def test_labs_on_only_with_own_switch_ignores_toolkit_everyone_on(monkeypatch):
    """With Labs on, production still uses the empty explicit list — not everyone-on."""
    monkeypatch.setattr(labs, "REFERENCE_LABS_ENABLED", True)
    monkeypatch.setattr(labs, "is_staging", lambda: False)
    monkeypatch.setattr(labs, "is_production", lambda: True)
    monkeypatch.setattr(toolkit, "is_staging", lambda: False)
    monkeypatch.setattr(toolkit, "is_production", lambda: True)
    monkeypatch.setattr(toolkit, "REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE", True)

    assert toolkit.reference_toolkit_enabled_for("stranger@example.com")
    # Own switch is on, but prod Labs cohort is empty — still off for strangers.
    assert not labs.reference_labs_enabled_for("stranger@example.com")
    assert not labs.reference_labs_enabled_for("john@cosmaneura.com")


def test_labs_own_switch_off_keeps_staging_cohort_closed(monkeypatch):
    monkeypatch.setattr(labs, "REFERENCE_LABS_ENABLED", False)
    monkeypatch.setattr(labs, "is_staging", lambda: True)
    monkeypatch.setattr(labs, "is_production", lambda: False)
    assert not labs.reference_labs_enabled_for("john@cosmaneura.com")


def test_labs_default_off_with_release_switch_unset(monkeypatch):
    monkeypatch.delenv("REFERENCE_LABS_ENABLED", raising=False)
    assert runpy.run_path(labs.__file__)["REFERENCE_LABS_ENABLED"] is False
