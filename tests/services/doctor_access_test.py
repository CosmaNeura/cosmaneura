import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.services.doctor_access import (
    doctor_access_in_force,
    practice_members_access_in_force,
    resolve_doctor_access,
)
from app.services.doctor_access_row_ownership import DoctorAccessRowOwnership
from app.services.organization_access import (
    RosterApprovalInput,
    claim_roster_access,
    configure_provider_organization,
    import_roster_approvals,
)
from app.services.scribe_cancellation_contract import CancellationSettings

from activemodel.session_manager import get_session
from app.models.baa import BAA_CURRENT_REFERENCE
from app.models.doctor import Doctor
from app.models.pilot_access_grandfather_grant import PilotAccessGrandfatherGrant
from app.models.practice import Practice, PracticeMember
from app.models.scribe_cancellation import scribe_cancellation_operation
from sqlmodel import Session, col, select

from tests.factories import save_practice_member


def _doctor(label: str) -> Doctor:
    nonce = secrets.token_hex(4)
    return Doctor(
        clerk_id=f"user_access_{label}_{nonce}",
        email=f"access-{label}-{nonce}@example.com",
        biography="",
    ).save()


def _grant(
    doctor: Doctor,
    *,
    practice: Practice | None = None,
    revoked: bool = False,
    email_sha256: str | None = None,
) -> PilotAccessGrandfatherGrant:
    now = datetime.now(timezone.utc)
    email = doctor.email.lower()
    return PilotAccessGrandfatherGrant(
        clerk_id=doctor.clerk_id,
        doctor_id_snapshot=doctor.id,
        practice_id_snapshot=practice.id if practice else None,
        email_snapshot=email,
        email_sha256=email_sha256 or hashlib.sha256(email.encode()).hexdigest(),
        source_ref="test:doctor-access",
        source_sha256="a" * 64,
        grant_plan_sha256="b" * 64,
        granted_by_ref="test-suite",
        grant_reason="Test exact-account access",
        granted_at=now - timedelta(minutes=1),
        revoked_at=now if revoked else None,
        revoked_by_ref="test-suite" if revoked else None,
        revocation_reason="Test offboarding" if revoked else None,
        revocation_plan_sha256="c" * 64 if revoked else None,
        retain_until=now + timedelta(days=365 * 8) if revoked else None,
    ).save()


def _practice(
    doctor: Doctor, *, attested: bool = True
) -> tuple[Practice, PracticeMember]:
    practice = Practice(
        legal_name="Access Test Practice",
        join_code=f"A{secrets.token_hex(4).upper()[:7]}",
        email_domain="example.com",
    ).save()
    member = save_practice_member(
        PracticeMember(
            practice_id=practice.id,
            doctor_id=doctor.id,
            role="workforce",
            attested_at=datetime.now(timezone.utc) if attested else None,
            attestation_name="Test Clinician" if attested else None,
        )
    )
    return practice, member


def test_active_pilot_grant_allows_access_without_membership_or_mutation():
    doctor = _doctor("grant")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()
    _grant(doctor)

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is True
    assert decision.authorization_basis == "pilot_grant"
    assert decision.denial_reason is None
    assert decision.baa_in_force is False
    assert decision.entitlement_in_force is False
    doctor.refresh()
    assert PracticeMember.get(doctor_id=doctor.id) is None


def test_active_pilot_grant_allows_access_without_baa_or_attestation():
    doctor = _doctor("existing-member")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()
    practice, member = _practice(doctor, attested=False)
    _grant(doctor, practice=practice)

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is True
    assert decision.authorization_basis == "pilot_grant"
    assert decision.denial_reason is None
    assert decision.baa_in_force is False
    assert decision.entitlement_in_force is True
    member.refresh()
    assert member.practice_id == practice.id
    assert member.role == "workforce"
    assert member.attested_at is None


def test_non_grant_user_without_membership_remains_denied():
    doctor = _doctor("non-grant")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is False
    assert decision.authorization_basis is None
    assert decision.denial_reason == "practice_membership_required"
    assert decision.baa_in_force is False
    assert decision.entitlement_in_force is False


