"""Entitlement gate copy branches — status code and access decision unchanged."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import HTTPException, Request, status

from app.routes.dependencies import practice_gate
from app.routes.dependencies.practice_gate import EntitlementDenialCopy
from app.services.doctor_access import DoctorAccessDecision

from app.models.doctor import Doctor


class TestEntitlementDenialCopy:
    @staticmethod
    def test_setup_pending_when_billing_off_or_never_started() -> None:
        assert (
            EntitlementDenialCopy.is_setup_pending(
                billing_enabled=False,
                subscription_status=None,
                trial_ends_at=None,
            )
            is True
        )
        assert (
            EntitlementDenialCopy.is_setup_pending(
                billing_enabled=True,
                subscription_status=None,
                trial_ends_at=None,
            )
            is True
        )
        assert (
            EntitlementDenialCopy.is_setup_pending(
                billing_enabled=False,
                subscription_status=None,
                trial_ends_at=datetime.now(timezone.utc) - timedelta(days=1),
            )
            is True
        )

    @staticmethod
    def test_lapsed_when_trial_or_subscription_projection_exists() -> None:
        assert (
            EntitlementDenialCopy.is_setup_pending(
                billing_enabled=True,
                subscription_status=None,
                trial_ends_at=datetime.now(timezone.utc) - timedelta(days=1),
            )
            is False
        )
        assert (
            EntitlementDenialCopy.is_setup_pending(
                billing_enabled=False,
                subscription_status="past_due",
                trial_ends_at=None,
            )
            is False
        )
        assert (
            EntitlementDenialCopy.is_setup_pending(
                billing_enabled=True,
                subscription_status="canceled",
                trial_ends_at=datetime.now(timezone.utc) - timedelta(days=30),
            )
            is False
        )

    @staticmethod
    def test_detail_branches_keep_distinct_wording() -> None:
        setup = EntitlementDenialCopy.detail(
            billing_enabled=False,
            subscription_status=None,
            trial_ends_at=None,
        )
        checkout = EntitlementDenialCopy.detail(
            billing_enabled=True,
            subscription_status=None,
            trial_ends_at=None,
            checkout_required=True,
        )
        checkout_billing_off = EntitlementDenialCopy.detail(
            billing_enabled=False,
            subscription_status=None,
            trial_ends_at=None,
            checkout_required=True,
        )
        lapsed = EntitlementDenialCopy.detail(
            billing_enabled=True,
            subscription_status=None,
            trial_ends_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        assert setup == EntitlementDenialCopy.SETUP_PENDING
        assert "isn't open yet" in setup
        assert "finish setup" in setup
        assert "free trial has ended" not in setup
        assert checkout == EntitlementDenialCopy.CHECKOUT_REQUIRED
        assert "start your 14-day trial" in checkout.lower()
        assert "isn't open yet" not in checkout
        assert checkout_billing_off == EntitlementDenialCopy.SETUP_PENDING
        assert "isn't open yet" in checkout_billing_off
        assert "start your 14-day trial" not in checkout_billing_off.lower()
        assert lapsed == EntitlementDenialCopy.LAPSED
        assert "free trial has ended" in lapsed
        assert setup != lapsed
        assert checkout != setup
        assert checkout != lapsed

    @staticmethod
    def test_for_doctor_uses_checkout_copy_only_when_marked_and_never_started(
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        checkout_practice = SimpleNamespace(
            checkout_required_at=datetime.now(timezone.utc),
            subscription_status=None,
            trial_ends_at=None,
        )
        managed_practice = SimpleNamespace(
            checkout_required_at=None,
            subscription_status=None,
            trial_ends_at=None,
        )
        lapsed_checkout = SimpleNamespace(
            checkout_required_at=datetime.now(timezone.utc),
            subscription_status=None,
            trial_ends_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        doctor = cast(Doctor, SimpleNamespace(id="doctor_synthetic_copy"))

        monkeypatch.setattr(
            practice_gate.PracticeMember,
            "get",
            lambda **_kwargs: SimpleNamespace(practice_id="practice_synthetic"),
        )
        monkeypatch.setattr(
            "app.configuration.stripe.stripe_billing_configured",
            lambda: True,
        )

        monkeypatch.setattr(
            practice_gate.Practice,
            "get",
            lambda **_kwargs: checkout_practice,
        )
        assert (
            EntitlementDenialCopy.for_doctor(doctor)
            == EntitlementDenialCopy.CHECKOUT_REQUIRED
        )

        monkeypatch.setattr(
            "app.configuration.stripe.stripe_billing_configured",
            lambda: False,
        )
        assert (
            EntitlementDenialCopy.for_doctor(doctor)
            == EntitlementDenialCopy.SETUP_PENDING
        )

        monkeypatch.setattr(
            "app.configuration.stripe.stripe_billing_configured",
            lambda: True,
        )
        monkeypatch.setattr(
            practice_gate.Practice,
            "get",
            lambda **_kwargs: managed_practice,
        )
        assert (
            EntitlementDenialCopy.for_doctor(doctor)
            == EntitlementDenialCopy.SETUP_PENDING
        )

        monkeypatch.setattr(
            practice_gate.Practice,
            "get",
            lambda **_kwargs: lapsed_checkout,
        )
        assert EntitlementDenialCopy.for_doctor(doctor) == EntitlementDenialCopy.LAPSED


def _entitlement_denied_request(doctor) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "path": "/internal/v1/notes",
            "headers": [],
            "server": ("synthetic.invalid", 443),
            "route": SimpleNamespace(name="note_list"),
            "state": {"doctor": doctor, "view_as": None},
        }
    )


def test_gate_402_setup_pending_copy_when_billing_never_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = SimpleNamespace(id="doctor_synthetic_setup")

    monkeypatch.setattr(
        practice_gate,
        "resolve_doctor_access",
        lambda *_args, **_kwargs: DoctorAccessDecision(
            allowed=False,
            authorization_basis=None,
            denial_reason="entitlement_not_in_force",
            baa_in_force=True,
            entitlement_in_force=False,
        ),
    )
    monkeypatch.setattr(
        practice_gate,
        "_session_prep_active_account_route",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        practice_gate,
        "EntitlementDenialCopy",
        SimpleNamespace(
            for_doctor=lambda _doctor: EntitlementDenialCopy.SETUP_PENDING,
        ),
    )

    with pytest.raises(HTTPException) as caught:
        practice_gate.require_practice_in_force(_entitlement_denied_request(doctor))
    assert caught.value.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert caught.value.detail == EntitlementDenialCopy.SETUP_PENDING
    assert "free trial has ended" not in caught.value.detail


def test_gate_402_checkout_required_copy_when_new_self_serve_never_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = SimpleNamespace(id="doctor_synthetic_checkout")

    monkeypatch.setattr(
        practice_gate,
        "resolve_doctor_access",
        lambda *_args, **_kwargs: DoctorAccessDecision(
            allowed=False,
            authorization_basis=None,
            denial_reason="entitlement_not_in_force",
            baa_in_force=True,
            entitlement_in_force=False,
        ),
    )
    monkeypatch.setattr(
        practice_gate,
        "_session_prep_active_account_route",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        practice_gate,
        "EntitlementDenialCopy",
        SimpleNamespace(
            for_doctor=lambda _doctor: EntitlementDenialCopy.CHECKOUT_REQUIRED,
        ),
    )

    with pytest.raises(HTTPException) as caught:
        practice_gate.require_practice_in_force(_entitlement_denied_request(doctor))
    assert caught.value.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert caught.value.detail == EntitlementDenialCopy.CHECKOUT_REQUIRED
    assert "start your 14-day trial" in caught.value.detail.lower()
    assert "isn't open yet" not in caught.value.detail


def test_gate_402_lapsed_copy_when_trial_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = SimpleNamespace(id="doctor_synthetic_lapsed")

    monkeypatch.setattr(
        practice_gate,
        "resolve_doctor_access",
        lambda *_args, **_kwargs: DoctorAccessDecision(
            allowed=False,
            authorization_basis=None,
            denial_reason="entitlement_not_in_force",
            baa_in_force=True,
            entitlement_in_force=False,
        ),
    )
    monkeypatch.setattr(
        practice_gate,
        "_session_prep_active_account_route",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        practice_gate,
        "EntitlementDenialCopy",
        SimpleNamespace(
            for_doctor=lambda _doctor: EntitlementDenialCopy.LAPSED,
        ),
    )

    with pytest.raises(HTTPException) as caught:
        practice_gate.require_practice_in_force(_entitlement_denied_request(doctor))
    assert caught.value.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert caught.value.detail == EntitlementDenialCopy.LAPSED
    assert "isn't open yet" not in caught.value.detail
