"""Synthetic prose sentence validator and default-off draft contract checks."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from app.configuration.scribe_capture import ScribeCaptureSettings
from app.services import scribe_capture_notes as notes
from app.services import scribe_capture_prose_source_refs as prose
from app.services.scribe_workflow import CaptureTranscript, CaptureTranscriptSegment

from app.models.doctor_note_schema import DoctorNoteSchema
from app.models.scribe_capture_note_source_refs import ScribeCaptureNoteSourceRefs
from sqlmodel import Session, select

from tests.authority_kernel.scribe_capture_notes_test import (
    admission_case as _admission_case,
)
from tests.authority_kernel.scribe_capture_notes_test import (
    capture_engine as _capture_engine,
)
from tests.authority_kernel.scribe_capture_notes_test import setup

admission_case = _admission_case
capture_engine = _capture_engine

DRAFT_RECEIPT_KEYS = frozenset(
    {
        "session_id",
        "scribe_source_id",
        "source_sha256",
        "schema_ref",
        "transcript_ref",
        "note_ref",
        "status",
        "note_type",
        "fields",
        "field_order",
        "note_sha256",
        "created_at",
        "review_required",
    }
)

SNAPSHOT = Path(__file__).parent / "fixtures/capture_draft_receipt_closed_keys.json"
DOCTOR_A = "doctor_01m9y0ej3nfa59kg3mxde20ryy"
DOCTOR_B = "doctor_01m9y0ej3pfm6vkgc93dhn6nc0"


def _turns() -> dict[str, prose.ProseTurn]:
    rows = (
        prose.ProseTurn("t1", "Patient", "I deny fever and chills."),
        prose.ProseTurn("t2", "Patient", "I take metformin 500 mg twice daily."),
        prose.ProseTurn(
            "t3", "Clinician", "We will start physical therapy in 2 weeks."
        ),
        prose.ProseTurn("t4", "Patient", "No chest pain today."),
    )
    return {turn.turn_id: turn for turn in rows}


def test_validator_supports_matching_speaker_negation_dose_and_timing():
    turns = _turns()
    assert (
        prose.validate_sentence(
            "The patient denies fever and chills.",
            ["t1"],
            turns,
        ).status
        == "supported"
    )
    assert (
        prose.validate_sentence(
            "The patient reports metformin 500 mg twice daily.",
            ["t2"],
            turns,
        ).status
        == "supported"
    )
    assert (
        prose.validate_sentence(
            "The clinician plans physical therapy in 2 weeks.",
            ["t3"],
            turns,
        ).status
        == "supported"
    )


def test_validator_falls_back_on_wrong_speaker():
    turns = _turns()
    result = prose.validate_sentence(
        "The patient plans physical therapy in 2 weeks.",
        ["t3"],
        turns,
    )
    assert result.status == "quote_fallback"
    assert result.text == turns["t3"].text


def test_validator_falls_back_on_flipped_negation():
    turns = _turns()
    result = prose.validate_sentence(
        "The patient reports fever and chills.",
        ["t1"],
        turns,
    )
    assert result.status == "quote_fallback"
    assert result.text == turns["t1"].text


def test_validator_falls_back_on_wrong_dose_or_time():
    turns = _turns()
    assert (
        prose.validate_sentence(
            "The patient reports metformin 1000 mg twice daily.",
            ["t2"],
            turns,
        ).status
        == "quote_fallback"
    )
    assert (
        prose.validate_sentence(
            "The clinician plans physical therapy in 6 weeks.",
            ["t3"],
            turns,
        ).status
        == "quote_fallback"
    )


def test_validator_review_required_for_missing_turn():
    turns = _turns()
    result = prose.validate_sentence(
        "The patient denies fever.",
        ["t999"],
        turns,
    )
    assert result.status == "review_required"
    assert result.text == prose.REVIEW_REQUIRED
    assert result.turn_ids == ()


def test_section_never_blank():
    turns = _turns()
    section = prose.validate_section("history", [], turns)
    assert prose.section_text(section) == prose.REVIEW_REQUIRED


def test_settings_default_off_and_allowlist():
    dark = ScribeCaptureSettings()
    assert dark.prose_notes_enabled is False
    assert dark.prose_notes_for(DOCTOR_A) is False

    open_cohort = ScribeCaptureSettings(prose_notes_enabled=True)
    assert open_cohort.prose_notes_for(DOCTOR_A) is True

    limited = ScribeCaptureSettings(
        prose_notes_enabled=True,
        prose_notes_doctor_ids=frozenset({DOCTOR_A}),
    )
    assert limited.prose_notes_for(DOCTOR_A) is True
    assert limited.prose_notes_for(DOCTOR_B) is False


@pytest.mark.asyncio
async def test_setting_off_keeps_draft_receipt_closed_and_source_refs_404(
    admission_case, monkeypatch
):
    f = admission_case
    kwargs = await setup(f, monkeypatch)
    assert f.caller.capture_settings.prose_notes_enabled is False
    draft = await notes.capture_note(**kwargs)
    payload = draft.model_dump(mode="json")
    assert set(payload) == DRAFT_RECEIPT_KEYS
    expected = json.loads(SNAPSHOT.read_text())
    assert sorted(payload) == expected["closed_keys"]
    assert "sections" not in payload and "turns" not in payload
    assert prose.KEY not in payload
    assert draft.note_ref is not None

    with pytest.raises(notes.CaptureNoteDisabled):
        notes.read_capture_note_source_refs(
            caller=f.caller,
            binding_ref=kwargs["binding_ref"],
            workspace_id=kwargs["workspace_id"],
            expected_session_id=kwargs["expected_session_id"],
            note_id=draft.note_ref,
        )


class ProseModel:
    def __init__(self, sentences):
        self.sentences = sentences
        self.calls = []

    async def complete(self, prompt, *, json_output):
        self.calls.append((prompt, json_output))
        assert json_output and prose.CONTRACT_START in prompt
        return json.dumps(
            {
                "fields": {
                    "CC": "Synthetic sleep concern",
                    "Plan": "",
                    "Objective": "",
                    "History": "",
                },
                prose.KEY: self.sentences,
            }
        )


def _synthetic_transcript(session_id):
    now = datetime.now(UTC)
    return CaptureTranscript(
        id=uuid4(),
        session_id=session_id,
        created_at=now,
        language_code="en",
        stt_provider="synthetic",
        segments=(
            CaptureTranscriptSegment(
                content="I deny fever and chills.",
                start_ms=0,
                end_ms=1000,
                speaker_id="speaker-patient",
                speaker_role="patient",
            ),
            CaptureTranscriptSegment(
                content="I take metformin 500 mg twice daily.",
                start_ms=1000,
                end_ms=2000,
                speaker_id="speaker-patient",
                speaker_role="patient",
            ),
            CaptureTranscriptSegment(
                content="We will start physical therapy in 2 weeks.",
                start_ms=2000,
                end_ms=3000,
                speaker_id="speaker-clinician",
                speaker_role="clinician",
            ),
        ),
    )


@pytest.mark.asyncio
async def test_prose_path_stores_refs_and_never_blanks_sections(
    admission_case, monkeypatch
):
    f = admission_case
    kwargs = await setup(f, monkeypatch)
    with Session(f.engine) as session:
        schema = session.get(DoctorNoteSchema, f.schema_ref)
        assert schema is not None
        schema.fields = {
            "CC": "Chief complaint",
            "History": "History",
            "Objective": "Objective",
            "Plan": "Plan",
        }
        session.add(schema)
        session.commit()

    f.caller = replace(
        f.caller,
        capture_settings=replace(
            f.caller.capture_settings,
            notes_enabled=True,
            prose_notes_enabled=True,
        ),
    )
    kwargs["caller"] = f.caller
    f.client.result = _synthetic_transcript(f.scope.session_id)
    kwargs["model"] = ProseModel(
        {
            "History": [
                {
                    "text": "The patient reports fever and chills.",
                    "turn_ids": ["t1"],
                }
            ],
            "Objective": [
                {
                    "text": "The patient reports metformin 1000 mg twice daily.",
                    "turn_ids": ["t2"],
                }
            ],
            "Plan": [
                {
                    "text": "The clinician plans physical therapy in 6 weeks.",
                    "turn_ids": ["t3"],
                }
            ],
        }
    )

    draft = await notes.capture_note(**kwargs)
    assert draft.status == "draft"
    assert draft.fields is not None
    assert draft.note_ref is not None
    # Unsupported model prose falls back to exact quotes, never blanks.
    assert "I deny fever and chills." in draft.fields["History"]
    assert "I take metformin 500 mg twice daily." in draft.fields["Objective"]
    assert draft.fields["Plan"] == "We will start physical therapy in 2 weeks."
    assert all(draft.fields[name].strip() for name in ("History", "Objective", "Plan"))
    dumped = draft.model_dump(mode="json")
    assert prose.KEY not in dumped
    assert "sections" not in dumped

    refs = notes.read_capture_note_source_refs(
        caller=f.caller,
        binding_ref=kwargs["binding_ref"],
        workspace_id=kwargs["workspace_id"],
        expected_session_id=kwargs["expected_session_id"],
        note_id=draft.note_ref,
    )
    assert refs["version"] == 1
    assert refs["note_id"] == draft.note_ref
    assert {section["section"] for section in refs["sections"]} == {
        "plan",
        "objective",
        "history",
    }
    for section in refs["sections"]:
        assert section["sentences"]
        assert all(sentence["text"] for sentence in section["sentences"])
        assert all(
            sentence["status"] == "quote_fallback" for sentence in section["sentences"]
        )
    with Session(f.engine) as session:
        stored = session.exec(
            select(ScribeCaptureNoteSourceRefs).where(
                ScribeCaptureNoteSourceRefs.note_id == draft.note_ref
            )
        ).one()
        assert stored.payload["note_id"] == draft.note_ref


@pytest.mark.asyncio
async def test_prose_supported_sentence_kept(admission_case, monkeypatch):
    f = admission_case
    kwargs = await setup(f, monkeypatch)
    with Session(f.engine) as session:
        schema = session.get(DoctorNoteSchema, f.schema_ref)
        assert schema is not None
        schema.fields = {
            "CC": "Chief complaint",
            "History": "History",
            "Plan": "Plan",
        }
        session.add(schema)
        session.commit()

    f.caller = replace(
        f.caller,
        capture_settings=replace(
            f.caller.capture_settings,
            notes_enabled=True,
            prose_notes_enabled=True,
        ),
    )
    kwargs["caller"] = f.caller
    f.client.result = _synthetic_transcript(f.scope.session_id)
    kwargs["model"] = ProseModel(
        {
            "History": [
                {
                    "text": "The patient denies fever and chills.",
                    "turn_ids": ["t1"],
                }
            ],
            "Plan": [
                {
                    "text": "The clinician plans physical therapy in 2 weeks.",
                    "turn_ids": ["t3"],
                }
            ],
        }
    )
    # ProseModel returns Objective key only when present; adjust fields payload.
    original = kwargs["model"].complete

    async def complete(prompt, *, json_output):
        raw = await original(prompt, json_output=json_output)
        data = json.loads(raw)
        data["fields"] = {
            "CC": "Synthetic sleep concern",
            "History": "",
            "Plan": "",
        }
        data[prose.KEY] = {
            "History": kwargs["model"].sentences["History"],
            "Plan": kwargs["model"].sentences["Plan"],
        }
        return json.dumps(data)

    kwargs["model"].complete = complete
    draft = await notes.capture_note(**kwargs)
    assert draft.fields is not None
    assert draft.note_ref is not None
    assert "The patient denies fever and chills." in draft.fields["History"]
    assert draft.fields["Plan"] == "The clinician plans physical therapy in 2 weeks."
    assert draft.fields["History"].strip() and draft.fields["Plan"].strip()
    refs = notes.read_capture_note_source_refs(
        caller=f.caller,
        binding_ref=kwargs["binding_ref"],
        workspace_id=kwargs["workspace_id"],
        expected_session_id=kwargs["expected_session_id"],
        note_id=draft.note_ref,
    )
    statuses = {
        sentence["status"]
        for section in refs["sections"]
        for sentence in section["sentences"]
    }
    assert statuses == {"supported"}