def test_active_pilot_grant_does_not_authorize_an_unonboarded_account():
    doctor = _doctor("unonboarded-grant")
    _grant(doctor)

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is False
    assert decision.authorization_basis is None
    assert decision.denial_reason == "practice_membership_required"


def test_unonboarded_practice_bound_grant_remains_entitlement_only():
    doctor = _doctor("unonboarded-bound-grant")
    practice, _ = _practice(doctor)
    _grant(doctor, practice=practice)

    no_baa = resolve_doctor_access(doctor)
    assert no_baa.allowed is False
    assert no_baa.denial_reason == "baa_not_in_force"
    assert no_baa.entitlement_in_force is True

    practice.negotiated_baa_on_file = True
    practice.negotiated_baa_effective_date = datetime.now(timezone.utc) - timedelta(
        minutes=1
    )
    practice.negotiated_baa_reference = "Test BAA"
    practice.save()

    entitled = resolve_doctor_access(doctor)
    assert entitled.allowed is True
    assert entitled.authorization_basis == "pilot_grant"
    assert entitled.baa_in_force is True
    assert entitled.entitlement_in_force is True


def test_integrity_mismatched_pilot_grant_does_not_bypass_membership():
    doctor = _doctor("grant-integrity")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()
    _grant(doctor, email_sha256="f" * 64)

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is False
    assert decision.authorization_basis is None
    assert decision.denial_reason == "practice_membership_required"


def test_disabled_doctor_outranks_active_pilot_grant():
    doctor = _doctor("disabled-grant")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()
    _grant(doctor)
    doctor.deleted_at = datetime.now(timezone.utc)
    doctor.save()

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is False
    assert decision.denial_reason == "doctor_disabled"
    assert decision.authorization_basis is None


def test_revoked_membership_outranks_active_pilot_grant():
    doctor = _doctor("revoked-member")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()
    practice, member = _practice(doctor)
    now = datetime.now(timezone.utc)
    member.access_revoked_at = now
    member.access_revoked_by_ref = "test-suite"
    member.access_revocation_reason = "Test offboarding"
    member.access_records_retain_until = now + timedelta(days=365 * 8)
    save_practice_member(member)
    _grant(doctor, practice=practice)

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is False
    assert decision.denial_reason == "practice_membership_revoked"
    assert decision.authorization_basis is None


def test_inactive_membership_outranks_active_pilot_grant():
    doctor = _doctor("inactive-member")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()
    practice, member = _practice(doctor)
    member.seat_state = "inactive"
    save_practice_member(member)
    _grant(doctor, practice=practice)

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is False
    assert decision.denial_reason == "practice_membership_inactive"
    assert decision.authorization_basis is None


def test_revoked_grant_tombstone_outranks_otherwise_valid_practice():
    doctor = _doctor("revoked-grant")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()
    practice, _ = _practice(doctor)
    practice.negotiated_baa_on_file = True
    practice.negotiated_baa_effective_date = datetime.now(timezone.utc) - timedelta(
        minutes=1
    )
    practice.negotiated_baa_reference = "Test BAA"
    practice.billing_exempt = True
    practice.save()
    _grant(doctor, practice=practice, revoked=True)

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is False
    assert decision.denial_reason == "pilot_grant_revoked"


def test_normal_practice_path_keeps_baa_and_entitlement_rules():
    doctor = _doctor("practice")
    practice, _ = _practice(doctor)

    no_baa = resolve_doctor_access(doctor)
    assert no_baa.allowed is False
    assert no_baa.denial_reason == "baa_not_in_force"

    practice.negotiated_baa_on_file = True
    practice.negotiated_baa_effective_date = datetime.now(timezone.utc) - timedelta(
        minutes=1
    )
    practice.negotiated_baa_reference = "Test BAA"
    practice.save()

    no_billing = resolve_doctor_access(doctor)
    assert no_billing.allowed is False
    assert no_billing.denial_reason == "entitlement_not_in_force"
    assert resolve_doctor_access(doctor, require_entitlement=False).allowed is True

    practice.billing_exempt = True
    practice.save()
    entitled = resolve_doctor_access(doctor)
    assert entitled.allowed is True
    assert entitled.authorization_basis == "workforce_attestation"
    assert entitled.baa_in_force is True
    assert entitled.entitlement_in_force is True


