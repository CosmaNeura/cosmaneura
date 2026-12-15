"""Clerk web surface for capture-note source refs (same shape as agent reader)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from fastapi import status
from fastapi.testclient import TestClient
from typeid import TypeID

from app.configuration import scribe_capture as scribe_capture_config
from app.server import api_app
from app.services import scribe_capture_notes as notes

from app.models.ai_visit_note import AIVisitNote
from app.models.ai_visit_transcript import AIVisitTranscript
from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.patient import Patient

from tests.factories import DoctorNoteSchemaFactory
from tests.routes.utils import get_clerk_dev_user

SOURCE_REFS_SHAPE = {
    "version": 1,
    "note_id": "visit_note_placeholder",
    "sections": [
        {
            "section": "plan",
            "sentences": [
                {
                    "text": "Continue supportive care.",
                    "turn_ids": ["t1"],
                    "status": "supported",
                }
            ],
        },
        {
            "section": "objective",
            "sentences": [
                {
                    "text": "I take metformin 500 mg twice daily.",
                    "turn_ids": ["t2"],
                    "status": "quote_fallback",
                }
            ],
        },
        {
            "section": "history",
            "sentences": [
                {
                    "text": "Review required for unsupported timing.",
                    "turn_ids": ["t3"],
                    "status": "review_required",
                }
            ],
        },
    ],
    "turns": [
        {
            "turn_id": "t1",
            "speaker": "Doctor",
            "text": "We'll continue supportive care.",
        },
        {
            "turn_id": "t2",
            "speaker": "Patient",
            "text": "I take metformin 500 mg twice daily.",
        },
        {
            "turn_id": "t3",
            "speaker": "Doctor",
            "text": "Follow up in two weeks.",
        },
    ],
}


def _enable_prose(monkeypatch, *, enabled: bool = True):
    settings = replace(
        scribe_capture_config.SCRIBE_CAPTURE_SETTINGS,
        prose_notes_enabled=enabled,
        prose_notes_doctor_ids=frozenset(),
    )
    monkeypatch.setattr(scribe_capture_config, "SCRIBE_CAPTURE_SETTINGS", settings)
    monkeypatch.setattr(
        "app.routes.internal.SCRIBE_CAPTURE_SETTINGS",
        settings,
    )
    return settings


def _own_note():
    _, _, clerk_user = get_clerk_dev_user()
    doctor = Doctor.find_or_create_by(clerk_id=clerk_user.id)
    patient = Patient(
        doctor_id=doctor.id,
        name="Synthetic source-refs patient",
        date_of_birth=datetime(2000, 1, 1),
    ).save()
    appointment = Appointment(
        doctor_id=doctor.id,
        patient_id=patient.id,
        appointment_date=datetime.now(UTC),
        external_id=None,
    ).save()
    transcript = AIVisitTranscript(
        doctor_id=doctor.id,
        patient_id=patient.id,
        appointment_id=appointment.id,
        duration=1,
        transcript_data=[],
    ).save()
    schema = DoctorNoteSchemaFactory.build(doctor_id=doctor.id).save()
    note = AIVisitNote(
        doctor_id=doctor.id,
        appointment_id=appointment.id,
        ai_transcript_id=transcript.id,
        doctor_note_schema_id=schema.id,
        note={"Plan": "Synthetic plan"},
    ).save()
    return doctor, note


def _other_doctor_note():
    other = Doctor(
        clerk_id="user_synthetic_other_source_refs_owner", biography=None
    ).save()
    patient = Patient(
        doctor_id=other.id,
        name="Synthetic private source-refs",
        date_of_birth=datetime(2000, 1, 1),
    ).save()
    appointment = Appointment(
        doctor_id=other.id,
        patient_id=patient.id,
        appointment_date=datetime.now(UTC),
        external_id=None,
    ).save()
    transcript = AIVisitTranscript(
        doctor_id=other.id,
        patient_id=patient.id,
        appointment_id=appointment.id,
        duration=1,
        transcript_data=[],
    ).save()
    schema = DoctorNoteSchemaFactory.build(doctor_id=other.id).save()
    note = AIVisitNote(
        doctor_id=other.id,
        appointment_id=appointment.id,
        ai_transcript_id=transcript.id,
        doctor_note_schema_id=schema.id,
        note={"Plan": "Other doctor plan"},
    ).save()
    return note


def test_setting_off_returns_visit_unavailable(
    authenticated_client: TestClient, monkeypatch
):
    _enable_prose(monkeypatch, enabled=False)
    _, note = _own_note()
    response = authenticated_client.get(
        api_app.url_path_for("capture_note_source_refs", note_id=note.id)
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {"detail": "Visit unavailable"}
    assert "no-store" in response.headers["cache-control"]


def test_other_doctors_note_matches_note_detail_denial(
    authenticated_client: TestClient, monkeypatch
):
    _enable_prose(monkeypatch, enabled=True)
    foreign = _other_doctor_note()
    missing = TypeID(prefix="visit_note")
    responses = [
        authenticated_client.get(
            api_app.url_path_for("capture_note_source_refs", note_id=value)
        )
        for value in (foreign.id, missing)
    ]
    for response in responses:
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json() == {"detail": "Visit unavailable"}
        assert "no-store" in response.headers["cache-control"]
        assert "Synthetic private source-refs" not in response.text


def test_unauthenticated_is_denied(client: TestClient, monkeypatch):
    _enable_prose(monkeypatch, enabled=True)
    response = client.get(
        api_app.url_path_for(
            "capture_note_source_refs", note_id=TypeID(prefix="visit_note")
        )
    )
    assert response.status_code in {
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    }


def test_setting_on_returns_contract_shape(
    authenticated_client: TestClient, monkeypatch
):
    _enable_prose(monkeypatch, enabled=True)
    _, note = _own_note()
    expected = {**SOURCE_REFS_SHAPE, "note_id": str(note.id)}

    def load(*, doctor_id, note_id, capture_settings):
        assert str(doctor_id)
        assert note_id == str(note.id)
        assert capture_settings.prose_notes_enabled is True
        return expected

    monkeypatch.setattr(notes, "read_capture_note_source_refs_for_doctor", load)
    monkeypatch.setattr(
        "app.routes.internal.scribe_capture_notes.read_capture_note_source_refs_for_doctor",
        load,
    )
    response = authenticated_client.get(
        api_app.url_path_for("capture_note_source_refs", note_id=note.id)
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.json() == expected
    assert "no-store" in response.headers["cache-control"]


def test_missing_refs_never_block_with_visit_unavailable(
    authenticated_client: TestClient, monkeypatch
):
    _enable_prose(monkeypatch, enabled=True)
    _, note = _own_note()

    def missing(*, doctor_id, note_id, capture_settings):
        raise notes.CaptureNoteDisabled

    monkeypatch.setattr(
        "app.routes.internal.scribe_capture_notes.read_capture_note_source_refs_for_doctor",
        missing,
    )
    response = authenticated_client.get(
        api_app.url_path_for("capture_note_source_refs", note_id=note.id)
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {"detail": "Visit unavailable"}
