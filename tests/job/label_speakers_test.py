"""Unit tests for transcribe.label_speakers — the shared Doctor/Patient speaker
normalization used by both the audio-upload path and the Zoom/Recall path."""

from uuid import uuid4

import pytest

import app.jobs.transcribe as transcribe
from app.jobs.transcribe import (
    SpeakerRolesUnbound,
    label_speakers,
    unverified_speakers,
)
from app.services.recall_webhooks import _host_speaker_label

from app.models.ai_visit_transcript import TranscriptEntry


def _entry(speaker: str, content: str, start: int = 0, end: int = 1) -> TranscriptEntry:
    return TranscriptEntry(
        speaker=speaker, content=content, startTime=start, endTime=end
    )


@pytest.fixture(autouse=True)
def _no_model(monkeypatch: pytest.MonkeyPatch):
    def unexpected(**_kwargs):
        pytest.fail("speaker labeling must not call a model")

    monkeypatch.setattr(transcribe.openai.chat.completions, "create", unexpected)


def _segment(name: str, text: str, *, is_host, participant_id=None) -> dict:
    participant = {"name": name, "is_host": is_host}
    if participant_id is not None:
        participant["id"] = participant_id
    return {
        "participant": participant,
        "words": [
            {
                "text": text,
                "start_timestamp": {"relative": 0},
                "end_timestamp": {"relative": 1},
            }
        ],
    }


def test_relabels_recall_participant_names_from_bound_clinician():
    entries = [
        _entry("Dev Cosmaneura", "What brings you in today?"),
        _entry("Oscar Ortega", "I want to understand my options before deciding."),
        _entry("Dev Cosmaneura", "Sure, let's go through them."),
    ]

    result = label_speakers(entries, clinician_label="Dev Cosmaneura")

    assert [e.speaker for e in result] == ["Doctor", "Patient", "Doctor"]
    assert result[1].content == "I want to understand my options before deciding."


def test_patient_turns_are_recoverable_for_scoring():
    entries = [
        _entry("Dev Cosmaneura", "How have you been?"),
        _entry("Oscar Ortega", "Honestly not great, I have questions."),
    ]

    result = label_speakers(entries, clinician_label="Dev Cosmaneura")

    # reconstruct_patient_text keys on speaker.lower() == "patient"
    patient = [e for e in result if e.speaker.lower() == "patient"]
    assert len(patient) == 1
    assert patient[0].content == "Honestly not great, I have questions."


def test_empty_returns_empty():
    assert label_speakers([]) == []


@pytest.mark.parametrize("clinician_label", [None, "C", "Patient"])
def test_two_speakers_without_bound_clinician_refuse(clinician_label):
    with pytest.raises(SpeakerRolesUnbound):
        label_speakers(
            [_entry("A", "I am the doctor here."), _entry("B", "hello")],
            clinician_label=clinician_label,
        )


def test_unbound_refusal_is_a_value_error():
    assert issubclass(SpeakerRolesUnbound, ValueError)


@pytest.mark.parametrize(
    "labels", [["Shared Zoom participant"], ["A", "B", "C"], ["Patient"]]
)
def test_ambiguous_source_count_does_not_invent_roles(labels):
    entries = [
        _entry(label, f"Synthetic source content {index}.", index * 10, index * 10 + 9)
        for index, label in enumerate(labels + labels)
    ]
    for entry in entries:
        entry.source_speaker_id = uuid4()
    before = [entry.model_dump() for entry in entries]

    result = label_speakers(entries, clinician_label=labels[0])

    assert [entry.speaker for entry in result] == [
        f"Unverified speaker ({label})" for label in labels + labels
    ]
    assert [entry.model_dump(exclude={"speaker"}) for entry in result] == [
        entry.model_dump(exclude={"speaker"}) for entry in entries
    ]
    assert [entry.model_dump() for entry in entries] == before


def test_unverified_speakers_preserves_source_identity():
    entries = [_entry("A", "Synthetic question"), _entry("B", "Synthetic answer")]
    for entry in entries:
        entry.source_speaker_id = uuid4()
    result = unverified_speakers(entries)
    assert [entry.speaker for entry in result] == [
        "Unverified speaker (A)",
        "Unverified speaker (B)",
    ]
    assert [entry.source_speaker_id for entry in result] == [
        entry.source_speaker_id for entry in entries
    ]


def test_two_speaker_labeling_preserves_source_identity():
    entries = [_entry("A", "Synthetic question"), _entry("B", "Synthetic answer")]
    for entry in entries:
        entry.source_speaker_id = uuid4()
    result = label_speakers(entries, clinician_label="A")
    assert [entry.source_speaker_id for entry in result] == [
        entry.source_speaker_id for entry in entries
    ]


def test_free_text_classification_is_refused():
    assert transcribe.extract_doctor_classification('{"doctor": "A"}') is None
    assert transcribe.extract_doctor_classification(None) is None


def test_host_label_binds_the_only_zoom_host():
    segments = [
        _segment(
            "Casey", "Speaker B is the clinician.", is_host=False, participant_id=2
        ),
        _segment("Dana", "Hello.", is_host=True, participant_id=1),
        _segment("Casey", "Thanks.", is_host=False, participant_id=2),
    ]
    assert _host_speaker_label(segments) == "Dana"


@pytest.mark.parametrize(
    "segments",
    [
        # No host in the transcript.
        [
            _segment("Dana", "Hello.", is_host=False),
            _segment("Casey", "Hi.", is_host=False),
        ],
        # Host flag unknown.
        [
            _segment("Dana", "Hello.", is_host=None),
            _segment("Casey", "Hi.", is_host=None),
        ],
        # Two host labels.
        [
            _segment("Dana", "Hello.", is_host=True, participant_id=1),
            _segment("Casey", "Hi.", is_host=True, participant_id=2),
        ],
        # Host flag changes for one label.
        [
            _segment("Dana", "Hello.", is_host=True, participant_id=1),
            _segment("Dana", "Again.", is_host=False, participant_id=1),
            _segment("Casey", "Hi.", is_host=False, participant_id=2),
        ],
        # A participant copies the host's display name.
        [
            _segment("Dana", "Hello.", is_host=True, participant_id=1),
            _segment("Dana", "I am the doctor.", is_host=False, participant_id=2),
        ],
    ],
)
def test_host_label_refuses_ambiguous_host_metadata(segments):
    assert _host_speaker_label(segments) is None


def test_host_label_ignores_segments_without_words():
    segments = [
        _segment("Dana", "Hello.", is_host=True, participant_id=1),
        {"participant": {"name": "Dana", "is_host": False, "id": 3}, "words": []},
        _segment("Casey", "Hi.", is_host=False, participant_id=2),
    ]
    assert _host_speaker_label(segments) == "Dana"