def test_stale_clickwrap_denies_access_until_current_version_is_accepted():
    doctor = _doctor("stale-baa")
    practice, _ = _practice(doctor)
    practice.baa_accepted_at = datetime.now(timezone.utc)
    practice.baa_version = "CN-BAA-CUST-CW v2.2"
    practice.billing_exempt = True
    practice.save()

    stale = resolve_doctor_access(doctor)
    assert stale.allowed is False
    assert stale.denial_reason == "baa_not_in_force"

    practice.baa_version = BAA_CURRENT_REFERENCE
    practice.save()
    current = resolve_doctor_access(doctor)
    assert current.allowed is True
    assert current.baa_in_force is True


@pytest.mark.parametrize("acquisition_source", ["managed", "public_self_service"])
def test_acquisition_provenance_is_authorization_neutral(
    acquisition_source: str,
) -> None:
    doctor = _doctor(f"provenance-{acquisition_source}")
    practice, _ = _practice(doctor)
    practice.acquisition_source = acquisition_source
    practice.negotiated_baa_on_file = True
    practice.negotiated_baa_effective_date = datetime.now(timezone.utc) - timedelta(
        minutes=1
    )
    practice.negotiated_baa_reference = "Test BAA"
    practice.billing_exempt = True
    practice.save()

    decision = resolve_doctor_access(doctor)

    assert decision.allowed is True
    assert decision.authorization_basis == "workforce_attestation"
    assert not hasattr(PracticeMember, "credential_state")


def _member(
    practice: Practice,
    label: str,
    *,
    role: str = "workforce",
    attested: bool = True,
    onboarded: bool = False,
    **overrides,
) -> Doctor:
    nonce = secrets.token_hex(4)
    doctor = Doctor(
        clerk_id=f"user_access_{label}_{nonce}",
        email=f"access-{label}-{nonce}@{practice.email_domain}",
        biography="",
        onboarding_completed_at=datetime.now(timezone.utc) if onboarded else None,
    ).save()
    save_practice_member(
        PracticeMember(
            practice_id=practice.id,
            doctor_id=doctor.id,
            role=role,
            attested_at=datetime.now(timezone.utc) if attested else None,
            attestation_name=f"Clinician {label}" if attested else None,
            **overrides,
        )
    )
    return doctor


def _revocation() -> dict:
    now = datetime.now(timezone.utc)
    return {
        "access_revoked_at": now,
        "access_revoked_by_ref": "test-suite",
        "access_revocation_reason": "Test offboarding",
        "access_records_retain_until": now + timedelta(days=365 * 8),
    }


def _independent_practice(*, entitled: bool) -> Practice:
    domain = f"batch-{secrets.token_hex(4)}.example.com"
    practice = Practice(
        legal_name="Batch Access Practice",
        join_code=f"B{secrets.token_hex(4).upper()[:7]}",
        email_domain=domain,
        is_solo=False,
        baa_accepted_at=datetime.now(timezone.utc),
        baa_version=BAA_CURRENT_REFERENCE,
        billing_exempt=entitled,
    ).save()
    _member(practice, "owner", role="owner")
    _member(practice, "active")
    _member(practice, "unattested", attested=False)
    _member(practice, "inactive", seat_state="inactive")
    _member(practice, "revoked", **_revocation())
    _grant(
        _member(practice, "pilot", attested=False, onboarded=True),
        practice=practice,
    )
    _grant(_member(practice, "bound-grant"), practice=practice)
    _grant(
        _member(practice, "revoked-pilot-member", onboarded=True, **_revocation()),
        practice=practice,
    )
    _grant(_member(practice, "grant-tombstone"), practice=practice, revoked=True)
    disabled = _member(practice, "disabled")
    disabled.deleted_at = datetime.now(timezone.utc)
    disabled.save()
    return practice


