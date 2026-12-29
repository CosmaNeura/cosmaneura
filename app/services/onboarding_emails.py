"""Eligibility and send helpers for the three self-serve onboarding emails.

No PHI: bodies carry only a generic message and an app link. Managed and
pre-cutoff practices are rejected at send time, not only at enqueue.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from app import log
from app.configuration.emailer import mail
from app.configuration.onboarding_emails import eligible_after, emails_enabled
from app.routes.middleware import allowed_hosts

from activemodel.types import TypeIDType
from app.models.ai_visit_note import AIVisitNote
from app.models.ai_visit_transcript import AIVisitTranscript
from app.models.doctor import Doctor
from app.models.onboarding_email_receipt import OnboardingEmailReceipt
from app.models.practice import (
    Practice,
    PracticeAcquisitionSource,
    PracticeMember,
    PracticeRole,
)
from app.models.visit_audio_file import VisitAudioFile
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

EmailKind = Literal["welcome", "nudge", "first_note"]

_SUBJECTS: dict[EmailKind, str] = {
    "welcome": "Welcome to Cosmas",
    "nudge": "Create your first note in Cosmas",
    "first_note": "Your first note is ready",
}

_TEMPLATES: dict[EmailKind, str] = {
    "welcome": "mail/onboarding_welcome.md",
    "nudge": "mail/onboarding_nudge.md",
    "first_note": "mail/onboarding_first_note.md",
}


def practice_is_managed(practice: Practice) -> bool:
    """Managed enrollment or enterprise shell — never a self-serve email target."""

    return (
        practice.acquisition_source == PracticeAcquisitionSource.managed.value
        or practice.organization_id is not None
        or bool(practice.negotiated_baa_required)
    )


def practice_created_at(practice: Practice) -> datetime | None:
    created = getattr(practice, "created_at", None)
    if not isinstance(created, datetime):
        return None
    if created.tzinfo is None:
        return created.replace(tzinfo=timezone.utc)
    return created


def practice_is_eligible(practice: Practice, *, now: datetime | None = None) -> bool:
    """Self-serve practices created at/after the configured cutoff, flag on.

    Cutoff comes from ONBOARDING_EMAILS_ELIGIBLE_AFTER. Missing, empty, or
    unparseable values fail closed (nobody eligible). No backfill of existing
    rows.
    """

    del now  # reserved for clock injection in callers that already gate on time
    if not emails_enabled():
        return False
    cutoff = eligible_after()
    if cutoff is None:
        return False
    if (
        practice.acquisition_source
        != PracticeAcquisitionSource.public_self_service.value
    ):
        return False
    if practice_is_managed(practice):
        return False
    created = practice_created_at(practice)
    if created is None or created < cutoff:
        return False
    return True


def owner_recipient(session: Session, practice: Practice) -> str | None:
    owner = session.exec(
        select(PracticeMember, Doctor)
        .join(Doctor, col(Doctor.id) == col(PracticeMember.doctor_id))
        .where(
            PracticeMember.practice_id == practice.id,
            PracticeMember.role == PracticeRole.owner.value,
        )
        .limit(1)
    ).first()
    if owner is None:
        return None
    _member, doctor = owner
    email = (doctor.email or "").strip()
    if not email or "@" not in email:
        return None
    return email


def practice_has_upload(session: Session, practice_id: TypeIDType) -> bool:
    """True when any practice clinician has visit activity.

    Existence only (id + limit 1): web upload, Scribe/Zoom transcript
    (both persist AIVisitTranscript), or a generated visit note. Never
    loads transcript or note content.
    """

    member_doctor_ids = select(col(PracticeMember.doctor_id)).where(
        PracticeMember.practice_id == practice_id
    )
    if (
        session.exec(
            select(col(VisitAudioFile.id))
            .where(col(VisitAudioFile.doctor_id).in_(member_doctor_ids))
            .limit(1)
        ).first()
        is not None
    ):
        return True
    if (
        session.exec(
            select(col(AIVisitTranscript.id))
            .where(col(AIVisitTranscript.doctor_id).in_(member_doctor_ids))
            .limit(1)
        ).first()
        is not None
    ):
        return True
    if (
        session.exec(
            select(col(AIVisitNote.id))
            .where(col(AIVisitNote.doctor_id).in_(member_doctor_ids))
            .limit(1)
        ).first()
        is not None
    ):
        return True
    return False


def app_link(path: str = "/notes") -> str:
    base = allowed_hosts(True)[0].rstrip("/")
    if not path.startswith("/"):
        path = f"/{path}"
    return f"{base}{path}"


def claim_receipt(
    session: Session, *, practice_id: TypeIDType, kind: EmailKind
) -> bool:
    """Insert the durable once-only receipt. False when already claimed."""

    if receipt_exists(session, practice_id=practice_id, kind=kind):
        return False
    try:
        with session.begin_nested():
            session.add(
                OnboardingEmailReceipt(
                    practice_id=practice_id,
                    kind=kind,
                )
            )
            session.flush()
    except IntegrityError:
        return False
    return True


def receipt_exists(
    session: Session, *, practice_id: TypeIDType, kind: EmailKind
) -> bool:
    return (
        session.exec(
            select(col(OnboardingEmailReceipt.id)).where(
                OnboardingEmailReceipt.practice_id == practice_id,
                OnboardingEmailReceipt.kind == kind,
            )
        ).first()
        is not None
    )


def send_onboarding_email(
    session: Session,
    *,
    practice: Practice,
    kind: EmailKind,
    skip_if_upload: bool = False,
) -> bool:
    """Send one email when eligible. Returns True only after a successful send."""

    if not practice_is_eligible(practice):
        log.info(
            "onboarding email skipped",
            event_code="onboarding_email_ineligible",
            kind=kind,
        )
        return False
    if skip_if_upload and practice_has_upload(session, practice.id):
        log.info(
            "onboarding email skipped",
            event_code="onboarding_email_upload_present",
            kind=kind,
        )
        return False
    if receipt_exists(session, practice_id=practice.id, kind=kind):
        log.info(
            "onboarding email skipped",
            event_code="onboarding_email_already_sent",
            kind=kind,
        )
        return False

    recipient = owner_recipient(session, practice)
    if recipient is None:
        log.info(
            "onboarding email skipped",
            event_code="onboarding_email_no_owner_recipient",
            kind=kind,
        )
        return False

    if not claim_receipt(session, practice_id=practice.id, kind=kind):
        log.info(
            "onboarding email skipped",
            event_code="onboarding_email_claim_lost",
            kind=kind,
        )
        return False

    # Commit the claim before SMTP so a concurrent worker cannot double-send.
    session.commit()

    mail(
        to=recipient,
        subject=_SUBJECTS[kind],
        template_path=_TEMPLATES[kind],
        context={"app_url": app_link("/notes")},
    )
    log.info(
        "onboarding email sent",
        event_code="onboarding_email_sent",
        kind=kind,
    )
    return True
