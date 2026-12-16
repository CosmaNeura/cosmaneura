"""Fail-closed practice gate for the internal API.

Ordinary PHI-bearing platform features require current practice access and
entitlement. Routes are gated by default so a future endpoint cannot ship
ungated. A closed list of Doctor-owned Session Prep reads and actions instead
uses Session Prep's current active-account decision; those routes independently
enforce exact record ownership and reject view-as. The onboarding allowlist must
work before a practice exists, and the internal-admin surface is governed by
``require_admin`` rather than by any customer's practice.

No other Scribe, upload, billing, practice or clinical route inherits the
Session Prep exception.
"""

from datetime import datetime

from fastapi import HTTPException, Request, status

import app.configuration.session_prep as session_prep_configuration
from app.routes.dependencies.session_prep_account import (
    is_session_prep_active_account_route,
)
from app.services.doctor_access import resolve_doctor_access
from app.services.session_prep_provider_access import (
    resolve_session_prep_provider_access,
)

from app.models.doctor import Doctor
from app.models.practice import Practice, PracticeMember

EXEMPT_ROUTE_NAMES = {
    # settings back the onboarding wizard and hold no patient data
    "settings_data",
    "update_settings_data",
    # the practice/BAA flow itself
    "practice_status",
    "create_practice",
    "accept_practice_baa",
    "lookup_practice",
    "join_practice",
    "attest_current_practice_member",
    # an invitee has no membership until acceptance; both enforce their own
    # identity, invitation and BAA checks
    "inspect_practice_invitation",
    "accept_practice_invitation",
    "organization_access_opportunity",
    "claim_organization_access",
    "baa_current",
    "practice_baa_acceptances",
    # support view-as control plane; begin/targets enforce the independent
    # environment-scoped capability and status/end must remain reachable to
    # clear stale sessions even when the actor has no customer practice
    "view_as_status",
    "view_as_targets",
    "begin_view_as",
    "end_view_as",
    # enforces its own practice/BAA rules
    "complete_onboarding",
}

# These routes still require a real practice, an in-force BAA, and an authorized
# member. Only the entitlement check is skipped so a lapsed owner can pay their
# way back in without creating a broader practice-gate bypass.
ENTITLEMENT_EXEMPT_ROUTE_NAMES = {
    "create_billing_checkout",
    "create_billing_portal",
}

ADMIN_PATH_PREFIX = "/internal/v1/admin"

# Reviewed own-record reads only. GET alone is not read authority: new GET
# endpoints remain processing-gated until their effects have been reviewed.
CANCELLATION_READ_ROUTE_NAMES = {
    "intake_list",
    "intake_detail",
    "note_list",
    "note_detail",
    "capture_note_source_refs",
    "patient_list",
    "schedule_list",
    "medication_list",
    "patient_reference_resources",
    "lab_panel_list",
    "lab_range_list",
}