def _organization_practice() -> Practice:
    now = datetime.now(timezone.utc) - timedelta(minutes=5)
    domain = f"batch-org-{secrets.token_hex(4)}.example.com"
    practice = Practice(
        legal_name="Batch Organization Practice",
        join_code=f"O{secrets.token_hex(4).upper()[:7]}",
        email_domain=domain,
        origin_channel="direct",
        is_solo=False,
        negotiated_baa_on_file=True,
        negotiated_baa_effective_date=now - timedelta(days=1),
        negotiated_baa_reference=f"executed-baa:{domain}",
        billing_exempt=True,
    ).save()
    _, code, _ = configure_provider_organization(
        practice,
        legal_name=f"{domain} Provider Organization",
        slug=f"batch-{secrets.token_hex(5)}",
        email_domain=domain,
        operator_ref="test-operator",
        reason="Test organization setup",
        now=now,
    )
    rostered = []
    for label in ("rostered", "rostered-inactive"):
        doctor = Doctor(
            clerk_id=f"user_access_{label}_{secrets.token_hex(4)}",
            email=f"{label}@{domain}",
            biography="",
        ).save()
        import_roster_approvals(
            practice,
            [RosterApprovalInput(email=doctor.email)],
            operator_ref="test-roster-operator",
            reason="Approved pilot roster",
            source_ref="test://sanitized-roster-v1",
            source_sha256="a" * 64,
            now=now,
        )
        rostered.append(claim_roster_access(doctor, supplied_code=code, now=now)[1])
    rostered[1].seat_state = "inactive"
    save_practice_member(rostered[1])
    _member(practice, "owner", role="owner")
    _member(practice, "attested-unrostered")
    _member(practice, "revoked", **_revocation())
    _grant(
        _member(practice, "pilot", attested=False, onboarded=True),
        practice=practice,
    )
    return practice


@pytest.mark.parametrize(
    "build",
    [
        lambda: _independent_practice(entitled=True),
        lambda: _independent_practice(entitled=False),
        _organization_practice,
    ],
    ids=["independent", "independent-lapsed", "organization"],
)
def test_practice_batch_access_matches_single_doctor_decision(build):
    practice = build()
    with get_session() as session:
        rows = [
            (member, doctor)
            for member, doctor in session.exec(
                select(PracticeMember, Doctor)
                .join(Doctor, col(Doctor.id) == col(PracticeMember.doctor_id))
                .where(PracticeMember.practice_id == practice.id)
            ).all()
        ]
    assert len(rows) >= 6

    batch = practice_members_access_in_force(practice, rows)

    single = [resolve_doctor_access(doctor).allowed for _, doctor in rows]
    assert batch == single
    assert True in single and False in single


def _entitled_practice(doctor: Doctor) -> tuple[Practice, PracticeMember]:
    practice, member = _practice(doctor)
    practice.baa_accepted_at = datetime.now(timezone.utc)
    practice.baa_version = BAA_CURRENT_REFERENCE
    practice.billing_exempt = True
    practice.save()
    return practice, member


def test_owner_revoked_access_holds_until_the_cutoff_then_denies():
    doctor = _doctor("ending")
    practice, member = _entitled_practice(doctor)
    cutoff = datetime.now(timezone.utc) + timedelta(hours=3)
    member.seat_state = "inactive"
    member.access_ends_at = cutoff
    save_practice_member(member)

    before = resolve_doctor_access(doctor, at=cutoff - timedelta(microseconds=1))
    at_cutoff = resolve_doctor_access(doctor, at=cutoff)

    assert before.allowed is True
    assert before.authorization_basis == "workforce_attestation"
    assert at_cutoff.allowed is False
    assert at_cutoff.denial_reason == "practice_membership_inactive"
    with get_session() as session:
        loaded = session.get(PracticeMember, member.id)
        assert loaded is not None
        assert practice_members_access_in_force(
            practice, [(loaded, doctor)], at=cutoff - timedelta(microseconds=1)
        ) == [True]
        assert practice_members_access_in_force(
            practice, [(loaded, doctor)], at=cutoff
        ) == [False]


