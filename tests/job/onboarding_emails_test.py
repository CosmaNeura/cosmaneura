"""Synthetic coverage for the three self-serve onboarding emails."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest

import app.configuration.onboarding_emails as onboarding_config
import app.jobs.onboarding_emails as job
import app.services.onboarding_emails as service
from app.configuration.emailer import render_email
from app.configuration.onboarding_emails import parse_eligible_after

from activemodel.session_manager import get_session
from app.models.ai_visit_note import AIVisitNote
from app.models.ai_visit_transcript import AIVisitTranscript, TranscriptEntry
from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.doctor_note_schema import DoctorNoteSchema
from app.models.onboarding_email_receipt import OnboardingEmailReceipt
from app.models.patient import Patient
from app.models.practice import (
    Practice,
    PracticeAcquisitionSource,
    PracticeMember,
    PracticeRole,
)
from app.models.visit_audio_file import VisitAudioFile

from tests.factories import save_practice_member

# Synthetic cutoff used when the flag is on in tests. Not a production default.
_TEST_CUTOFF = datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc)

_REMOVED_LAYOUT_SNIPPETS = (
    "Call To Action",
    "htmlemail.io",
    "HTMLemail.io",
    "Company Inc",
    "This is a really simple email template",
    "Good luck! Hope it works",
    "Unsubscribe",
    "Powered by",
)

_EXPECTED_SUBJECTS = {
    "welcome": "Welcome to Cosmas",
    "nudge": "Create your first note in Cosmas",
    "first_note": "Your first note is ready",
}

_EXPECTED_COPY = {
    "welcome": (
        "Welcome to Cosmas.",
        "You're set up. Open Cosmas to record or upload a visit and generate your first clinical note.",
        "Open Cosmas",
    ),
    "nudge": (
        "Ready when you are.",
        "Record or upload a visit in Cosmas to generate your first clinical note.",
        "Open Cosmas",
    ),
    "first_note": (
        "Your first note is ready.",
        "Open Cosmas to review it.",
        "Open Cosmas",
    ),
}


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


def _synthetic_visit(doctor: Doctor) -> tuple[Patient, Appointment]:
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
    return patient, appointment


def _synthetic_transcript(doctor: Doctor) -> AIVisitTranscript:
    patient, appointment = _synthetic_visit(doctor)
    return AIVisitTranscript(
        doctor_id=doctor.id,
        patient_id=patient.id,
        appointment_id=appointment.id,
        duration=30,
        transcript_data=[
            TranscriptEntry(
                speaker="Clinician",
                content="synthetic segment",
                startTime=0,
                endTime=1000,
            )
        ],
    ).save()


def _assert_clean_layout(html: str) -> None:
    for snippet in _REMOVED_LAYOUT_SNIPPETS:
        assert snippet not in html
    assert "CosmaNeura" in html


@pytest.fixture
def enable_emails(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(onboarding_config, "ONBOARDING_EMAILS_ENABLED", True)
    monkeypatch.setattr(
        onboarding_config, "ONBOARDING_EMAILS_ELIGIBLE_AFTER", _TEST_CUTOFF
    )
    monkeypatch.setattr(job, "emails_enabled", lambda: True)
    monkeypatch.setattr(service, "emails_enabled", lambda: True)
    monkeypatch.setattr(service, "eligible_after", lambda: _TEST_CUTOFF)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(service, "mail", lambda **kwargs: calls.append(kwargs))
    return calls


def test_flag_off_sends_nothing(sent: list[dict], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(onboarding_config, "ONBOARDING_EMAILS_ENABLED", False)
    monkeypatch.setattr(job, "emails_enabled", lambda: False)
    monkeypatch.setattr(service, "emails_enabled", lambda: False)
    monkeypatch.setattr(service, "eligible_after", lambda: _TEST_CUTOFF)
    practice, _doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))

    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")
    job.queue_signup_emails(str(practice.id))

    assert sent == []


def test_flag_on_sends_each_email_once_to_eligible_practice(
    enable_emails, sent: list[dict]
):
    practice, doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))

    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")
    # Second pass must be idempotent.
    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")

    assert len(sent) == 3
    by_template = {call["template_path"]: call for call in sent}
    assert set(by_template) == {
        "mail/onboarding_welcome.md",
        "mail/onboarding_nudge.md",
        "mail/onboarding_first_note.md",
    }
    kind_by_template = {
        "mail/onboarding_welcome.md": "welcome",
        "mail/onboarding_nudge.md": "nudge",
        "mail/onboarding_first_note.md": "first_note",
    }
    for template_path, call in by_template.items():
        kind = kind_by_template[template_path]
        assert call["to"] == doctor.email
        assert call["subject"] == _EXPECTED_SUBJECTS[kind]
        html, text = render_email(
            call["template_path"], call["context"] | {"subject": call["subject"]}
        )
        _assert_clean_layout(html)
        for body in (html, text):
            for fragment in _EXPECTED_COPY[kind]:
                assert fragment in body
            assert "Cosmas" in body
            assert "patient" not in body.lower()
            assert "SOAP" not in body
            assert "note text" not in body.lower()
            assert "Chief complaint" not in body
            assert "Assessment" not in body
            assert "start your plan" not in body.lower()
            assert "Upload your first visit" not in body


def test_code_default_keeps_flag_off():
    assert onboarding_config.ONBOARDING_EMAILS_ENABLED is False


def test_missing_cutoff_makes_nobody_eligible(
    monkeypatch: pytest.MonkeyPatch, sent: list[dict]
):
    monkeypatch.setattr(onboarding_config, "ONBOARDING_EMAILS_ENABLED", True)
    monkeypatch.setattr(job, "emails_enabled", lambda: True)
    monkeypatch.setattr(service, "emails_enabled", lambda: True)
    monkeypatch.setattr(onboarding_config, "ONBOARDING_EMAILS_ELIGIBLE_AFTER", None)
    monkeypatch.setattr(service, "eligible_after", lambda: None)
    assert parse_eligible_after("") is None
    assert parse_eligible_after(None) is None

    practice, _doctor = _practice(created_at=datetime.now(timezone.utc))
    job.perform(str(practice.id), "welcome")
    assert sent == []
    assert service.practice_is_eligible(practice) is False


def test_unparseable_cutoff_makes_nobody_eligible(
    monkeypatch: pytest.MonkeyPatch, sent: list[dict]
):
    monkeypatch.setattr(onboarding_config, "ONBOARDING_EMAILS_ENABLED", True)
    monkeypatch.setattr(job, "emails_enabled", lambda: True)
    monkeypatch.setattr(service, "emails_enabled", lambda: True)
    monkeypatch.setattr(service, "eligible_after", lambda: None)
    assert parse_eligible_after("not-a-timestamp") is None
    assert parse_eligible_after("2026-12-14T17:00:00") is None  # naive → reject

    practice, _doctor = _practice(created_at=datetime.now(timezone.utc))
    job.perform(str(practice.id), "welcome")
    assert sent == []


def test_valid_cutoff_before_ineligible_at_or_after_eligible(
    monkeypatch: pytest.MonkeyPatch, sent: list[dict]
):
    cutoff = parse_eligible_after("2026-12-14T17:00:00Z")
    assert cutoff == _TEST_CUTOFF
    monkeypatch.setattr(onboarding_config, "ONBOARDING_EMAILS_ENABLED", True)
    monkeypatch.setattr(onboarding_config, "ONBOARDING_EMAILS_ELIGIBLE_AFTER", cutoff)
    monkeypatch.setattr(job, "emails_enabled", lambda: True)
    monkeypatch.setattr(service, "emails_enabled", lambda: True)
    monkeypatch.setattr(service, "eligible_after", lambda: cutoff)

    assert cutoff is not None
    before, _ = _practice(created_at=cutoff - timedelta(seconds=1))
    at, _ = _practice(created_at=cutoff)
    after, _ = _practice(created_at=cutoff + timedelta(seconds=1))

    assert service.practice_is_eligible(before) is False
    assert service.practice_is_eligible(at) is True
    assert service.practice_is_eligible(after) is True

    job.perform(str(before.id), "welcome")
    assert sent == []
    job.perform(str(at.id), "welcome")
    job.perform(str(after.id), "welcome")
    assert len(sent) == 2


def test_managed_shell_skipped_at_send_time(enable_emails, sent: list[dict]):
    """Skip managed shells even when acquisition_source looks self-serve."""

    practice, _doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))
    practice.negotiated_baa_required = True
    practice.save()

    job.perform(str(practice.id), "welcome")

    assert sent == []


def test_managed_practice_gets_nothing(enable_emails, sent: list[dict]):
    practice, _doctor = _practice(
        managed=True,
        created_at=_TEST_CUTOFF + timedelta(hours=1),
    )

    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")

    assert sent == []


def test_pre_cutoff_practice_gets_nothing(enable_emails, sent: list[dict]):
    practice, _doctor = _practice(created_at=_TEST_CUTOFF - timedelta(days=1))

    job.perform(str(practice.id), "welcome")
    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "first_note")

    assert sent == []


def test_nudge_skipped_when_upload_exists(enable_emails, sent: list[dict]):
    practice, doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))
    patient, appointment = _synthetic_visit(doctor)
    VisitAudioFile(
        doctor_id=doctor.id,
        patient_id=patient.id,
        appointment_id=appointment.id,
        azure_file_name="synthetic-visit.wav",
    ).save()

    job.perform(str(practice.id), "nudge")
    job.perform(str(practice.id), "nudge")

    assert sent == []


def test_nudge_skipped_when_scribe_transcript_exists(enable_emails, sent: list[dict]):
    """Scribe imports persist AIVisitTranscript (see app/commands/scribe_transcript)."""

    practice, doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))
    _synthetic_transcript(doctor)

    job.perform(str(practice.id), "nudge")

    assert sent == []


def test_nudge_skipped_when_zoom_transcript_exists(enable_emails, sent: list[dict]):
    """Zoom/Recall capture also persists AIVisitTranscript."""

    practice, doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))
    _synthetic_transcript(doctor)

    job.perform(str(practice.id), "nudge")

    assert sent == []


def test_nudge_skipped_when_note_only_exists(enable_emails, sent: list[dict]):
    """Generated visit notes are AIVisitNote rows scoped to the clinician."""

    practice, doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))
    transcript = _synthetic_transcript(doctor)
    schema = DoctorNoteSchema(
        doctor_id=doctor.id,
        note_type="Synthetic Onboarding Schema",
        fields={"Summary": "Synthetic instruction"},
    ).save()
    AIVisitNote(
        doctor_id=doctor.id,
        appointment_id=transcript.appointment_id,
        ai_transcript_id=transcript.id,
        doctor_note_schema_id=schema.id,
        note={"Summary": "synthetic"},
    ).save()

    job.perform(str(practice.id), "nudge")

    assert sent == []


def test_nudge_sent_when_no_visit_activity(enable_emails, sent: list[dict]):
    practice, doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))

    job.perform(str(practice.id), "nudge")

    assert len(sent) == 1
    assert sent[0]["to"] == doctor.email
    assert sent[0]["subject"] == _EXPECTED_SUBJECTS["nudge"]
    html, text = render_email(
        sent[0]["template_path"], sent[0]["context"] | {"subject": sent[0]["subject"]}
    )
    _assert_clean_layout(html)
    for fragment in _EXPECTED_COPY["nudge"]:
        assert fragment in html
        assert fragment in text


def test_nudge_not_suppressed_by_other_practice_activity(
    enable_emails, sent: list[dict]
):
    practice, _doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))
    _other_practice, other_doctor = _practice(
        created_at=_TEST_CUTOFF + timedelta(hours=1)
    )
    other_transcript = _synthetic_transcript(other_doctor)
    other_schema = DoctorNoteSchema(
        doctor_id=other_doctor.id,
        note_type="Other Practice Schema",
        fields={"Summary": "Synthetic instruction"},
    ).save()
    AIVisitNote(
        doctor_id=other_doctor.id,
        appointment_id=other_transcript.appointment_id,
        ai_transcript_id=other_transcript.id,
        doctor_note_schema_id=other_schema.id,
        note={"Summary": "synthetic"},
    ).save()

    job.perform(str(practice.id), "nudge")

    assert len(sent) == 1
    assert sent[0]["subject"] == _EXPECTED_SUBJECTS["nudge"]


def test_nudge_never_sends_twice(enable_emails, sent: list[dict]):
    from sqlmodel import select

    practice, _doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))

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

    practice, _doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))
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
    practice, _doctor = _practice(created_at=_TEST_CUTOFF + timedelta(hours=1))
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
