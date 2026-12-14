"""Celery entrypoints for the three self-serve onboarding emails."""

from __future__ import annotations

from typing import Literal

from app import log
from app.celery import celery_app
from app.configuration.onboarding_emails import (
    NUDGE_DELAY_SECONDS,
    emails_enabled,
)
from app.services import onboarding_emails as service

from activemodel.session_manager import get_session
from app.models.practice import Practice

EmailKind = Literal["welcome", "nudge", "first_note"]


def perform(practice_id: str, kind: EmailKind) -> None:
    """Send one onboarding email when the practice is still eligible."""

    if not emails_enabled():
        log.info(
            "onboarding email skipped",
            event_code="onboarding_email_flag_off",
            kind=kind,
        )
        return

    with get_session() as session:
        practice = session.get(Practice, practice_id)
        if practice is None:
            log.info(
                "onboarding email skipped",
                event_code="onboarding_email_practice_missing",
                kind=kind,
            )
            return
        service.send_onboarding_email(
            session,
            practice=practice,
            kind=kind,
            skip_if_upload=(kind == "nudge"),
        )


perform_celery = celery_app.task(
    name="app.jobs.onboarding_emails.perform",
)(perform)


def queue(practice_id: str, kind: EmailKind, *, countdown: int | None = None) -> None:
    """Enqueue an onboarding email. No-op when the flag is off."""

    if not emails_enabled():
        return
    if countdown is None:
        perform_celery.delay(practice_id, kind)
        return
    perform_celery.apply_async(args=(practice_id, kind), countdown=countdown)


def queue_signup_emails(practice_id: str) -> None:
    """Welcome now; nudge once after 24 hours if still no upload."""

    queue(practice_id, "welcome")
    queue(practice_id, "nudge", countdown=NUDGE_DELAY_SECONDS)


def queue_first_note_email(practice_id: str) -> None:
    queue(practice_id, "first_note")
