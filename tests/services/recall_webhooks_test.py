import json
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from app.services import recall_webhooks
from app.services.external_webhook_inbox import (
    PermanentWebhookError,
    RetryableWebhookError,
)

from app.models.external_webhook_operation import ExternalWebhookOperation


def _recording_payload(recording_id: str) -> dict:
    return {
        "event": "recording.done",
        "data": {"recording": {"id": recording_id}},
    }


def _transcript_payload() -> dict:
    return {
        "event": "transcript.done",
        "data": {
            "bot": {"id": "bot-private-sentinel"},
            "recording": {"id": "recording-private-sentinel"},
            "transcript": {"id": "transcript-private-sentinel"},
        },
    }


def _allow_recording_mapping(monkeypatch, recording_id: str) -> None:
    class FakeRedis:
        def get(self, key):
            if key == f"recall:recording:{recording_id}:doctor_id":
                return b"doctor-authorized"
            return None

    monkeypatch.setattr(recall_webhooks, "get_redis", lambda: FakeRedis())
    monkeypatch.setattr(
        recall_webhooks.Doctor,
        "get",
        lambda **_kwargs: SimpleNamespace(deleted_at=None),
    )
    monkeypatch.setattr(
        recall_webhooks,
        "doctor_access_in_force",
        lambda _doctor: True,
    )


def test_recording_done_creates_transcript_once(monkeypatch) -> None:
    calls: list[str] = []
    _allow_recording_mapping(monkeypatch, "recording-once-private")
    monkeypatch.setattr(
        recall_webhooks.recall_service,
        "create_async_transcript",
        lambda recording_id: calls.append(recording_id),
    )

    payload = _recording_payload("recording-once-private")
    recall_webhooks.handle_recording_done(payload)
    recall_webhooks.handle_recording_done(payload)

    assert calls == ["recording-once-private"]


def test_ambiguous_create_failure_is_not_retried(monkeypatch) -> None:
    calls: list[str] = []
    _allow_recording_mapping(monkeypatch, "recording-ambiguous-private")

    def fail(recording_id: str) -> None:
        calls.append(recording_id)
        raise TimeoutError("provider-url-and-body-sentinel")

    monkeypatch.setattr(recall_webhooks.recall_service, "create_async_transcript", fail)
    payload = _recording_payload("recording-ambiguous-private")

    with pytest.raises(RetryableWebhookError) as first:
        recall_webhooks.handle_recording_done(payload)
    with pytest.raises(RetryableWebhookError) as retry:
        recall_webhooks.handle_recording_done(payload)

    assert first.value.code == "provider_operation_uncertain"
    assert retry.value.code == "provider_operation_uncertain"
    assert calls == ["recording-ambiguous-private"]
    receipt = ExternalWebhookOperation.get(
        provider_resource_digest=recall_webhooks.recall_webhook_operations._resource_digest(
            "recording-ambiguous-private"
        )
    )
    assert receipt is not None
    assert receipt.state == "uncertain"


def test_recording_done_denied_access_skips_provider_and_receipt(monkeypatch) -> None:
    recording_id = "recording-access-denied-private"
    _allow_recording_mapping(monkeypatch, recording_id)
    monkeypatch.setattr(
        recall_webhooks,
        "doctor_access_in_force",
        lambda _doctor: False,
    )
    calls: list[str] = []
    monkeypatch.setattr(
        recall_webhooks.recall_service,
        "create_async_transcript",
        lambda provider_recording_id: calls.append(provider_recording_id),
    )

    recall_webhooks.handle_recording_done(_recording_payload(recording_id))

    assert calls == []
    receipt = ExternalWebhookOperation.get(
        provider_resource_digest=recall_webhooks.recall_webhook_operations._resource_digest(
            recording_id
        )
    )
    assert receipt is None


def test_recording_done_missing_tenant_mapping_does_not_reserve_operation(
    monkeypatch,
) -> None:
    class FakeRedis:
        def get(self, _key):
            return None

    recording_id = "recording-mapping-retry-private"
    monkeypatch.setattr(recall_webhooks, "get_redis", lambda: FakeRedis())
    monkeypatch.setattr(
        recall_webhooks.recall_service,
        "create_async_transcript",
        lambda _recording_id: (_ for _ in ()).throw(
            AssertionError("provider must not be called without tenant authority")
        ),
    )

    with pytest.raises(RetryableWebhookError) as error:
        recall_webhooks.handle_recording_done(_recording_payload(recording_id))

    assert error.value.code == "tenant_mapping_unavailable"
    receipt = ExternalWebhookOperation.get(
        provider_resource_digest=recall_webhooks.recall_webhook_operations._resource_digest(
            recording_id
        )
    )
    assert receipt is None


