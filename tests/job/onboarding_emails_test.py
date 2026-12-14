"""Synthetic coverage for the three self-serve onboarding emails."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest

import app.configuration.onboarding_emails as onboarding_config
import app.jobs.onboarding_emails as job
import app.services.onboarding_emails as service
from app.configuration.emailer import render_email
from app.configuration.onboarding_emails import ONBOARDING_EMAILS_ELIGIBLE_AFTER

from activemodel.session_manager import get_session
from app.models.doctor import Doctor
from app.models.onboarding_email_receipt import OnboardingEmailReceipt
from app.models.practice import (
    Practice,
    PracticeAcquisitionSource,
    PracticeMember,
    PracticeRole,
)
from app.models.visit_audio_file import VisitAudioFile

from tests.factories import save_practice_member


def _practice(
    *,
    managed: bool = False,
    created_at: datetime | None = None,
    acquisition: str | None = None,
) -> tuple[Practice, Doctor]:
    suffix = secrets.token_hex(4)
    doctor = Doctor(
        clerk_id=f"user_onb_{suffix}",
        email=f"owner-{suffix}@onb-clinic.example",
        biography="",
    ).save()
    if acquisition is None:
        acquisition = (
            PracticeAcquisitionSource.managed.value
            if managed
            else PracticeAcquisitionSource.public_self_service.value
        )
    practice = Practice(
        legal_name=f"Onboarding Clinic {suffix}",
        join_code=f"O{secrets.token_hex(4).upper()[:7]}",
        email_domain="onb-clinic.example",
        origin_channel="direct",
        is_solo=True,
        billing_exempt=True,
        acquisition_source=acquisition,
        organization_id=None,
        negotiated_baa_required=False,
    ).save()
    if created_at is not None:
        practice.created_at = created_at
        practice.save()
    save_practice_member(
        PracticeMember(
            practice_id=practice.id,
            doctor_id=doctor.id,
            role=PracticeRole.owner.value,
            attestation_name="Synthetic Owner",
            attested_at=datetime.now(timezone.utc),
        )
    )
    return practice, doctor


@pytest.fixture
def enable_emails(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(onboarding_config, "ONBOARDING_EMAILS_ENABLED", True)
    monkeypatch.setattr(job, "emails_enabled", lambda: True)
    monkeypatch.setattr(service, "emails_enabled", lambda: True)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(service, "mail", lambda **kwargs: calls.append(kwargs))
    return calls


def test_flag_off_sends_nothing(sent: list[dict], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(onboarding_config, "ONBOARDING_EMAILS_ENABLED", False)
    monkeypatch.setattr(job, "emails_enabled", lambda: False)
    monkeypatch.setattr(service, "emails_enabled", lambda: False)
    practice, _doctor = _practice(
        created_at=ONBOARDING_EMAILS_ELIGIBLE_AFTER + timedelta(hours=1)
    )

    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")
    job.queue_signup_emails(str(practice.id))

    assert sent == []


def test_flag_on_sends_each_email_once_to_eligible_practice(
    enable_emails, sent: list[dict]
):
    practice, doctor = _practice(
        created_at=ONBOARDING_EMAILS_ELIGIBLE_AFTER + timedelta(hours=1)
    )

    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")
    # Second pass must be idempotent.
    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")

    assert len(sent) == 3
    kinds = {call["template_path"] for call in sent}
    assert kinds == {
        "mail/onboarding_welcome.md",
        "mail/onboarding_nudge.md",
        "mail/onboarding_first_note.md",
    }
    for call in sent:
        assert call["to"] == doctor.email
        html, text = render_email(
            call["template_path"], call["context"] | {"subject": call["subject"]}
        )
        for body in (html, text):
            assert "Cosmas" in body
            assert "patient" not in body.lower()
            assert "SOAP" not in body
            assert "note text" not in body.lower()
            assert "Chief complaint" not in body
            assert "Assessment" not in body


def test_code_default_keeps_flag_off():
    assert onboarding_config.ONBOARDING_EMAILS_ENABLED is False


def test_managed_shell_skipped_at_send_time(enable_emails, sent: list[dict]):
    """Skip managed shells even when acquisition_source looks self-serve."""

    practice, _doctor = _practice(
        created_at=ONBOARDING_EMAILS_ELIGIBLE_AFTER + timedelta(hours=1)
    )
    practice.negotiated_baa_required = True
    practice.save()

    job.perform(str(practice.id), "welcome")

    assert sent == []


def test_managed_practice_gets_nothing(enable_emails, sent: list[dict]):
    practice, _doctor = _practice(
        managed=True,
        created_at=ONBOARDING_EMAILS_ELIGIBLE_AFTER + timedelta(hours=1),
    )

    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")

    assert sent == []


def test_pre_cutoff_practice_gets_nothing(enable_emails, sent: list[dict]):
    practice, _doctor = _practice(
        created_at=ONBOARDING_EMAILS_ELIGIBLE_AFTER - timedelta(days=1)
    )

    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")

    assert sent == []


def test_nudge_skipped_when_upload_exists(enable_emails, sent: list[dict]):
    from app.models.appointment import Appointment
    from app.models.patient import Patient

    practice, doctor = _practice(
        created_at=ONBOARDING_EMAILS_ELIGIBLE_AFTER + timedelta(hours=1)
    )
    patient = Patient(
        doctor_id=doctor.id,
        name="Synthetic Patient",
    ).save()
    appointment = Appointment(
        doctor_id=doctor.id,
        patient_id=patient.id,
        external_id=None,
        appointment_date=datetime.now(timezone.utc),
    ).save()
    VisitAudioFile(
        doctor_id=doctor.id,
        patient_id=patient.id,
        appointment_id=appointment.id,
        azure_file_name="synthetic-visit.wav",
    ).save()

    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "nudge")

    assert sent == []


def test_nudge_never_sends_twice(enable_emails, sent: list[dict]):
    from sqlmodel import select

    practice, _doctor = _practice(
        created_at=ONBOARDING_EMAILS_ELIGIBLE_AFTER + timedelta(hours=1)
    )

    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "nudge")

    assert len(sent) == 1
    with get_session() as session:
        receipts = list(
            session.exec(
                select(OnboardingEmailReceipt).where(
                    OnboardingEmailReceipt.practice_id == practice.id,
                    OnboardingEmailReceipt.kind == "nudge",
                )
            ).all()
        )
    assert len(receipts) == 1


def test_queue_signup_schedules_welcome_and_delayed_nudge(
    enable_emails, monkeypatch: pytest.MonkeyPatch
):
    queued: list[tuple] = []

    def _delay(*args, **kwargs):
        queued.append(("delay", args, kwargs))

    def _apply_async(*, args, countdown):
        queued.append(("apply_async", args, countdown))

    monkeypatch.setattr(job.perform_celery, "delay", _delay)
    monkeypatch.setattr(job.perform_celery, "apply_async", _apply_async)

    practice, _doctor = _practice(
        created_at=ONBOARDING_EMAILS_ELIGIBLE_AFTER + timedelta(hours=1)
    )
    job.queue_signup_emails(str(practice.id))

    assert ("delay", (str(practice.id), "welcome"), {}) in queued
    assert (
        "apply_async",
        (str(practice.id), "nudge"),
        onboarding_config.NUDGE_DELAY_SECONDS,
    ) in queued


def test_email_bodies_contain_no_note_or_patient_content(
    enable_emails, sent: list[dict]
):
    practice, _doctor = _practice(
        created_at=ONBOARDING_EMAILS_ELIGIBLE_AFTER + timedelta(hours=1)
    )
    # Poison the practice legal name with words that must never appear if we
    # accidentally interpolated clinical fields (we don't use legal_name).
    practice.legal_name = "Patient Jane Doe SOAP Assessment 2020-01-01"
    practice.save()

    for kind in ("welcome", "nudge", "first_note"):
        job.perform(str(practice.id), kind)

    assert len(sent) == 3
    for call in sent:
        html, text = render_email(
            call["template_path"], call["context"] | {"subject": call["subject"]}
        )
        for body in (html, text):
            assert "Jane Doe" not in body
            assert "SOAP" not in body
            assert "Assessment" not in body
            assert "2020-01-01" not in body
            assert "Patient" not in body
            assert call["context"]["app_url"].endswith("/notes")
