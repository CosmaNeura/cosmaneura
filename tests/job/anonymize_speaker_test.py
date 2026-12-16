# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false, reportArgumentType=false, reportReturnType=false, reportOptionalOperand=false, reportCallIssue=false

"""Closed-set speaker mapping for the non-PHI retained transcript copy.

Zoom/Recall paths can leave display names or "Unverified speaker (<name>)" in
the PHI transcript. Those must never be copied into ai_visit_transcript_non_phi.
"""

import json
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.jobs.anonymize import _closed_set_speaker, perform

from app.models.ai_visit_transcript import AIVisitTranscript, TranscriptEntry
from app.models.ai_visit_transcript_non_phi import AIVisitTranscriptNonPHI
from app.models.appointment import Appointment
from app.models.patient import Patient

_ALLOWED = frozenset({"Doctor", "Patient", "Other", "Unknown"})
_FAKE_NAME = "Jane Testperson"


def _seed_transcript(entries: list[TranscriptEntry]) -> AIVisitTranscript:
    patient = Patient.where(Patient.name == "Samwise Gamgee").one()
    appt = Appointment.where(Appointment.patient_id == patient.id).one()
    return AIVisitTranscript(
        doctor_id=appt.doctor_id,
        appointment_id=appt.id,
        patient_id=patient.id,
        duration=60,
        transcript_data=entries,
    ).save()


def _latest_non_phi() -> AIVisitTranscriptNonPHI:
    return (
        AIVisitTranscriptNonPHI.select()
        .order_by(AIVisitTranscriptNonPHI.id.desc())
        .limit(1)
        .one()
    )


def _assert_closed_set_row(row: AIVisitTranscriptNonPHI, *, forbidden: str) -> None:
    """Assert every stored speaker is closed-set and the fake name is absent."""
    serialized = json.dumps(
        [entry.model_dump() for entry in row.data],
        sort_keys=True,
        default=str,
    )
    assert forbidden not in serialized
    for entry in row.data:
        assert entry.speaker in _ALLOWED
        assert "source_speaker_id" not in entry.model_dump()
        assert forbidden not in entry.speaker
        assert forbidden not in entry.content


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Doctor", "Doctor"),
        ("Patient", "Patient"),
        ("Other", "Other"),
        ("Unknown", "Unknown"),
        ("doctor", "Unknown"),
        ("patient", "Unknown"),
        ("", "Unknown"),
        (None, "Unknown"),
        (123, "Unknown"),
        (f"Unverified speaker ({_FAKE_NAME})", "Unknown"),
        (_FAKE_NAME, "Unknown"),
    ],
)
def test_closed_set_speaker_mapping(raw: object, expected: str) -> None:
    assert _closed_set_speaker(raw) == expected


def test_perform_one_speaker_maps_raw_label_to_unknown() -> None:
    transcript = _seed_transcript(
        [
            TranscriptEntry(
                speaker=f"Unverified speaker ({_FAKE_NAME})",
                content="Synthetic one-speaker utterance.",
                startTime=0,
                endTime=1000,
                source_speaker_id=uuid4(),
            ),
        ]
    )

    with patch("app.jobs.anonymize.deidentify", side_effect=lambda s: f"DEID({s})"):
        perform(transcript.id)

    row = _latest_non_phi()
    assert [entry.speaker for entry in row.data] == ["Unknown"]
    _assert_closed_set_row(row, forbidden=_FAKE_NAME)


def test_perform_three_speakers_keeps_doctor_patient_maps_third() -> None:
    transcript = _seed_transcript(
        [
            TranscriptEntry(
                speaker="Doctor",
                content="Synthetic doctor turn.",
                startTime=0,
                endTime=1000,
            ),
            TranscriptEntry(
                speaker="Patient",
                content="Synthetic patient turn.",
                startTime=1000,
                endTime=2000,
            ),
            TranscriptEntry(
                speaker=f"Unverified speaker ({_FAKE_NAME})",
                content="Synthetic third-party turn.",
                startTime=2000,
                endTime=3000,
                source_speaker_id=uuid4(),
            ),
        ]
    )

    with patch("app.jobs.anonymize.deidentify", side_effect=lambda s: f"DEID({s})"):
        perform(transcript.id)

    row = _latest_non_phi()
    assert [entry.speaker for entry in row.data] == ["Doctor", "Patient", "Unknown"]
    _assert_closed_set_row(row, forbidden=_FAKE_NAME)


def test_perform_unverified_speaker_label_never_lands_in_non_phi() -> None:
    label = f"Unverified speaker ({_FAKE_NAME})"
    transcript = _seed_transcript(
        [
            TranscriptEntry(
                speaker="Doctor",
                content="Synthetic greeting.",
                startTime=0,
                endTime=500,
            ),
            TranscriptEntry(
                speaker=label,
                content="Synthetic reply mentioning nothing identifying.",
                startTime=500,
                endTime=1500,
            ),
        ]
    )

    with patch("app.jobs.anonymize.deidentify", side_effect=lambda s: f"DEID({s})"):
        perform(transcript.id)

    row = _latest_non_phi()
    assert [entry.speaker for entry in row.data] == ["Doctor", "Unknown"]
    _assert_closed_set_row(row, forbidden=_FAKE_NAME)
    assert label not in json.dumps(
        [entry.model_dump() for entry in row.data], default=str
    )


def test_perform_failed_labeling_raw_display_names_become_unknown() -> None:
    """When label_speakers fails, Recall keeps raw Zoom participant names."""
    other_fake = "Alex Exampleperson"
    transcript = _seed_transcript(
        [
            TranscriptEntry(
                speaker=_FAKE_NAME,
                content="Synthetic provider display-name turn.",
                startTime=0,
                endTime=1000,
            ),
            TranscriptEntry(
                speaker=other_fake,
                content="Synthetic second display-name turn.",
                startTime=1000,
                endTime=2000,
            ),
            TranscriptEntry(
                speaker="Patient",
                content="Synthetic already-labeled patient turn.",
                startTime=2000,
                endTime=3000,
            ),
        ]
    )

    with patch("app.jobs.anonymize.deidentify", side_effect=lambda s: f"DEID({s})"):
        perform(transcript.id)

    row = _latest_non_phi()
    assert [entry.speaker for entry in row.data] == ["Unknown", "Unknown", "Patient"]
    _assert_closed_set_row(row, forbidden=_FAKE_NAME)
    serialized = json.dumps([entry.model_dump() for entry in row.data], default=str)
    assert other_fake not in serialized