def test_pilot_grant_cannot_extend_owner_revoked_access_past_the_cutoff():
    doctor = _doctor("ending-pilot")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()
    practice, member = _practice(doctor)
    cutoff = datetime.now(timezone.utc) + timedelta(hours=3)
    member.seat_state = "inactive"
    member.access_ends_at = cutoff
    save_practice_member(member)
    _grant(doctor, practice=practice)

    assert resolve_doctor_access(doctor, at=cutoff - timedelta(seconds=1)).allowed
    after = resolve_doctor_access(doctor, at=cutoff + timedelta(seconds=1))
    assert after.allowed is False
    assert after.denial_reason == "practice_membership_inactive"


def _pilot_allowed_with_status(status):
    doctor = _doctor("f1-pilot")
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    doctor.save()
    practice, _member = _practice(doctor)
    practice.subscription_status = status
    practice.save()
    _grant(doctor, practice=practice)
    assert resolve_doctor_access(doctor).allowed is True


def test_pilot_grant_holder_allowed_when_practice_status_pending_verification():
    _pilot_allowed_with_status("pending_verification")


def test_pilot_grant_holder_allowed_when_practice_status_invalid():
    _pilot_allowed_with_status("invalid")


def test_invalid_practice_keeps_trial_and_pilot_access_for_remaining_clinicians():
    """Unbound invalid (late Checkout refuse) must not lock out remaining seats."""

    now = datetime.now(timezone.utc)
    trial_doctor = _doctor("trial-remain")
    practice, _ = _practice(trial_doctor)
    practice.subscription_status = "invalid"
    practice.late_checkout_refused_at = now
    practice.trial_ends_at = now + timedelta(days=7)
    practice.negotiated_baa_on_file = True
    practice.negotiated_baa_effective_date = now - timedelta(minutes=1)
    practice.negotiated_baa_reference = "Test BAA"
    practice.save()

    trial_decision = resolve_doctor_access(trial_doctor)
    assert trial_decision.allowed is True
    assert trial_decision.authorization_basis == "workforce_attestation"
    assert trial_decision.entitlement_in_force is True

    pilot_doctor = _doctor("pilot-remain")
    pilot_doctor.onboarding_completed_at = now
    pilot_doctor.save()
    save_practice_member(
        PracticeMember(
            practice_id=practice.id,
            doctor_id=pilot_doctor.id,
            role="workforce",
            attested_at=now,
            attestation_name="Pilot Clinician",
        )
    )
    _grant(pilot_doctor, practice=practice)

    pilot_decision = resolve_doctor_access(pilot_doctor)
    assert pilot_decision.allowed is True
    assert pilot_decision.authorization_basis == "pilot_grant"


def _cancelled_entitled_doctor(
    monkeypatch, *, label: str, export_until: datetime, accepted_at: datetime
) -> Doctor:
    """Synthetic cancelled doctor with BAA + billing so only the fence decides."""
    import app.configuration.scribe_cancellation as cancellation_configuration

    monkeypatch.setattr(
        cancellation_configuration,
        "SCRIBE_CANCELLATION_SETTINGS",
        CancellationSettings(ledger_ready=True),
    )
    doctor = _doctor(label)
    practice, _ = _practice(doctor)
    practice.negotiated_baa_on_file = True
    practice.negotiated_baa_effective_date = accepted_at - timedelta(minutes=1)
    practice.negotiated_baa_reference = "Test BAA"
    practice.billing_exempt = True
    practice.save()
    with get_session() as session:
        session.execute(
            scribe_cancellation_operation.insert().values(
                id=uuid4(),
                caller_sha256="a" * 64,
                doctor_ref=str(doctor.id),
                request_key_sha256="b" * 64,
                preview_sha256="c" * 64,
                inventory_sha256="d" * 64,
                inventory=[],
                policy={
                    "grace_days": 30,
                    "phi_scope": "scribe-processing-copies",
                    "approval_sha256": "e" * 64,
                },
                accepted_at=accepted_at,
                export_until=export_until,
                phase="read-only",
            )
        )
        session.commit()
    return doctor


