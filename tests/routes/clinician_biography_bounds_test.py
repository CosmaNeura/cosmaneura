"""Biography must be rejected before it is stored or copied into a model prompt.

These tests describe the required bound. They fail while a signed-in clinician
can store an unbounded biography and later note or intake jobs embed that
value in the system prompt.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from app.jobs import summarize
from app.jobs.intake import generate_questions
from app.jobs.intake import summarize as intake_summarize
from app.server import api_app
from app.services.doctor_access import doctor_access_in_force

from activemodel.session_manager import get_engine, get_session
from app.models.ai_visit_transcript import AIVisitTranscript, TranscriptEntry
from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.doctor_note_schema import DoctorNoteSchema
from app.models.intake.intake import ExternalIntakeData, Intake, IntakeSchemaQuestion
from app.models.patient import Patient
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from tests.routes.utils import get_clerk_dev_user

# Same order of magnitude as note-customization instructions: a few thousand
# characters, enforced on the request and on the doctor.biography column.
MAX_CLINICIAN_BIOGRAPHY_CHARACTERS = 4000
MULTI_MEGABYTE_CHARACTERS = 2_000_000


def _authed_doctor() -> Doctor:
    _, _, clerk_user = get_clerk_dev_user()
    return Doctor.find_or_create_by(clerk_id=clerk_user.id)


def _completion(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def _model_reply(content: str, *, json_object: bool) -> SimpleNamespace:
    if "Extract the appointment type" in content:
        return _completion(
            json.dumps(
                {
                    "reason": "Synthetic concern",
                    "appointment_type": "Consultation",
                    "additional_info": "No additional synthetic detail",
                    "appointment_category": None,
                }
            )
        )
    if "Generate at least 3 questions" in content:
        return _completion(
            json.dumps(
                {
                    "chief_complaint": "Synthetic concern",
                    "appointment_type": "Consultation",
                    "relation_to_previous_visit": None,
                    "questions": [
                        {
                            "order": 0,
                            "question": "How long has this been present?",
                            "required_details": "Duration",
                        }
                    ],
                }
            )
        )
    if json_object:
        return _completion(json.dumps({"Subjective": "Synthetic draft"}))
    return _completion("Synthetic summary text. " * 6)


def _install_model_client(monkeypatch, module, recorded: list[str]) -> None:
    # The OpenAI client constructs a new completions resource on each access,
    # so replacing one instance's create method does not intercept the call.
    def create(**kwargs):
        content = kwargs["messages"][0]["content"]
        assert isinstance(content, str)
        recorded.append(content)
        return _model_reply(
            content,
            json_object=kwargs.get("response_format") == {"type": "json_object"},
        )

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    monkeypatch.setattr(module, "openai", client)


def _record_model_calls(monkeypatch, module):
    recorded: list[str] = []
    if hasattr(module, "should_use_test_openai_fallback"):
        monkeypatch.setattr(module, "should_use_test_openai_fallback", lambda: False)
    _install_model_client(monkeypatch, module, recorded)
    return recorded


def _visit_context(
    doctor: Doctor,
) -> tuple[AIVisitTranscript, DoctorNoteSchema, Intake]:
    patient = Patient(
        doctor_id=doctor.id,
        name="Synthetic Biography Patient",
        date_of_birth=datetime(1990, 1, 1, tzinfo=UTC),
    ).save()
    appointment = Appointment(
        doctor_id=doctor.id,
        patient_id=patient.id,
        external_id=None,
        appointment_date=datetime(2026, 6, 1, tzinfo=UTC),
        appointment_name="Synthetic visit",
    ).save()
    intake = Intake(
        doctor_id=doctor.id,
        appointment_id=appointment.id,
        external_intake_data={"type": "Synthetic consultation"},
        cleaned_external_intake_data=ExternalIntakeData(
            reason_for_visit="Synthetic concern",
            appointment_type="Consultation",
            additional_info="No additional synthetic detail",
        ),
        intake_questions=[
            IntakeSchemaQuestion(
                order=1,
                question="How long has this been present?",
                required_details="Duration",
                answer="A few days",
            )
        ],
    ).save()
    transcript = AIVisitTranscript(
        doctor_id=doctor.id,
        patient_id=patient.id,
        appointment_id=appointment.id,
        duration=30,
        transcript_data=[
            TranscriptEntry(
                speaker="Clinician",
                content="Synthetic greeting",
                startTime=0,
                endTime=1000,
            )
        ],
    ).save()
    schema = DoctorNoteSchema(
        doctor_id=doctor.id,
        note_type=f"Synthetic SOAP {uuid4().hex}",
        fields={"Subjective": "Recorded complaint"},
    ).save()
    return transcript, schema, intake


def _prompt_texts(
    doctor: Doctor,
    transcript: AIVisitTranscript,
    schema: DoctorNoteSchema,
    intake: Intake,
) -> dict[str, str]:
    # Visit-note jobs load the clinician inside the builder. Scribe capture
    # passes the same builder an explicit copy of the stored biography.
    visit_prompt = summarize.build_structured_prompt(
        transcript,
        None,
        schema,
        action_items="",
    )
    scribe_prompt = summarize.build_structured_prompt(
        transcript,
        None,
        schema,
        action_items="",
        doctor=doctor,
        source_indexes=True,
    )
    return {
        "visit_note": visit_prompt,
        "scribe_capture_note": scribe_prompt,
        "intake_extraction": generate_questions.extraction_prompt(intake, doctor),
        "intake_questions": generate_questions.generate_questions_prompt(
            intake, doctor
        ),
        "intake_summary": intake_summarize.generate_prompt(intake),
    }


def _post_biography(client: TestClient, biography: str | None):
    return client.post(
        api_app.url_path_for("update_settings_data"),
        json={"biography": biography},
    )


def test_signed_in_clinician_cannot_store_or_send_a_multi_megabyte_biography(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    doctor = _authed_doctor()
    assert doctor_access_in_force(doctor)
    kept = "Synthetic short biography"
    doctor.biography = kept
    doctor.save()
    other = Doctor(
        clerk_id=f"user_other_biography_{uuid4().hex}",
        email=f"other-biography-{uuid4().hex}@example.com",
        biography="other-kept",
    ).save()

    payload = "B" * MULTI_MEGABYTE_CHARACTERS
    response = _post_biography(authenticated_client, payload)
    stored = Doctor.one(id=doctor.id)
    untouched = Doctor.one(id=other.id)
    settings = authenticated_client.get(api_app.url_path_for("settings_data"))
    transcript, schema, intake = _visit_context(stored)
    prompts = _prompt_texts(stored, transcript, schema, intake)

    question_calls = _record_model_calls(monkeypatch, generate_questions)
    summary_calls = _record_model_calls(monkeypatch, intake_summarize)
    note_calls = _record_model_calls(monkeypatch, summarize)
    generate_questions.extract_intake_data(intake, stored)
    generate_questions.generate_intake_questions(intake, stored)
    intake_summarize.generate_intake_summary(intake)
    summarize.generate_clinical_note(transcript, None, schema)

    sent = question_calls + summary_calls + note_calls
    embedded = [name for name, text in prompts.items() if payload in text]
    sent_with_payload = sum(payload in text for text in sent)
    settings_biography = settings.json().get("biography") if settings.content else None
    stored_length = len(stored.biography or "")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
        f"status={response.status_code} stored_length={stored_length} "
        f"settings_length={len(settings_biography or '')} embedded={embedded} "
        f"model_calls_with_payload={sent_with_payload}"
    )
    assert stored.biography == kept
    assert stored_length <= MAX_CLINICIAN_BIOGRAPHY_CHARACTERS
    assert untouched.biography == "other-kept"
    assert settings.status_code == status.HTTP_200_OK
    assert settings.json()["doctor_id"] == str(doctor.id)
    assert settings_biography == kept
    assert not embedded
    assert sent_with_payload == 0
    assert all(len(text) < MULTI_MEGABYTE_CHARACTERS for text in sent)


def test_biography_one_past_the_cap_is_rejected_before_it_is_stored(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    kept = "C" * MAX_CLINICIAN_BIOGRAPHY_CHARACTERS
    doctor.biography = kept
    doctor.save()

    response = _post_biography(
        authenticated_client, "D" * (MAX_CLINICIAN_BIOGRAPHY_CHARACTERS + 1)
    )
    stored = Doctor.one(id=doctor.id)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert stored.biography == kept


def test_biography_at_the_cap_is_stored_and_copied_into_every_prompt(
    authenticated_client: TestClient,
):
    doctor = _authed_doctor()
    biography = "E" * MAX_CLINICIAN_BIOGRAPHY_CHARACTERS
    response = _post_biography(authenticated_client, biography)
    stored = Doctor.one(id=doctor.id)
    transcript, schema, intake = _visit_context(stored)
    prompts = _prompt_texts(stored, transcript, schema, intake)
    settings = authenticated_client.get(api_app.url_path_for("settings_data"))

    assert response.status_code == status.HTTP_200_OK
    assert stored.biography == biography
    assert settings.status_code == status.HTTP_200_OK
    assert settings.json()["biography"] == biography
    assert all(biography in text for text in prompts.values())


def test_null_biography_is_still_accepted(authenticated_client: TestClient):
    doctor = _authed_doctor()
    doctor.biography = "clear-me"
    doctor.save()

    response = _post_biography(authenticated_client, None)
    stored = Doctor.one(id=doctor.id)

    assert response.status_code == status.HTTP_200_OK
    assert stored.biography is None


def test_biography_column_rejects_more_than_four_thousand_characters():
    doctor = Doctor(
        clerk_id=f"user_biography_column_{uuid4().hex}",
        email=f"biography-column-{uuid4().hex}@example.com",
        biography="kept",
    ).save()
    with get_engine().connect() as connection:
        column = connection.execute(
            text(
                """
                SELECT data_type, character_maximum_length
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'doctor'
                  AND column_name = 'biography'
                """
            )
        ).one()

    overflow = "Z" * (MAX_CLINICIAN_BIOGRAPHY_CHARACTERS + 1)
    doctor.biography = overflow
    rejected = False
    try:
        doctor.save()
    except SQLAlchemyError:
        rejected = True
        with get_session() as session:
            session.rollback()
    reloaded = Doctor.one(id=doctor.id)

    assert column.character_maximum_length == MAX_CLINICIAN_BIOGRAPHY_CHARACTERS, (
        f"doctor.biography is {column.data_type} "
        f"character_maximum_length={column.character_maximum_length}"
    )
    assert rejected
    assert reloaded.biography == "kept"