def test_transcript_done_retries_when_redis_tenant_binding_is_missing(
    monkeypatch,
) -> None:
    redis_values = {}

    class FakeRedis:
        def get(self, key):
            return redis_values.get(key)

    monkeypatch.setattr(recall_webhooks, "get_redis", lambda: FakeRedis())
    monkeypatch.setattr(
        recall_webhooks.recall_service,
        "get_transcript",
        lambda _transcript_id: (_ for _ in ()).throw(
            AssertionError("provider must not be called without tenant authority")
        ),
    )

    with capture_logs() as logs, pytest.raises(RetryableWebhookError) as error:
        recall_webhooks.handle_transcript_done(_transcript_payload())

    assert error.value.code == "tenant_mapping_unavailable"
    serialized = json.dumps(logs, sort_keys=True)
    for raw_identifier in (
        "bot-private-sentinel",
        "recording-private-sentinel",
        "transcript-private-sentinel",
    ):
        assert raw_identifier not in serialized
    assert "hmac:" in serialized


def test_transcript_done_rejects_bot_scoped_fallback_binding(monkeypatch) -> None:
    """A second recording ID must not inherit the first patient's bot mapping."""
    redis_values = {
        "recall:bot:bot-private-sentinel:doctor_id": b"doctor-a",
        "recall:bot:bot-private-sentinel:appointment_id": b"appointment-a",
        "recall:bot:bot-private-sentinel:patient_id": b"patient-a",
    }

    class FakeRedis:
        def get(self, key):
            return redis_values.get(key)

    monkeypatch.setattr(recall_webhooks, "get_redis", lambda: FakeRedis())
    monkeypatch.setattr(
        recall_webhooks.recall_service,
        "get_transcript",
        lambda _transcript_id: (_ for _ in ()).throw(
            AssertionError("provider must not be called for an unbound recording")
        ),
    )

    with pytest.raises(RetryableWebhookError) as error:
        recall_webhooks.handle_transcript_done(_transcript_payload())

    assert error.value.code == "tenant_mapping_unavailable"


def test_transcript_status_logging_contains_only_hashed_reference() -> None:
    payload = {
        "event": "transcript.processing",
        "data": {
            "recording": {"id": "recording-status-private"},
            "transcript": {"id": "transcript-status-private"},
        },
    }
    with capture_logs() as logs:
        recall_webhooks.handle_transcript_processing(payload)

    serialized = json.dumps(logs, sort_keys=True)
    assert "transcript-status-private" not in serialized
    assert "recording-status-private" not in serialized
    assert "hmac:" in serialized


def test_transcript_failed_persists_failure_and_dead_letters_delivery() -> None:
    payload = {
        "event": "transcript.failed",
        "data": {
            "recording": {"id": "recording-failed-private"},
            "transcript": {"id": "transcript-failed-private"},
        },
    }

    with pytest.raises(PermanentWebhookError) as failure:
        recall_webhooks.handle_transcript_failed(payload)

    assert failure.value.code == "provider_transcript_failed"
    receipt = ExternalWebhookOperation.get(
        provider_resource_digest=recall_webhooks.recall_webhook_operations._resource_digest(
            "recording-failed-private"
        )
    )
    assert receipt is not None
    assert receipt.state == "failed"
    assert receipt.last_error_code == "provider_transcript_failed"


# --- Synthetic speaker-boundary repair (Recall word-timestamp shape) ---


def _word(text: str, start: float, end: float) -> dict:
    return {
        "text": text,
        "start_timestamp": {"relative": start},
        "end_timestamp": {"relative": end},
    }


def _segment(speaker: str, words: list[dict]) -> dict:
    return {"participant": {"name": speaker}, "words": words}


def _word_texts(raw_data: list[dict]) -> list[str]:
    texts: list[str] = []
    for segment in raw_data:
        for word in segment.get("words") or []:
            texts.append(str(word["text"]))
    return texts


def _entry_word_texts(entries) -> list[str]:
    texts: list[str] = []
    for entry in entries:
        texts.extend(entry.content.split())
    return texts


def _enable_boundary_repair(monkeypatch) -> None:
    monkeypatch.setattr(
        recall_webhooks, "RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED", True
    )