def _synthetic_row_ownership(
    doctor: Doctor, practice: Practice, member: PracticeMember
) -> DoctorAccessRowOwnership:
    """Typed ownership proof for the wrapper's `_ownership` caller shape.

    Cancellation is decided before ownership matching, so a proof that does not
    match the live ActiveModel session still exercises purpose forwarding with
    the ownership kwargs shape used by provider lookup callers.
    """
    session = Session()
    transaction = session.begin()
    assert transaction is not None
    return DoctorAccessRowOwnership(
        session,
        transaction,
        doctor.id,
        practice.id,
        doctor.clerk_id,
        object(),
        (doctor, practice, member),
    )


def _assert_cancelled_purpose_window(
    doctor: Doctor,
    *,
    inside: datetime,
    after: datetime,
    ownership: DoctorAccessRowOwnership | None = None,
    practice_id: object = None,
) -> None:
    if ownership is None:
        assert doctor_access_in_force(doctor, purpose="read", at=inside) is True
        assert doctor_access_in_force(doctor, purpose="process", at=inside) is False
        assert doctor_access_in_force(doctor, purpose="read", at=after) is False
        assert doctor_access_in_force(doctor, purpose="process", at=after) is False
        return
    assert (
        doctor_access_in_force(
            doctor,
            purpose="read",
            at=inside,
            _ownership=ownership,
            _practice_id=practice_id,
        )
        is True
    )
    assert (
        doctor_access_in_force(
            doctor,
            purpose="process",
            at=inside,
            _ownership=ownership,
            _practice_id=practice_id,
        )
        is False
    )
    assert (
        doctor_access_in_force(
            doctor,
            purpose="read",
            at=after,
            _ownership=ownership,
            _practice_id=practice_id,
        )
        is False
    )
    assert (
        doctor_access_in_force(
            doctor,
            purpose="process",
            at=after,
            _ownership=ownership,
            _practice_id=practice_id,
        )
        is False
    )


def test_doctor_access_in_force_forwards_purpose_without_ownership(monkeypatch):
    """scribe_capture_scope shape: purpose=read/process, no `_ownership`."""
    accepted_at = datetime.now(timezone.utc) - timedelta(days=1)
    export_until = accepted_at + timedelta(days=30)
    doctor = _cancelled_entitled_doctor(
        monkeypatch,
        label="cancel-purpose-plain",
        export_until=export_until,
        accepted_at=accepted_at,
    )
    inside = accepted_at + timedelta(days=1)
    _assert_cancelled_purpose_window(
        doctor,
        inside=inside,
        after=export_until + timedelta(seconds=1),
    )

    member = PracticeMember.get(doctor_id=doctor.id)
    assert member is not None
    practice = Practice.get(id=member.practice_id)
    assert practice is not None
    practice.billing_exempt = False
    practice.save()
    assert practice.entitled(at=inside) is False
    assert doctor_access_in_force(doctor, purpose="read", at=inside) is True

    practice.negotiated_baa_on_file = False
    practice.save()
    assert doctor_access_in_force(doctor, purpose="read", at=inside) is False


def test_doctor_access_in_force_forwards_purpose_with_ownership(monkeypatch):
    """Provider lookup shape: same purpose rules with typed `_ownership` kwargs."""
    accepted_at = datetime.now(timezone.utc) - timedelta(days=1)
    export_until = accepted_at + timedelta(days=30)
    doctor = _cancelled_entitled_doctor(
        monkeypatch,
        label="cancel-purpose-owned",
        export_until=export_until,
        accepted_at=accepted_at,
    )
    member = PracticeMember.get(doctor_id=doctor.id)
    assert member is not None
    practice = Practice.get(id=member.practice_id)
    assert practice is not None
    ownership = _synthetic_row_ownership(doctor, practice, member)
    try:
        _assert_cancelled_purpose_window(
            doctor,
            inside=accepted_at + timedelta(days=1),
            after=export_until + timedelta(seconds=1),
            ownership=ownership,
            practice_id=practice.id,
        )
    finally:
        ownership._session.close()
