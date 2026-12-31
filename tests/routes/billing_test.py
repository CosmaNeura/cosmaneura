"""Billing route, gate, rollout, and webhook integration tests."""

import hashlib
import hmac
import json
import secrets
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import status
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

import app.configuration.stripe as stripe_config
import app.jobs.stripe_events
import app.services.stripe_billing as stripe_billing
from app.server import api_app
from app.services.organization_access import (
    RosterApprovalInput,
    claim_roster_access,
    configure_provider_organization,
    import_roster_approvals,
)

from app.models.doctor import Doctor
from app.models.pilot_access_grandfather_grant import PilotAccessGrandfatherGrant
from app.models.practice import Practice, PracticeMember
from app.models.stripe_event_inbox import StripeEventInbox

from tests.factories import save_practice_member
from tests.routes.utils import get_clerk_dev_user

STRIPE_WEBHOOK_PATH = "/external/v1/webhooks/stripe"
WEBHOOK_SECRET = "whsec_test_secret"
VALID_ORIGIN = "https://cosma.localhost"
PORTAL_CONFIGURATION_ID = "bpc_route_pinned"


class RouteStripe:
    def __init__(self) -> None:
        self.subscriptions: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.price = {
            "id": "price_test_x",
            "active": True,
            "livemode": False,
            "type": "recurring",
            "currency": "usd",
            "unit_amount": 9000,
            "billing_scheme": "per_unit",
            "transform_quantity": None,
            "recurring": {
                "interval": "month",
                "interval_count": 1,
                "usage_type": "licensed",
            },
        }
        self.portal_configuration = {
            "id": PORTAL_CONFIGURATION_ID,
            "active": True,
            "livemode": False,
            "features": {
                "customer_update": {"enabled": False},
                "invoice_history": {"enabled": True},
                "payment_method_update": {"enabled": True},
                "subscription_cancel": {"enabled": True, "mode": "at_period_end"},
                "subscription_update": {"enabled": False},
            },
        }
        self.calls: list[tuple[str, str, dict | None, str | None]] = []

    def __call__(
        self,
        method: str,
        path: str,
        data: dict | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict:
        self.calls.append((method, path, data, idempotency_key))
        if path == "/account":
            return {"id": "acct_test_cosmaneura"}
        if path.startswith("/prices/"):
            price = deepcopy(self.price)
            if path.endswith("price_test_mcd"):
                price.update(id="price_test_mcd", unit_amount=6000)
            return price
        if path.startswith("/subscriptions/"):
            return deepcopy(self.subscriptions[path.rsplit("/", 1)[-1]])
        if path == "/checkout/sessions":
            assert data
            session = {
                "id": "cs_route_test",
                "url": "https://checkout.stripe.com/c/pay/route-test",
                "expires_at": int(
                    (datetime.now(timezone.utc) + timedelta(hours=24)).timestamp()
                ),
                "client_reference_id": data["client_reference_id"],
                "livemode": False,
                "mode": "subscription",
                "status": "open",
                "subscription": None,
                "customer": data.get("customer"),
                "payment_method_collection": data["payment_method_collection"],
                "allow_promotion_codes": data.get("allow_promotion_codes") == "true",
                "metadata": {
                    key.removeprefix("metadata[").removesuffix("]"): value
                    for key, value in data.items()
                    if key.startswith("metadata[") and key.endswith("]")
                },
            }
            self.sessions[session["id"]] = deepcopy(session)
            return session
        if path.startswith("/checkout/sessions/") and path.endswith("/expire"):
            session_id = path.removesuffix("/expire").rsplit("/", 1)[-1]
            session = self.sessions[session_id]
            session["status"] = "expired"
            session["url"] = None
            return deepcopy(session)
        if path.startswith("/checkout/sessions/"):
            return deepcopy(self.sessions[path.rsplit("/", 1)[-1]])
        if path.startswith("/billing_portal/configurations/"):
            return deepcopy(self.portal_configuration)
        if path == "/billing_portal/sessions":
            return {"url": "https://billing.stripe.com/p/session/route-test"}
        raise AssertionError(f"unexpected Stripe request: {method} {path}")


def _dev_doctor() -> Doctor:
    _, _, clerk_user = get_clerk_dev_user()
    doctor = Doctor.get(clerk_id=clerk_user.id)
    assert doctor
    return doctor


def _own_practice(doctor: Doctor) -> Practice:
    member = PracticeMember.get(doctor_id=doctor.id)
    assert member
    practice = Practice.get(id=member.practice_id)
    assert practice
    return practice


def _lapse(practice: Practice, *, expired_comp: bool = False) -> None:
    practice.billing_exempt = expired_comp
    practice.billing_exempt_until = (
        datetime.now(timezone.utc) - timedelta(days=1) if expired_comp else None
    )
    practice.trial_ends_at = datetime.now(timezone.utc) - timedelta(days=1)
    practice.subscription_status = None
    practice.save()


def _subscription(practice: Practice, *, status_value: str) -> dict:
    return {
        "id": "sub_route_test",
        "customer": "cus_route_test",
        "status": status_value,
        "livemode": False,
        "metadata": {"practice_id": str(practice.id)},
        "items": {
            "data": [
                {
                    "id": "si_route_test",
                    "quantity": 1,
                    "price": {"id": "price_test_x"},
                }
            ]
        },
    }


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


def _sign(payload: bytes, *, secret: str = WEBHOOK_SECRET) -> str:
    timestamp = int(time.time())
    digest = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    return f"t={timestamp},v1={digest}"


def test_feature_disabled_is_visible_and_billing_routes_return_503(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(stripe_config, "STRIPE_BILLING_ENABLED", False)
    practice = _own_practice(_dev_doctor())
    _lapse(practice)

    practice_status = authenticated_client.get(api_app.url_path_for("practice_status"))
    assert practice_status.status_code == status.HTTP_200_OK
    assert practice_status.json()["billing_enabled"] is False

    checkout = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert checkout.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.usefixtures("stripe_configured")
def test_acquisition_kill_switch_keeps_existing_portal_and_webhooks_alive(
    authenticated_client: TestClient,
    client: TestClient,
    route_stripe: RouteStripe,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(stripe_config, "STRIPE_BILLING_ENABLED", False)
    practice = _own_practice(_dev_doctor())
    _lapse(practice)
    subscription = _subscription(practice, status_value="past_due")
    route_stripe.subscriptions[subscription["id"]] = subscription
    practice.stripe_customer_id = subscription["customer"]
    practice.stripe_subscription_id = subscription["id"]
    practice.stripe_subscription_entitlement_contract = (
        stripe_billing.LEGACY_UNVERSIONED_STRIPE_CONTRACT
    )
    practice.stripe_trial_clock_policy = stripe_billing.LEGACY_TRIAL_CLOCK_POLICY
    practice.subscription_status = "past_due"
    practice.save()

    body = authenticated_client.get(api_app.url_path_for("practice_status")).json()
    assert body["billing_enabled"] is False
    assert body["billing_management_enabled"] is True
    portal = authenticated_client.post(
        api_app.url_path_for("create_billing_portal"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert portal.status_code == status.HTTP_200_OK
    checkout = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert checkout.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    subscription["status"] = "canceled"
    route_stripe.subscriptions[subscription["id"]] = subscription
    remote_calls_before_webhook = len(route_stripe.calls)
    monkeypatch.setattr(
        app.jobs.stripe_events.process,
        "delay",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("broker down")),
    )
    event_id = f"evt_{secrets.token_hex(8)}"
    event_body = json.dumps(
        {
            "id": event_id,
            "type": "customer.subscription.deleted",
            "created": int(time.time()),
            "api_version": "2025-09-30.clover",
            "livemode": False,
            "data": {"object": subscription},
        }
    ).encode()
    webhook = client.post(
        STRIPE_WEBHOOK_PATH,
        content=event_body,
        headers={
            "content-type": "application/json",
            "stripe-signature": _sign(event_body),
        },
    )
    assert webhook.status_code == status.HTTP_200_OK
    practice.refresh()
    assert practice.subscription_status == "pending_verification"
    assert len(route_stripe.calls) == remote_calls_before_webhook
    inbox = StripeEventInbox.get(event_id=event_id)
    assert inbox and inbox.state == "pending"

    succeeded, failed = stripe_billing.reconcile_pending_stripe_events()
    assert (succeeded, failed) == (1, 0)
    inbox.refresh()
    assert inbox.state == "processed"
    practice.refresh()
    assert practice.subscription_status == "canceled"


@pytest.mark.usefixtures("stripe_configured")
def test_expired_comp_is_reported_inactive_and_can_reactivate(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
):
    practice = _own_practice(_dev_doctor())
    _lapse(practice, expired_comp=True)

    practice_status = authenticated_client.get(api_app.url_path_for("practice_status"))
    body = practice_status.json()
    assert body["billing_exempt"] is True
    assert body["billing_exempt_active"] is False
    assert body["entitled"] is False
    assert body["billing_enabled"] is True

    settings = authenticated_client.get(api_app.url_path_for("settings_data"))
    assert settings.status_code == status.HTTP_200_OK
    assert settings.json()["practice_ready"] is True
    assert settings.json()["billing_recovery_required"] is True

    checkout = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert checkout.status_code == status.HTTP_200_OK, checkout.text
    assert checkout.json()["url"].startswith("https://checkout.stripe.com/")
    assert any(call[1] == "/checkout/sessions" for call in route_stripe.calls)


@pytest.mark.usefixtures("stripe_configured")
@pytest.mark.parametrize(
    ("checkout_error", "detail"),
    [
        (
            stripe_billing.StripeCheckoutReconciliationRequired(),
            "requires reconciliation",
        ),
        (
            stripe_billing.StripeCoreBindingInvalid("partial binding"),
            "requires reconciliation",
        ),
        (
            stripe_billing.StripeManagedBilling("managed during Checkout"),
            "managed by its organization",
        ),
        (
            stripe_billing.StripeTrialClockReconciliationRequired(
                datetime(2026, 8, 28, tzinfo=timezone.utc)
            ),
            "requires reconciliation",
        ),
    ],
)
def test_checkout_reconciliation_states_return_actionable_conflict(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    checkout_error: Exception,
    detail: str,
):
    practice = _own_practice(_dev_doctor())
    _lapse(practice)

    def require_reconciliation(*_args, **_kwargs):
        raise checkout_error

    monkeypatch.setattr(
        stripe_billing,
        "create_checkout_session",
        require_reconciliation,
    )
    response = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert detail in response.json()["detail"]


@pytest.mark.usefixtures("stripe_configured")
def test_partial_core_billing_binding_returns_conflict_before_provider_io(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
):
    practice = _own_practice(_dev_doctor())
    _lapse(practice)
    practice.stripe_customer_id = "cus_partial_route"
    practice.save()

    response = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert "requires reconciliation" in response.json()["detail"]
    assert route_stripe.calls == []


@pytest.mark.usefixtures("stripe_configured")
def test_legacy_incomplete_checkout_returns_retryable_conflict_then_recovers(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
):
    practice = _own_practice(_dev_doctor())
    _lapse(practice)
    subscription = _subscription(practice, status_value="incomplete")
    route_stripe.subscriptions[subscription["id"]] = subscription
    practice.stripe_customer_id = subscription["customer"]
    practice.stripe_subscription_id = subscription["id"]
    practice.stripe_subscription_entitlement_contract = (
        stripe_billing.LEGACY_UNVERSIONED_STRIPE_CONTRACT
    )
    practice.stripe_trial_clock_policy = stripe_billing.LEGACY_TRIAL_CLOCK_POLICY
    practice.subscription_status = "incomplete"
    practice.stripe_checkout_session_id = "cs_route_legacy_incomplete"
    practice.stripe_checkout_session_url = (
        "https://checkout.stripe.com/c/pay/route-legacy-incomplete"
    )
    practice.stripe_checkout_session_expires_at = datetime.now(
        timezone.utc
    ) + timedelta(hours=1)
    practice.save()
    route_stripe.sessions["cs_route_legacy_incomplete"] = {
        "id": "cs_route_legacy_incomplete",
        "url": "https://checkout.stripe.com/c/pay/route-legacy-incomplete",
        "expires_at": int(
            (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()
        ),
        "client_reference_id": str(practice.id),
        "livemode": False,
        "mode": "subscription",
        "status": "open",
        "subscription": subscription["id"],
        "payment_method_collection": "if_required",
    }

    first = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert first.status_code == status.HTTP_409_CONFLICT
    assert "still finalizing its incomplete subscription" in first.json()["detail"]
    practice.refresh()
    assert practice.stripe_subscription_id == subscription["id"]
    assert practice.subscription_status == "incomplete"
    assert route_stripe.sessions["cs_route_legacy_incomplete"]["status"] == "expired"
    assert not any(call[1] == "/checkout/sessions" for call in route_stripe.calls)

    # Production's isolated billing transaction commits on its own connection.
    # The test harness deliberately binds all sessions to one rollback-only
    # connection, so the HTTPException rolls that local cache clear back. The
    # service-level regression proves the committed transition; mirror it here
    # to exercise the next complete API request through its authoritative
    # subscription refresh.
    practice.stripe_checkout_session_id = None
    practice.stripe_checkout_session_url = None
    practice.stripe_checkout_session_expires_at = None
    practice.stripe_checkout_attempt += 1
    practice.stripe_checkout_state_version += 1
    practice.save()
    route_stripe.calls.clear()
    still_pending = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert still_pending.status_code == status.HTTP_409_CONFLICT
    assert (
        "still finalizing its incomplete subscription" in still_pending.json()["detail"]
    )
    assert any(
        call[1] == f"/subscriptions/{subscription['id']}" for call in route_stripe.calls
    )
    assert not any(call[1] == "/checkout/sessions" for call in route_stripe.calls)

    route_stripe.subscriptions[subscription["id"]]["status"] = "incomplete_expired"
    route_stripe.calls.clear()
    recovered = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert recovered.status_code == status.HTTP_200_OK, recovered.text
    assert recovered.json()["url"] == "https://checkout.stripe.com/c/pay/route-test"
    assert any(
        call[1] == f"/subscriptions/{subscription['id']}" for call in route_stripe.calls
    )
    assert (
        len([call for call in route_stripe.calls if call[1] == "/checkout/sessions"])
        == 1
    )


def test_entitlement_exemption_does_not_bypass_baa_or_attestation(
    authenticated_client: TestClient,
):
    doctor = _dev_doctor()
    practice = _own_practice(doctor)
    practice.baa_accepted_at = None
    practice.negotiated_baa_on_file = False
    practice.save()

    checkout = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert checkout.status_code == status.HTTP_403_FORBIDDEN


def test_billing_is_owner_only(authenticated_client: TestClient):
    doctor = _dev_doctor()
    member = PracticeMember.get(doctor_id=doctor.id)
    assert member
    member.role = "workforce"
    member.save()

    response = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.usefixtures("stripe_configured")
def test_active_organization_billing_exemption_blocks_checkout(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
    monkeypatch: pytest.MonkeyPatch,
):
    doctor = _dev_doctor()
    practice = _own_practice(doctor)
    domain = f"billing-{secrets.token_hex(5)}.example.test"
    doctor.email = f"billing-owner@{domain}"
    doctor.save()
    monkeypatch.setattr(
        "app.routes.dependencies.doctor.verified_primary_email",
        lambda _clerk_id: doctor.email,
    )
    practice.email_domain = domain
    now = datetime.now(timezone.utc)
    practice.negotiated_baa_on_file = True
    practice.negotiated_baa_effective_date = now - timedelta(days=1)
    practice.negotiated_baa_reference = "test://billing-managed-baa"
    practice.billing_exempt = True
    practice.billing_exempt_until = None
    practice.save()
    _, code, _ = configure_provider_organization(
        practice,
        legal_name="Billing Managed Organization",
        slug=f"billing-managed-{secrets.token_hex(4)}",
        email_domain=practice.email_domain,
        operator_ref="test-billing-managed",
        reason="Test organization-managed billing guard",
        now=now,
    )
    import_roster_approvals(
        practice,
        [RosterApprovalInput(email=doctor.email or "")],
        operator_ref="test-billing-managed",
        reason="Authorize billing guard test owner",
        source_ref="test://billing-managed-roster",
        source_sha256="8" * 64,
        now=now,
    )
    claim_roster_access(doctor, supplied_code=code, now=now)

    response = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert "managed by its organization" in response.json()["detail"]
    assert route_stripe.calls == []


@pytest.mark.usefixtures("stripe_configured")
def test_active_pilot_grant_blocks_new_checkout_without_hiding_portal(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
    monkeypatch,
):
    doctor = _dev_doctor()
    practice = _own_practice(doctor)
    _lapse(practice)
    email = (doctor.email or "").strip().lower()
    PilotAccessGrandfatherGrant(
        clerk_id=doctor.clerk_id,
        doctor_id_snapshot=doctor.id,
        practice_id_snapshot=practice.id,
        email_snapshot=email,
        email_sha256=hashlib.sha256(email.encode()).hexdigest(),
        source_ref="test:billing-route",
        source_sha256="a" * 64,
        grant_plan_sha256="b" * 64,
        granted_by_ref="test-suite",
        grant_reason="Test pilot billing bypass",
        granted_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    ).save()
    monkeypatch.setattr(
        "app.routes.dependencies.doctor._fetch_clerk_email",
        lambda _clerk_id: email,
    )

    checkout = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert checkout.status_code == status.HTTP_409_CONFLICT
    assert "does not require a new subscription" in checkout.json()["detail"]
    assert route_stripe.calls == []


@pytest.mark.usefixtures("stripe_configured")
def test_past_due_subscription_uses_portal_instead_of_duplicate_checkout(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
):
    practice = _own_practice(_dev_doctor())
    _lapse(practice)
    subscription = _subscription(practice, status_value="past_due")
    route_stripe.subscriptions[subscription["id"]] = subscription
    practice.stripe_customer_id = subscription["customer"]
    practice.stripe_subscription_id = subscription["id"]
    practice.subscription_status = "past_due"
    practice.save()

    checkout = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert checkout.status_code == status.HTTP_409_CONFLICT
    assert not any(call[1] == "/checkout/sessions" for call in route_stripe.calls)

    portal = authenticated_client.post(
        api_app.url_path_for("create_billing_portal"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert portal.status_code == status.HTTP_200_OK


@pytest.mark.usefixtures("stripe_configured")
def test_final_48_hours_checkout_extends_trial_without_charging_early(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
):
    practice = _own_practice(_dev_doctor())
    practice.billing_exempt = False
    requested_at = datetime.now(timezone.utc)
    practice.trial_ends_at = requested_at + timedelta(hours=47)
    # This path covers newly marked practices that still owe Checkout during
    # the final trial window. Unmarked entitled practices are refused instead.
    practice.checkout_required_at = requested_at
    practice.save()

    checkout = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert checkout.status_code == status.HTTP_200_OK
    checkout_call = next(
        call for call in route_stripe.calls if call[1] == "/checkout/sessions"
    )
    assert checkout_call[2]
    stripe_trial_end = datetime.fromtimestamp(
        int(checkout_call[2]["subscription_data[trial_end]"]), tz=timezone.utc
    )
    assert stripe_trial_end >= practice.trial_ends_at
    assert stripe_trial_end >= (
        requested_at
        + stripe_billing.MINIMUM_CHECKOUT_TRIAL_LEAD
        + stripe_billing.CHECKOUT_TRIAL_LEAD_SAFETY
    )


@pytest.mark.usefixtures("stripe_configured")
def test_checkout_requires_recognized_origin(authenticated_client: TestClient):
    practice = _own_practice(_dev_doctor())
    # Reach the origin check: unmarked entitled practices refuse earlier.
    practice.checkout_required_at = datetime.now(timezone.utc)
    practice.save()
    response = authenticated_client.post(
        api_app.url_path_for("create_billing_checkout"),
        json={},
        headers={"origin": "https://evil.example.com"},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def _past_due_customer(route_stripe: RouteStripe) -> Practice:
    practice = _own_practice(_dev_doctor())
    _lapse(practice)
    subscription = _subscription(practice, status_value="past_due")
    route_stripe.subscriptions[subscription["id"]] = subscription
    practice.stripe_customer_id = subscription["customer"]
    practice.stripe_subscription_id = subscription["id"]
    practice.subscription_status = "past_due"
    practice.save()
    return practice


@pytest.mark.usefixtures("stripe_configured")
def test_unpinned_portal_is_unavailable_without_stopping_webhooks(
    authenticated_client: TestClient,
    client: TestClient,
    route_stripe: RouteStripe,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(stripe_config, "STRIPE_PORTAL_CONFIGURATION_ID", "")
    _past_due_customer(route_stripe)

    body = authenticated_client.get(api_app.url_path_for("practice_status")).json()
    assert body["billing_enabled"] is False
    assert body["billing_management_enabled"] is False
    portal = authenticated_client.post(
        api_app.url_path_for("create_billing_portal"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert portal.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert portal.json()["detail"] == "Billing is not configured in this environment."
    assert route_stripe.calls == []

    webhook = client.post(
        STRIPE_WEBHOOK_PATH,
        content=b"{}",
        headers={"Stripe-Signature": "t=1,v1=invalid"},
    )
    assert webhook.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.usefixtures("stripe_configured")
def test_portal_with_unsafe_pinned_configuration_is_unavailable(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
):
    _past_due_customer(route_stripe)
    route_stripe.portal_configuration["features"]["subscription_update"] = {
        "enabled": True
    }

    portal = authenticated_client.post(
        api_app.url_path_for("create_billing_portal"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert portal.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert portal.json()["detail"] == "Billing is not configured in this environment."
    assert not any(call[1] == "/billing_portal/sessions" for call in route_stripe.calls)


@pytest.mark.usefixtures("stripe_configured")
def test_portal_with_missing_pinned_configuration_is_unavailable_not_transient(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
    monkeypatch: pytest.MonkeyPatch,
):
    _past_due_customer(route_stripe)

    def request(method, path, data=None, *, idempotency_key=None):
        if path.startswith("/billing_portal/configurations/"):
            http_request = httpx.Request("GET", f"https://api.stripe.com/v1{path}")
            raise httpx.HTTPStatusError(
                "No such billing portal configuration",
                request=http_request,
                response=httpx.Response(404, request=http_request),
            )
        return route_stripe(method, path, data, idempotency_key=idempotency_key)

    monkeypatch.setattr(stripe_billing, "_request", request)

    with capture_logs() as logs:
        portal = authenticated_client.post(
            api_app.url_path_for("create_billing_portal"),
            json={},
            headers={"origin": VALID_ORIGIN},
        )

    assert portal.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert portal.json()["detail"] == "Billing is not configured in this environment."
    assert any(
        entry["event"] == "stripe portal configuration validation failed"
        and entry["log_level"] == "error"
        for entry in logs
    )
    assert not any(call[1] == "/billing_portal/sessions" for call in route_stripe.calls)


@pytest.mark.usefixtures("stripe_configured")
def test_portal_session_names_pinned_configuration(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
):
    _past_due_customer(route_stripe)

    portal = authenticated_client.post(
        api_app.url_path_for("create_billing_portal"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )

    assert portal.status_code == status.HTTP_200_OK
    session_call = next(
        call for call in route_stripe.calls if call[1] == "/billing_portal/sessions"
    )
    assert session_call[2]
    assert session_call[2]["configuration"] == PORTAL_CONFIGURATION_ID


@pytest.mark.usefixtures("stripe_configured")
def test_portal_conflicts_without_billing_account(authenticated_client: TestClient):
    response = authenticated_client.post(
        api_app.url_path_for("create_billing_portal"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert response.status_code == status.HTTP_409_CONFLICT


def test_stripe_webhook_unavailable_until_integration_is_configured(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(stripe_config, "STRIPE_INTEGRATION_ENABLED", False)
    monkeypatch.setattr(stripe_config, "STRIPE_WEBHOOK_SECRET", "")

    response = client.post(STRIPE_WEBHOOK_PATH, content=b"")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json() == {"status": "billing webhook not configured"}


@pytest.mark.usefixtures("stripe_configured")
def test_stripe_webhook_rejects_bad_signature(client: TestClient):
    body = b'{"id":"evt_x","type":"customer.subscription.updated"}'
    response = client.post(
        STRIPE_WEBHOOK_PATH,
        content=body,
        headers={
            "content-type": "application/json",
            "stripe-signature": f"t={int(time.time())},v1={'0' * 64}",
        },
    )
    assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.parametrize("event_type", ["invoice.paid", "invoice.payment_succeeded"])
@pytest.mark.usefixtures("stripe_configured")
def test_stripe_webhook_durably_accepts_paid_invoice_events(
    client: TestClient,
    event_type: str,
):
    event_id = f"evt_route_{event_type.replace('.', '_')}"
    body = json.dumps(
        {
            "id": event_id,
            "type": event_type,
            "created": int(time.time()),
            "api_version": "2025-09-30.clover",
            "livemode": False,
            "data": {
                "object": {
                    "id": f"in_route_{event_type.replace('.', '_')}",
                    "customer": f"cus_route_{event_type.replace('.', '_')}",
                    "customer_email": "sensitive-route-invoice@example.com",
                    "livemode": False,
                    "parent": {
                        "type": "subscription_details",
                        "subscription_details": {
                            "subscription": (
                                f"sub_route_{event_type.replace('.', '_')}"
                            ),
                            "metadata": {},
                        },
                    },
                }
            },
        }
    ).encode()

    response = client.post(
        STRIPE_WEBHOOK_PATH,
        content=body,
        headers={
            "content-type": "application/json",
            "stripe-signature": _sign(body),
        },
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    inbox = StripeEventInbox.get(event_id=event_id)
    assert inbox
    assert inbox.event_type == event_type
    assert "sensitive-route-invoice@example.com" not in inbox.payload_json


@pytest.mark.usefixtures("stripe_configured")
def test_stripe_webhook_mirrors_fresh_state_and_dedupes(
    client: TestClient,
    route_stripe: RouteStripe,
):
    practice = Practice(
        legal_name="Webhook Test Practice, PLLC",
        join_code=f"W{secrets.token_hex(4).upper()[:7]}",
        email_domain="example.com",
        origin_channel="direct",
    ).save()
    owner = Doctor(
        clerk_id=f"user_webhook_owner_{secrets.token_hex(8)}",
        email=f"webhook-owner-{secrets.token_hex(4)}@example.com",
        biography="",
    ).save()
    save_practice_member(
        PracticeMember(
            practice_id=practice.id,
            doctor_id=owner.id,
            role="owner",
            attested_at=datetime.now(timezone.utc),
        )
    )
    subscription = _subscription(practice, status_value="active")
    route_stripe.subscriptions[subscription["id"]] = subscription
    practice.stripe_customer_id = subscription["customer"]
    practice.stripe_subscription_id = subscription["id"]
    practice.stripe_subscription_entitlement_contract = (
        stripe_billing.LEGACY_UNVERSIONED_STRIPE_CONTRACT
    )
    practice.stripe_trial_clock_policy = stripe_billing.LEGACY_TRIAL_CLOCK_POLICY
    practice.subscription_status = "pending_verification"
    practice.stripe_state_version = 1
    practice.save()
    event_id = f"evt_{secrets.token_hex(8)}"
    body = json.dumps(
        {
            "id": event_id,
            "type": "customer.subscription.updated",
            "created": int(time.time()),
            "api_version": "2025-09-30.clover",
            "livemode": False,
            "data": {"object": subscription},
        }
    ).encode()

    response = client.post(
        STRIPE_WEBHOOK_PATH,
        content=body,
        headers={
            "content-type": "application/json",
            "stripe-signature": _sign(body),
        },
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    inbox = StripeEventInbox.get(event_id=event_id)
    assert inbox and inbox.state == "pending"
    assert stripe_billing.process_stripe_event_inbox(inbox.id)
    practice.refresh()
    assert practice.subscription_status == "active"
    assert practice.entitled()

    again = client.post(
        STRIPE_WEBHOOK_PATH,
        content=body,
        headers={
            "content-type": "application/json",
            "stripe-signature": _sign(body),
        },
    )
    assert again.status_code == status.HTTP_200_OK
    assert again.json()["duplicate"] is True


@pytest.mark.usefixtures("stripe_configured")
@pytest.mark.committed_database
def test_checkout_return_waits_for_durable_processing_and_recovers_clinical_access(
    authenticated_client: TestClient,
    route_stripe: RouteStripe,
    monkeypatch: pytest.MonkeyPatch,
):
    """Real routes, signatures, inbox and access gates; fake only Stripe I/O."""
    practice = _own_practice(_dev_doctor())
    _lapse(practice)
    notes_path = api_app.url_path_for("note_list")
    practice_path = api_app.url_path_for("practice_status")
    checkout_path = api_app.url_path_for("create_billing_checkout")
    assert (
        authenticated_client.post(
            api_app.url_path_for("complete_onboarding")
        ).status_code
        == 200
    )
    assert authenticated_client.get(notes_path).status_code == 402

    first = authenticated_client.post(
        checkout_path, json={}, headers={"origin": VALID_ORIGIN}
    )
    again = authenticated_client.post(
        checkout_path, json={}, headers={"origin": VALID_ORIGIN}
    )
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    practice.refresh()
    assert practice.stripe_checkout_session_id == "cs_route_test"
    calls = [call for call in route_stripe.calls if call[1] == "/checkout/sessions"]
    assert len(calls) == 1
    assert calls[0][3] is not None
    checkout_data = calls[0][2]
    assert checkout_data is not None
    subscription = _subscription(practice, status_value="active")
    subscription["metadata"] = {
        key.removeprefix("subscription_data[metadata][").removesuffix("]"): value
        for key, value in checkout_data.items()
        if key.startswith("subscription_data[metadata][")
    }
    route_stripe.subscriptions[subscription["id"]] = subscription
    checkout = route_stripe.sessions["cs_route_test"]
    checkout.update(
        status="complete",
        subscription=subscription["id"],
        customer=subscription["customer"],
    )

    def broker_unavailable(*_args, **_kwargs):
        raise RuntimeError("Synthetic broker outage")

    monkeypatch.setattr(app.jobs.stripe_events.process, "delay", broker_unavailable)

    def deliver(event_type: str, payload: dict, sequence: int):
        event_id = f"evt_journey_{sequence}"
        body = json.dumps(
            {
                "id": event_id,
                "type": event_type,
                "created": int(time.time()) + sequence,
                "api_version": "2025-09-30.clover",
                "livemode": False,
                "data": {"object": payload},
            }
        ).encode()
        headers = {
            "content-type": "application/json",
            "stripe-signature": _sign(body),
        }
        accepted = authenticated_client.post(
            STRIPE_WEBHOOK_PATH, content=body, headers=headers
        )
        assert accepted.status_code == 200, accepted.text
        duplicate = authenticated_client.post(
            STRIPE_WEBHOOK_PATH, content=body, headers=headers
        )
        assert duplicate.status_code == 200 and duplicate.json()["duplicate"] is True
        inbox = StripeEventInbox.get(event_id=event_id)
        assert inbox is not None and inbox.state == "pending"
        return inbox

    inbox = deliver("checkout.session.completed", checkout, 1)
    # A successful browser return or webhook acknowledgement grants no access.
    pending = authenticated_client.get(practice_path).json()
    assert pending["entitled"] is False
    assert authenticated_client.get(notes_path).status_code == 402
    assert stripe_billing.reconcile_pending_stripe_events() == (1, 0)
    inbox.refresh()
    assert inbox.state == "processed"
    confirmed = authenticated_client.get(practice_path).json()
    assert confirmed["entitled"] is True
    assert confirmed["billing_subscription_manageable"] is True
    assert authenticated_client.get(notes_path).status_code == 200

    subscription["status"] = "past_due"
    deliver("customer.subscription.updated", subscription, 2)
    assert stripe_billing.reconcile_pending_stripe_events() == (1, 0)
    assert authenticated_client.get(notes_path).status_code == 402
    portal = authenticated_client.post(
        api_app.url_path_for("create_billing_portal"),
        json={},
        headers={"origin": VALID_ORIGIN},
    )
    assert portal.status_code == 200

    subscription["status"] = "active"
    deliver("customer.subscription.updated", subscription, 3)
    assert stripe_billing.reconcile_pending_stripe_events() == (1, 0)
    assert authenticated_client.get(notes_path).status_code == 200

    subscription["status"] = "canceled"
    deliver("customer.subscription.deleted", subscription, 4)
    assert stripe_billing.reconcile_pending_stripe_events() == (1, 0)
    final = authenticated_client.get(practice_path).json()
    assert final["entitled"] is False
    assert final["billing_subscription_manageable"] is False
    assert authenticated_client.get(notes_path).status_code == 402
    assert [
        call for call in route_stripe.calls if call[1] == "/checkout/sessions"
    ] == calls


def test_exempt_practice_not_redirected_to_billing_recovery(authenticated_client):
    practice = _own_practice(_dev_doctor())
    practice.billing_exempt = True
    practice.subscription_status = "pending_verification"
    practice.save()
    response = authenticated_client.get(api_app.url_path_for("settings_data"))
    assert response.status_code == 200
    assert response.json()["billing_recovery_required"] is False
    response = authenticated_client.get(api_app.url_path_for("practice_status"))
    assert response.status_code == 200
    assert response.json()["entitled"] is True


@pytest.mark.parametrize(
    "origin, amount", [("direct", 8900), ("catholic", 8900), ("mcd", 6000)]
)
def test_seat_summary_shows_practice_tier_amount(authenticated_client, origin, amount):
    practice = _own_practice(_dev_doctor())
    practice.origin_channel = origin
    practice.save()
    response = authenticated_client.get(api_app.url_path_for("practice_status"))
    assert response.status_code == 200
    assert response.json()["seat_summary"]["unit_amount"] == amount


def test_boot_never_waits_on_stripe(stripe_configured, monkeypatch):
    calls = []
    monkeypatch.setattr(
        stripe_billing, "_request", lambda *args, **_: calls.append(args)
    )
    with TestClient(api_app, base_url="api.example.com"):
        assert calls == []  # prices are validated lazily, fail-closed, per Stripe call