@pytest.mark.parametrize(
    ("prev_tail", "stuck", "next_head"),
    [
        (("you", "today?"), "Hello", ("doctor.", "thanks")),
        (("looks", "overall."), "I", ("feel", "better")),
        (("been", "sick."), "Has", ("this", "happened")),
        (("your", "breathing?"), "It", ("sounds", "clear")),
        (("your", "breathing."), "That", ("helps", "today")),
    ],
)
def test_map_transcript_moves_shifted_boundary_word(
    monkeypatch, prev_tail, stuck, next_head
) -> None:
    """Regression: first word of next turn stuck on previous at speaker change."""
    _enable_boundary_repair(monkeypatch)
    # Larger pause before the stuck word than after it => temporal pull to next.
    raw = [
        _segment(
            "SpeakerA",
            [
                _word(prev_tail[0], 0.0, 0.2),
                _word(prev_tail[1], 0.2, 0.5),
                _word(stuck, 1.2, 1.4),
            ],
        ),
        _segment(
            "SpeakerB",
            [
                _word(next_head[0], 1.45, 1.7),
                _word(next_head[1], 1.7, 1.9),
            ],
        ),
    ]
    before = _word_texts(raw)
    entries = recall_webhooks._map_transcript_entries(raw)

    assert [entry.speaker for entry in entries] == ["SpeakerA", "SpeakerB"]
    assert entries[0].content == f"{prev_tail[0]} {prev_tail[1]}"
    assert entries[1].content == f"{stuck} {next_head[0]} {next_head[1]}"
    assert _entry_word_texts(entries) == before


def test_map_transcript_clean_boundaries_pass_through_unchanged(monkeypatch) -> None:
    _enable_boundary_repair(monkeypatch)
    raw = [
        _segment(
            "SpeakerA",
            [_word("How", 0.0, 0.2), _word("are", 0.2, 0.4), _word("you?", 0.4, 0.7)],
        ),
        _segment(
            "SpeakerB",
            [_word("I", 0.9, 1.0), _word("am", 1.0, 1.2), _word("well.", 1.2, 1.5)],
        ),
    ]
    before = _word_texts(raw)
    entries = recall_webhooks._map_transcript_entries(raw)

    assert entries[0].content == "How are you?"
    assert entries[1].content == "I am well."
    assert _entry_word_texts(entries) == before


def test_map_transcript_keeps_closed_answer_no_with_true_speaker(monkeypatch) -> None:
    """Negative: 'No.' answering a question must stay with its speaker."""
    _enable_boundary_repair(monkeypatch)
    raw = [
        _segment(
            "SpeakerA",
            [
                _word("Feeling", 0.0, 0.3),
                _word("sick?", 0.3, 0.6),
                # Timestamps would otherwise pull this toward SpeakerB.
                _word("No.", 1.3, 1.5),
            ],
        ),
        _segment(
            "SpeakerB",
            [_word("Tell", 1.55, 1.8), _word("me", 1.8, 2.0), _word("more.", 2.0, 2.3)],
        ),
    ]
    entries = recall_webhooks._map_transcript_entries(raw)

    assert entries[0].content == "Feeling sick? No."
    assert entries[1].content == "Tell me more."


def test_map_transcript_unclear_equal_gaps_keeps_assignment(monkeypatch) -> None:
    _enable_boundary_repair(monkeypatch)
    raw = [
        _segment(
            "SpeakerA",
            [
                _word("you", 0.0, 0.2),
                _word("today?", 0.2, 0.5),
                # Equal gaps before/after => unclear => keep.
                _word("Hello", 0.6, 0.8),
            ],
        ),
        _segment(
            "SpeakerB",
            [_word("doctor.", 0.9, 1.1), _word("thanks", 1.1, 1.3)],
        ),
    ]
    entries = recall_webhooks._map_transcript_entries(raw)

    assert entries[0].content == "you today? Hello"
    assert entries[1].content == "doctor. thanks"


def test_map_transcript_overlapping_times_keeps_assignment(monkeypatch) -> None:
    _enable_boundary_repair(monkeypatch)
    raw = [
        _segment(
            "SpeakerA",
            [
                _word("you", 0.0, 0.2),
                _word("today?", 0.2, 0.5),
                _word("Hello", 0.35, 0.8),  # overlaps prior word
            ],
        ),
        _segment(
            "SpeakerB",
            [_word("doctor.", 0.7, 1.0), _word("thanks", 1.0, 1.2)],  # overlaps Hello
        ),
    ]
    entries = recall_webhooks._map_transcript_entries(raw)

    assert entries[0].content == "you today? Hello"
    assert entries[1].content == "doctor. thanks"


def test_map_transcript_missing_boundary_timestamps_keeps_assignment(
    monkeypatch,
) -> None:
    _enable_boundary_repair(monkeypatch)
    stuck = {
        "text": "Hello",
        "start_timestamp": {"relative": 1.2},
        "end_timestamp": {"relative": 1.4},
    }
    # Anchor lacks timestamps => repair evidence unclear; segment bounds still valid.
    anchor = {"text": "today?"}
    raw = [
        _segment(
            "SpeakerA",
            [_word("you", 0.0, 0.2), anchor, stuck],
        ),
        _segment(
            "SpeakerB",
            [_word("doctor.", 1.45, 1.7), _word("thanks", 1.7, 1.9)],
        ),
    ]
    entries = recall_webhooks._map_transcript_entries(raw)

    assert entries[0].content == "you today? Hello"
    assert entries[1].content == "doctor. thanks"