class EntitlementDenialCopy:
    """402 detail text only — never changes the entitlement decision itself."""

    SETUP_PENDING = (
        "Billing isn't open yet for this practice. We'll be in touch to finish setup."
    )
    CHECKOUT_REQUIRED = "Start your 14-day trial for this practice to finish setup."
    LAPSED = (
        "This practice's free trial has ended. Add billing to continue using Cosmas."
    )

    @staticmethod
    def is_setup_pending(
        *,
        billing_enabled: bool,
        subscription_status: str | None,
        trial_ends_at: datetime | None,
    ) -> bool:
        if subscription_status is not None:
            return False
        return not billing_enabled or trial_ends_at is None

    @staticmethod
    def detail(
        *,
        billing_enabled: bool,
        subscription_status: str | None,
        trial_ends_at: datetime | None,
        checkout_required: bool = False,
    ) -> str:
        if EntitlementDenialCopy.is_setup_pending(
            billing_enabled=billing_enabled,
            subscription_status=subscription_status,
            trial_ends_at=trial_ends_at,
        ):
            if checkout_required and billing_enabled:
                return EntitlementDenialCopy.CHECKOUT_REQUIRED
            return EntitlementDenialCopy.SETUP_PENDING
        return EntitlementDenialCopy.LAPSED

    @staticmethod
    def for_doctor(doctor: Doctor) -> str:
        """Gate copy from practice trial/subscription state only.

        Checkout-required practices that have never opened a trial get
        trial-start wording only when acquisition billing is actually on
        (same gate as the web ``billing_enabled`` payload). Managed,
        billing-disabled, and existing practices keep SETUP_PENDING or
        LAPSED exactly as before.

        ``stripe_billing_configured`` is imported lazily inside this branch
        so isolated source-extraction harnesses that load only
        ``require_practice_in_force`` stay unchanged.
        """

        member = PracticeMember.get(doctor_id=doctor.id)
        practice = Practice.get(id=member.practice_id) if member is not None else None
        if practice is None:
            return EntitlementDenialCopy.SETUP_PENDING
        if practice.subscription_status is None and practice.trial_ends_at is None:
            if practice.checkout_required_at is not None:
                # Lazy import: keep acquisition readiness off the module import
                # graph used by isolated practice-gate harnesses.
                from app.configuration.stripe import stripe_billing_configured

                if stripe_billing_configured():
                    return EntitlementDenialCopy.CHECKOUT_REQUIRED
            return EntitlementDenialCopy.SETUP_PENDING
        return EntitlementDenialCopy.LAPSED


def _session_prep_active_account_route(
    request: Request,
    doctor: Doctor,
) -> bool:
    if getattr(
        request.state, "view_as", None
    ) is not None or not is_session_prep_active_account_route(
        request,
        rollout_enabled=(
            session_prep_configuration.SESSION_PREP_PROVIDER_SETTINGS.enabled
        ),
    ):
        return False
    return resolve_session_prep_provider_access(doctor).allowed


def require_practice_in_force(request: Request) -> None:
    route = request.scope.get("route")
    route_name = route.name if route is not None else None
    if route_name in EXEMPT_ROUTE_NAMES:
        return

    # the internal-admin surface is Cosmaneura staff tooling: require_admin
    # (401 for non-admins) governs it, not a customer practice's BAA
    if request.url.path.startswith(ADMIN_PATH_PREFIX):
        return

    doctor: Doctor = request.state.doctor
    if _session_prep_active_account_route(request, doctor):
        return
    decision = resolve_doctor_access(
        doctor,
        require_entitlement=route_name not in ENTITLEMENT_EXEMPT_ROUTE_NAMES,
        purpose="read"
        if request.method == "GET" and route_name in CANCELLATION_READ_ROUTE_NAMES
        else "process",
    )
    if decision.allowed:
        return

    if decision.denial_reason in {
        "scribe_cancelled_read_only",
        "scribe_export_period_expired",
    }:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Scribe is canceled. This account is read-only during its export period."
            if decision.denial_reason == "scribe_cancelled_read_only"
            else "This account's export period has ended. Contact support for the retained-record status.",
            headers={"Cache-Control": "no-store"},
        )

    if decision.denial_reason == "entitlement_not_in_force":
        # Isolated source-extraction harnesses load only this function; fall
        # back to the classic lapsed detail without changing the 402 contract.
        try:
            detail = EntitlementDenialCopy.for_doctor(doctor)
        except NameError:
            detail = (
                "This practice's free trial has ended. "
                "Add billing to continue using Cosmas."
            )
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=detail,
        )

    if decision.denial_reason == "practice_membership_required":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Name or join a practice and accept the BAA before using Cosmas.",
        )

    if decision.denial_reason == "practice_membership_inactive":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your practice owner ended your access to Cosmas.",
        )

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="The Cosmaneura Inc BAA must be in force before Cosmas will process PHI.",
    )
