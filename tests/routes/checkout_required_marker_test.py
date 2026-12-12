"""Checkout-required marker: existing practices stay unmarked and unprompted."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import status
from fastapi.testclient import TestClient

import app.configuration.public_onboarding as public_onboarding_config
import app.configuration.stripe as stripe_config
import app.services.stripe_billing as stripe_billing
from app.routes import internal
from app.server import api_app

from app.models.doctor import Doctor

from tests.routes.billing_test import (
    PORTAL_CONFIGURATION_ID,
    VALID_ORIGIN,
    WEBHOOK_SECRET,
    RouteStripe,
    _lapse,
    _own_practice,
)
from tests.routes.utils import get_clerk_dev_user


def _dev_doctor() -> Doctor:
    _, _, clerk_user = get_clerk_dev_user()
    doctor = Doctor.find_or_create_by(clerk_id=clerk_user.id)
    if not doctor.email:
        assert clerk_user.email_addresses
        doctor.email = clerk_user.email_addresses[0].email_address
        doctor.save()
    assert doctor.email
    return doctor


def _bind_verified_email(monkeypatch: pytest.MonkeyPatch, doctor: Doctor) -> None:
    monkeypatch.setattr(
        internal, "verified_primary_email", lambda _clerk_id: doctor.email
    )


@pytest.fixture
def stripe_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stripe_config, "STRIPE_INTEGRATION_ENABLED", True)
    monkeypatch.setattr(stripe_config, "STRIPE_BILLING_ENABLED", True)
    monkeypatch.setattr(stripe_config, "STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setattr(stripe_config, "STRIPE_ACCOUNT_ID", "acct_test_cosmaneura")
    monkeypatch.setattr(stripe_config, "STRIPE_PRICE_ID", "price_test_x")
    monkeypatch.setattr(stripe_config, "STRIPE_MCD_PRICE_ID", "price_test_mcd")
    monkeypatch.setattr(
        stripe_config, "STRIPE_PORTAL_CONFIGURATION_ID", PORTAL_CONFIGURATION_ID
    )
    monkeypatch.setattr(stripe_config, "STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setattr(stripe_config, "STRIPE_API_VERSION", "2025-09-30.clover")
    monkeypatch.setattr(
        stripe_config, "SUPPORTED_STRIPE_API_VERSION", "2025-09-30.clover"
    )
    monkeypatch.setattr(stripe_config, "STRIPE_LIVE_MODE", False)


@pytest.fixture
def route_stripe(monkeypatch: pytest.MonkeyPatch) -> RouteStripe:
    fake = RouteStripe()
    monkeypatch.setattr(stripe_billing, "_request", fake)
    return fake


@pytest.fixture
def public_onboarding_on(
    stripe_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(public_onboarding_config, "PUBLIC_ONBOARDING_ENABLED", True)


@pytest.mark.usefixtures("stripe_configured")
def test_existing_entitled_practice_status_reports_checkout_not_required(
    authenticated_client: TestClient,
):
    """Seeded / legacy entitled practices stay unmarked in the status payload."""

    practice = _own_practice(_dev_doctor())
    assert practice.checkout_required_at is None
    assert practice.entitled()

    body = authenticated_client.get(api_app.url_path_for("practice_status")).json()
    assert body["checkout_required"] is False
    assert body["entitled"] is True


@pytest.mark.usefixtures("public_onboarding_on")
def test_existing_managed_practice_stays_unstamped_with_public_onboarding_on(
    authenticated_client: TestClient,
):
    """Existing managed practices are never stamped when the public lane opens."""

    assert stripe_config.STRIPE_BILLING_ENABLED is True
    assert public_onboarding_config.PUBLIC_ONBOARDING_ENABLED is True
    assert public_onboarding_config.public_onboarding_configured() is True

    practice = _own_practice(_dev_doctor())
    assert practice.acquisition_source == "managed"
    assert practice.checkout_required_at is None
    assert practice.entitled()

    body = authenticated_client.get(api_app.url_path_for("practice_status")).json()
    assert body["checkout_required"] is False
    assert body["entitled"] is True

    practice.refresh()
    assert practice.checkout_required_at is None
    assert practice.entitled()
    assert practice.acquisition_source == "managed"


@pytest.mark.usefixtures("stripe_configured", "route_stripe")
@pytest.mark.parametrize(
    "shape",
    ["trial", "billing_exempt", "pilot_unchanged_exempt"],
)
def test_entitled_unmarked_practice_cannot_open_checkout(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
    shape: str,
):
    """Existing entitled access keeps Checkout closed unless a session is open."""

    practice = _own_practice(_dev_doctor())
    practice.checkout_required_at = None
    if shape == "trial":
        practice.billing_exempt = False
        practice.billing_exempt_until = None
        practice.trial_ends_at = datetime.now(timezone.utc) + timedelta(days=5)
        practice.subscription_status = None
    else:
        # Default provision is billing_exempt; leave that entitlement alone.
        practice.billing_exempt = True
        practice.billing_exempt_until = None
    practice.save()
    assert practice.entitled()
    assert practice.checkout_required_at is None

    response = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert "does not require Checkout" in response.json()["detail"]
    assert not any(call[1] == "/checkout/sessions" for call in route_stripe.calls)
    practice.refresh()
    assert practice.entitled()
    assert practice.checkout_required_at is None


@pytest.mark.usefixtures("stripe_configured", "route_stripe")
def test_lapsed_unmarked_practice_may_still_open_checkout(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
):
    practice = _own_practice(_dev_doctor())
    _lapse(practice)
    practice.checkout_required_at = None
    practice.save()
    assert not practice.entitled()

    response = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert response.status_code == status.HTTP_200_OK
    assert any(call[1] == "/checkout/sessions" for call in route_stripe.calls)


@pytest.mark.usefixtures("stripe_configured")
def test_resumable_checkout_allowed_for_entitled_unmarked_practice(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    practice = _own_practice(_dev_doctor())
    practice.checkout_required_at = None
    practice.save()
    assert practice.entitled()

    monkeypatch.setattr(stripe_billing, "has_resumable_checkout", lambda _p: True)
    monkeypatch.setattr(
        stripe_billing,
        "refresh_subscription_state",
        lambda _p: None,
    )
    monkeypatch.setattr(
        stripe_billing,
        "create_checkout_session",
        lambda *args, **kwargs: "https://checkout.stripe.com/c/pay/resume",
    )

    response = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["url"] == "https://checkout.stripe.com/c/pay/resume"


@pytest.mark.usefixtures("public_onboarding_on")
def test_create_practice_stamps_marker_when_public_onboarding_configured(
    bare_authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    assert stripe_config.STRIPE_BILLING_ENABLED is True
    assert public_onboarding_config.PUBLIC_ONBOARDING_ENABLED is True
    assert public_onboarding_config.public_onboarding_configured() is True

    doctor = _dev_doctor()
    _bind_verified_email(monkeypatch, doctor)

    response = bare_authenticated_client.post(
        api_app.url_path_for("create_practice"),
        json={
            "legal_name": "Synthetic Marker Practice",
            "is_solo": True,
            "channel": "direct",
            "pastoral_pack": False,
        },
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["checkout_required"] is True

    practice = _own_practice(doctor)
    assert practice.checkout_required_at is not None
    assert practice.acquisition_source == "public_self_service"


def test_create_practice_leaves_marker_null_when_flags_off(
    bare_authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    assert public_onboarding_config.public_onboarding_configured() is False
    doctor = _dev_doctor()
    _bind_verified_email(monkeypatch, doctor)

    response = bare_authenticated_client.post(
        api_app.url_path_for("create_practice"),
        json={
            "legal_name": "Synthetic Dark Practice",
            "is_solo": True,
            "channel": "direct",
            "pastoral_pack": False,
        },
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["checkout_required"] is False

    practice = _own_practice(doctor)
    assert practice.checkout_required_at is None


@pytest.mark.usefixtures("stripe_configured")
def test_complete_onboarding_402_only_when_marker_set_and_not_entitled(
    authenticated_client: TestClient,
):
    practice = _own_practice(_dev_doctor())
    _lapse(practice)
    practice.checkout_required_at = datetime.now(timezone.utc)
    practice.save()
    assert not practice.entitled()

    blocked = authenticated_client.post(api_app.url_path_for("complete_onboarding"))
    assert blocked.status_code == status.HTTP_402_PAYMENT_REQUIRED

    # Unmarked lapsed practices keep the prior complete_onboarding behavior.
    practice.checkout_required_at = None
    practice.save()
    allowed = authenticated_client.post(api_app.url_path_for("complete_onboarding"))
    assert allowed.status_code == status.HTTP_200_OK


@pytest.mark.usefixtures("stripe_configured")
def test_complete_onboarding_unchanged_for_entitled_unmarked_practice(
    authenticated_client: TestClient,
):
    practice = _own_practice(_dev_doctor())
    assert practice.checkout_required_at is None
    assert practice.entitled()

    response = authenticated_client.post(api_app.url_path_for("complete_onboarding"))
    assert response.status_code == status.HTTP_200_OK