def test_map_transcript_repair_disabled_by_default_leaves_shift(monkeypatch) -> None:
    monkeypatch.setattr(
        recall_webhooks, "RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED", False
    )
    raw = [
        _segment(
            "SpeakerA",
            [
                _word("you", 0.0, 0.2),
                _word("today?", 0.2, 0.5),
                _word("Hello", 1.2, 1.4),
            ],
        ),
        _segment(
            "SpeakerB",
            [_word("doctor.", 1.45, 1.7), _word("thanks", 1.7, 1.9)],
        ),
    ]
    entries = recall_webhooks._map_transcript_entries(raw)

    assert entries[0].content == "you today? Hello"
    assert entries[1].content == "doctor. thanks"


def test_boundary_repair_flag_defaults_off() -> None:
    """Real config default must be off (do not patch) so production stays unchanged."""
    from app.configuration.recall import RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED

    assert RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED is False
    assert recall_webhooks.RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED is False


def test_flag_off_normal_transcript_matches_master_mapping() -> None:
    """With the flag at its real default (off), mapping matches master's join path."""
    assert recall_webhooks.RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED is False
    raw = [
        _segment(
            "SpeakerA",
            [_word("How", 0.0, 0.2), _word("are", 0.2, 0.4), _word("you?", 0.4, 0.7)],
        ),
        _segment(
            "SpeakerB",
            [_word("I", 0.9, 1.0), _word("am", 1.0, 1.2), _word("well.", 1.2, 1.5)],
        ),
    ]
    entries = recall_webhooks._map_transcript_entries(raw)

    assert len(entries) == 2
    assert entries[0].speaker == "SpeakerA"
    assert entries[0].content == "How are you?"
    assert entries[0].startTime == 0
    assert entries[0].endTime == 700
    assert entries[1].speaker == "SpeakerB"
    assert entries[1].content == "I am well."
    assert entries[1].startTime == 900
    assert entries[1].endTime == 1500


def test_flag_off_missing_text_dead_letters_like_master() -> None:
    """Missing word['text'] must KeyError into PermanentWebhookError (dead-letter)."""
    assert recall_webhooks.RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED is False
    raw = [
        _segment(
            "SpeakerA",
            [
                _word("How", 0.0, 0.2),
                {
                    "start_timestamp": {"relative": 0.2},
                    "end_timestamp": {"relative": 0.4},
                },
            ],
        )
    ]
    with pytest.raises(PermanentWebhookError):
        recall_webhooks._map_transcript_entries(raw)


def test_flag_off_non_dict_word_permanent_like_master() -> None:
    """Non-dict words must TypeError into PermanentWebhookError, not AttributeError."""
    assert recall_webhooks.RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED is False
    raw = [
        {
            "participant": {"name": "SpeakerA"},
            "words": [
                _word("How", 0.0, 0.2),
                "not-a-word-dict",
            ],
        }
    ]
    with pytest.raises(PermanentWebhookError):
        recall_webhooks._map_transcript_entries(raw)


def test_map_transcript_single_speaker_and_empty_words_unchanged(monkeypatch) -> None:
    _enable_boundary_repair(monkeypatch)
    raw = [
        _segment("SpeakerA", []),
        _segment(
            "SpeakerA",
            [
                _word("Only", 0.0, 0.2),
                _word("one", 0.2, 0.4),
                _word("voice.", 0.4, 0.7),
            ],
        ),
        {"participant": {"name": "SpeakerB"}, "words": None},
    ]
    entries = recall_webhooks._map_transcript_entries(raw)

    assert len(entries) == 1
    assert entries[0].speaker == "SpeakerA"
    assert entries[0].content == "Only one voice."


def test_map_transcript_preserves_total_word_sequence_across_repairs(
    monkeypatch,
) -> None:
    _enable_boundary_repair(monkeypatch)
    raw = [
        _segment(
            "SpeakerA",
            [
                _word("How", 0.0, 0.2),
                _word("overall.", 0.2, 0.5),
                _word("I", 1.1, 1.25),
            ],
        ),
        _segment(
            "SpeakerB",
            [
                _word("feel", 1.3, 1.5),
                _word("sick.", 1.5, 1.8),
                _word("Has", 2.4, 2.6),
            ],
        ),
        _segment(
            "SpeakerA",
            [_word("this", 2.65, 2.85), _word("changed?", 2.85, 3.2)],
        ),
    ]
    before = _word_texts(raw)
    entries = recall_webhooks._map_transcript_entries(raw)

    assert _entry_word_texts(entries) == before
    assert entries[0].content == "How overall."
    assert entries[1].content == "I feel sick."
    assert entries[2].content == "Has this changed?"
