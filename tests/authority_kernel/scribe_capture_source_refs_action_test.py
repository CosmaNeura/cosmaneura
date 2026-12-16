"""Read-only source_refs action on POST /service/v1/agent/scribe/capture-notes."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.configuration.scribe_capture import ScribeCaptureSettings
from app.routes.scribe_capture import (
    NoteRequest,
    get_admission_client_factory,
    get_capture_settings,
)
from app.services import scribe_capture_notes as notes
from app.services.scribe_workflow import DisabledScribeWorkflowClient

from tests.authority_kernel.scribe_capture_note_receiver_test import (
    PATH,
    body,
    connection,
    headers,
)
from tests.authority_kernel.scribe_capture_receiver_test import client

NOTE_ID = "visit_note_01j00000000000000000000000"
GET_PAYLOAD = {
    "version": 1,
    "note_id": NOTE_ID,
    "sections": [
        {
            "section": "plan",
            "sentences": [
                {
                    "text": "Synthetic plan sentence.",
                    "status": "supported",
                    "turn_ids": ["t1"],
                }
            ],
        }
    ],
    "turns": [{"id": "t1", "speaker": "Doctor", "text": "Synthetic turn."}],
}


def source_refs_body(**changes):
    payload = {
        "binding_ref": body()["binding_ref"],
        "workspace_id": body()["workspace_id"],
        "request_nonce": body()["request_nonce"],
        "expected_session_id": body()["expected_session_id"],
        "action": "source_refs",
        "note_id": NOTE_ID,
    }
    payload.update(changes)
    return payload


def prose_connection(*, prose_enabled=True):
    result = connection()
    assert isinstance(result.app, FastAPI)
    result.app.dependency_overrides[get_capture_settings] = lambda: (
        ScribeCaptureSettings(
            enabled=True, notes_enabled=True, prose_notes_enabled=prose_enabled
        )
    )
    return result


def test_source_refs_request_requires_note_id_without_schema_or_edit():
    value = source_refs_body()
    assert NoteRequest.model_validate(value).note_id == NOTE_ID
    with pytest.raises(ValidationError):
        NoteRequest.model_validate({k: v for k, v in value.items() if k != "note_id"})
    with pytest.raises(ValidationError):
        NoteRequest.model_validate(
            {**value, "schema_ref": "doctor_note_schema_01j00000000000000000000000"}
        )
    with pytest.raises(ValidationError):
        NoteRequest.model_validate(
            {
                **body(),
                "action": "prepare",
                "note_id": NOTE_ID,
            }
        )


def test_source_refs_envelope_carries_get_payload(monkeypatch):
    called = []

    def load(**kwargs):
        called.append(kwargs)
        return dict(GET_PAYLOAD)

    monkeypatch.setattr(notes, "read_capture_note_source_refs", load)
    monkeypatch.setattr(
        notes, "capture_note", lambda **_: pytest.fail("prepare reached")
    )
    payload = source_refs_body()
    response = prose_connection().post(PATH, json=payload, headers=headers())
    assert response.status_code == 200
    body_json = response.json()
    assert body_json["contract_version"] == "1"
    assert body_json["binding_ref"] == payload["binding_ref"]
    assert body_json["workspace_id"] == payload["workspace_id"]
    assert body_json["request_nonce"] == payload["request_nonce"]
    assert body_json["action"] == "source_refs"
    assert "checked_at" in body_json
    datetime.fromisoformat(body_json["checked_at"])
    assert body_json["source_refs"] == GET_PAYLOAD
    assert "receipt" not in body_json
    assert called[0]["note_id"] == NOTE_ID
    assert called[0]["binding_ref"] == payload["binding_ref"]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-cosmaneura-capture-version"] == "1"


def test_source_refs_payload_equals_get_shape(monkeypatch):
    monkeypatch.setattr(
        notes, "read_capture_note_source_refs", lambda **_: dict(GET_PAYLOAD)
    )
    response = prose_connection().post(PATH, json=source_refs_body(), headers=headers())
    assert response.status_code == 200
    assert response.json()["source_refs"] == GET_PAYLOAD


def test_source_refs_off_means_not_found(monkeypatch):
    monkeypatch.setattr(
        notes,
        "read_capture_note_source_refs",
        lambda **_: pytest.fail("reader reached"),
    )
    response = prose_connection(prose_enabled=False).post(
        PATH, json=source_refs_body(), headers=headers()
    )
    assert response.status_code == 404
    assert response.json() == {"detail": "not_found"}


def test_source_refs_other_owner_denied(monkeypatch):
    monkeypatch.setattr(
        notes,
        "read_capture_note_source_refs",
        lambda **_: (_ for _ in ()).throw(notes.CaptureNoteConflict()),
    )
    response = prose_connection().post(PATH, json=source_refs_body(), headers=headers())
    assert response.status_code == 404
    assert response.json() == {"detail": "not_found"}


def test_source_refs_does_not_construct_scribe_client(monkeypatch):
    monkeypatch.setattr(
        notes, "read_capture_note_source_refs", lambda **_: dict(GET_PAYLOAD)
    )
    result = prose_connection()
    assert isinstance(result.app, FastAPI)
    result.app.dependency_overrides[get_admission_client_factory] = lambda: (
        lambda: pytest.fail("scribe client constructed")
    )
    response = result.post(PATH, json=source_refs_body(), headers=headers())
    assert response.status_code == 200
    assert response.json()["source_refs"] == GET_PAYLOAD


def test_source_refs_read_path_is_not_a_note_write(monkeypatch):
    writes = []

    def load(**kwargs):
        writes.append("read")
        return dict(GET_PAYLOAD)

    async def save(**_):
        writes.append("write")
        pytest.fail("save reached")

    monkeypatch.setattr(notes, "read_capture_note_source_refs", load)
    monkeypatch.setattr(notes, "capture_note", save)
    response = prose_connection().post(PATH, json=source_refs_body(), headers=headers())
    assert response.status_code == 200
    assert writes == ["read"]


def test_existing_prepare_action_unchanged(monkeypatch):
    payload = body()

    async def execute(**kwargs):
        assert kwargs["prepare"] is True
        return notes.DraftReceipt(
            source_sha256="a" * 64,
            note_sha256="b" * 64,
            session_id=UUID(payload["expected_session_id"]),
            scribe_source_id=uuid4(),
            schema_ref=payload["schema_ref"],
            transcript_ref="synthetic-transcript",
            note_ref="synthetic-note",
            status="draft",
            note_type="Synthetic visit",
            fields={"Plan": "Discuss sleep"},
            field_order=("Plan",),
            created_at=datetime.now(UTC),
        )

    monkeypatch.setattr(notes, "capture_note", execute)
    result = connection()
    assert isinstance(result.app, FastAPI)
    result.app.dependency_overrides[get_admission_client_factory] = (
        lambda: DisabledScribeWorkflowClient
    )
    response = result.post(PATH, json=payload, headers=headers())
    assert response.status_code == 200
    body_json = response.json()
    assert body_json["action"] == "prepare"
    assert body_json["binding_ref"] == payload["binding_ref"]
    assert body_json["workspace_id"] == payload["workspace_id"]
    assert body_json["request_nonce"] == payload["request_nonce"]
    assert "receipt" in body_json
    assert "source_refs" not in body_json
    assert body_json["receipt"]["note_ref"] == "synthetic-note"


def test_default_settings_keep_prose_dark():
    settings = ScribeCaptureSettings()
    assert settings.prose_notes_enabled is False
    result = client()
    assert isinstance(result.app, FastAPI)
    # Notes stay off under default capture settings; body is never parsed.
    response = result.post(PATH, content="private sentinel", headers=headers())
    assert response.status_code == 503
    assert "private sentinel" not in response.text
