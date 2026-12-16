"""Recall adapter handlers invoked only from the durable webhook inbox."""

from __future__ import annotations

import re
from typing import Any

import app.jobs.transcribe as transcribe_job
from app import log
from app.configuration.recall import RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED
from app.configuration.redis import get_redis
from app.configuration.zoom import ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED
from app.services import recall as recall_service
from app.services import (
    recall_webhook_operations,
    zoom_capture_bindings,
    zoom_capture_status,
)
from app.services.doctor_access import doctor_access_in_force
from app.services.external_webhook_inbox import (
    PermanentWebhookError,
    RetryableWebhookError,
    provider_log_ref,
)

from app.models.ai_visit_transcript import TranscriptEntry
from app.models.doctor import Doctor

_SENTENCE_END_RE = re.compile(r"""[.?!]["']?$""")
_CLOSED_ANSWER_RE = re.compile(r"""^(?i:no|yes|yeah|yep|nah|ok|okay)\.?$""")


def _rget(redis, key: str) -> str | None:
    val = redis.get(key)
    return val.decode() if isinstance(val, bytes) else val


def _required_id(data: dict[str, Any], key: str) -> str:
    item = data.get(key)
    value = item.get("id") if isinstance(item, dict) else None
    if value is None:
        raise PermanentWebhookError()
    return str(value)


def handle_recording_done(payload: dict[str, Any]) -> None:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise PermanentWebhookError()
    recording_id = _required_id(data, "recording")

    if ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED:
        binding = zoom_capture_bindings.for_recording(recording_id)
        doctor_id = binding.doctor_id if binding else None
    else:
        redis = get_redis()
        doctor_id = _rget(redis, f"recall:recording:{recording_id}:doctor_id")
    if not doctor_id:
        log.warning(
            "recall recording tenant mapping unavailable",
            recording_ref=provider_log_ref(recording_id),
        )
        raise RetryableWebhookError("tenant_mapping_unavailable")
    doctor = Doctor.get(id=doctor_id) if doctor_id else None
    if doctor is None or not doctor_access_in_force(doctor):
        log.warning(
            "recall recording ignored: access unavailable",
            event_code="recall_recording_access_not_in_force",
            recording_ref=provider_log_ref(recording_id),
            doctor_ref=provider_log_ref(doctor_id),
        )
        return

    # Do not commit an external-operation fence until tenant authority is
    # available. A missing transient Redis mapping must remain safely
    # retryable instead of converting the recording to an uncertain outcome
    # before any provider call was attempted.
    reservation = recall_webhook_operations.reserve_transcript_creation(recording_id)
    log.info(
        "recall recording done",
        recording_ref=provider_log_ref(recording_id),
        operation_disposition=reservation.disposition,
    )
    if reservation.disposition == "succeeded":
        return
    if reservation.disposition == "uncertain":
        raise RetryableWebhookError("provider_operation_uncertain")
    try:
        recall_service.create_async_transcript(recording_id)
    except Exception:
        # A timeout/transport failure may have happened after Recall accepted
        # the mutation. Do not repeat it blindly; a later signed transcript
        # callback reconciles this receipt.
        recall_webhook_operations.mark_transcript_creation_uncertain(
            reservation.operation_id
        )
        raise RetryableWebhookError("provider_operation_uncertain") from None
    recall_webhook_operations.mark_transcript_creation_succeeded(
        reservation.operation_id
    )


def handle_transcript_done(payload: dict[str, Any]) -> None:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise PermanentWebhookError()
    bot_id = _required_id(data, "bot")
    recording_id = _required_id(data, "recording")
    transcript_id = _required_id(data, "transcript")

    recall_webhook_operations.confirm_transcript_creation(recording_id)
    replay = recall_webhook_operations.find_ingested_transcript(transcript_id)
    if replay is not None:
        doctor = Doctor.get(id=replay.transcript.doctor_id)
        if doctor is None or not doctor_access_in_force(doctor):
            log.warning(
                "recall transcript replay ignored: access unavailable",
                event_code="recall_transcript_access_not_in_force",
                transcript_ref=provider_log_ref(transcript_id),
            )
            return
        recall_webhook_operations.dispatch_pipeline(replay.operation_id)
        log.info(
            "recall transcript replayed from durable receipt",
            transcript_ref=provider_log_ref(transcript_id),
        )
        return

    # A bot can span more than one provider recording, so bot-scoped tenant
    # keys are not encounter authority.  Require the exact recording ID that
    # _start_appointment_session bound; an old/discarded segment ID must fail
    # closed instead of inheriting a prior patient's chart from the bot.
    if ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED:
        binding = zoom_capture_bindings.for_recording(recording_id, bot_id=bot_id)
        doctor_id = binding.doctor_id if binding else None
        appointment_id = binding.appointment_id if binding else None
        patient_id = binding.patient_id if binding else None
    else:
        redis = get_redis()
        doctor_id = _rget(redis, f"recall:recording:{recording_id}:doctor_id")
        appointment_id = _rget(redis, f"recall:recording:{recording_id}:appointment_id")
        patient_id = _rget(redis, f"recall:recording:{recording_id}:patient_id")
    if not doctor_id or not appointment_id or not patient_id:
        log.warning(
            "recall transcript tenant mapping unavailable",
            bot_ref=provider_log_ref(bot_id),
            recording_ref=provider_log_ref(recording_id),
        )
        raise RetryableWebhookError("tenant_mapping_unavailable")

    doctor = Doctor.get(id=doctor_id)
    if doctor is None or not doctor_access_in_force(doctor):
        log.warning(
            "recall transcript ignored: access unavailable",
            event_code="recall_transcript_access_not_in_force",
            bot_ref=provider_log_ref(bot_id),
            recording_ref=provider_log_ref(recording_id),
            doctor_ref=provider_log_ref(doctor_id),
        )
        return

    transcript_meta = recall_service.get_transcript(transcript_id)
    transcript_data = transcript_meta.get("data")
    download_url = (
        transcript_data.get("download_url")
        if isinstance(transcript_data, dict)
        else None
    )
    if not isinstance(download_url, str) or not download_url.startswith("https://"):
        raise RetryableWebhookError("handler_error")
    raw_entries = recall_service.download_transcript_data(download_url)
    log.info(
        "recall transcript downloaded",
        transcript_ref=provider_log_ref(transcript_id),
        segments=len(raw_entries),
    )

    entries = _map_transcript_entries(raw_entries)
    try:
        entries = transcribe_job.label_speakers(entries)
    except Exception as exc:
        log.warning(
            "speaker labeling failed, keeping provider labels",
            error_type=type(exc).__name__,
        )

    try:
        result = recall_webhook_operations.persist_transcript(
            provider_transcript_id=transcript_id,
            doctor_id=doctor_id,
            appointment_id=appointment_id,
            patient_id=patient_id,
            duration=_compute_duration_seconds(entries),
            entries=entries,
        )
    except recall_webhook_operations.RecallOperationConflict:
        raise PermanentWebhookError() from None

    log.info(
        "recall canonical transcript persisted",
        transcript_ref=provider_log_ref(transcript_id),
        disposition=result.disposition,
        entries=len(entries),
    )
    recall_webhook_operations.dispatch_pipeline(result.operation_id)


def handle_transcript_processing(payload: dict[str, Any]) -> None:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise PermanentWebhookError()
    recording_id = _required_id(data, "recording")
    transcript_id = _required_id(data, "transcript")
    recall_webhook_operations.confirm_transcript_creation(recording_id)
    log.info(
        "recall transcript status received",
        event_type="transcript.processing",
        transcript_ref=provider_log_ref(transcript_id),
    )


def handle_transcript_failed(payload: dict[str, Any]) -> None:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise PermanentWebhookError()
    recording_id = _required_id(data, "recording")
    transcript_id = _required_id(data, "transcript")
    recall_webhook_operations.mark_transcript_creation_failed(recording_id)
    log.warning(
        "recall transcript failed",
        transcript_ref=provider_log_ref(transcript_id),
    )
    raise PermanentWebhookError("provider_transcript_failed")


def _speaker_name(segment: dict) -> str:
    participant = segment.get("participant")
    if isinstance(participant, dict) and participant.get("name"):
        return str(participant["name"])
    return "Unknown"


def _word_text(word: dict) -> str:
    return str(word.get("text", ""))


def _ends_sentence(text: str) -> bool:
    return bool(_SENTENCE_END_RE.search(text.strip()))


def _is_closed_answer(text: str) -> bool:
    return bool(_CLOSED_ANSWER_RE.match(text.strip()))


def _word_relative_times(word: dict) -> tuple[float, float] | None:
    try:
        start = word["start_timestamp"]["relative"]
        end = word["end_timestamp"]["relative"]
        start_f = float(start)
        end_f = float(end)
    except (KeyError, TypeError, ValueError):
        return None
    if end_f < start_f:
        return None
    return start_f, end_f


def _boundary_gaps(
    left_end: float,
    candidate_start: float,
    candidate_end: float,
    right_start: float,
) -> tuple[float, float] | None:
    """Return (gap_before, gap_after), or None when times overlap / are unclear."""
    gap_before = candidate_start - left_end
    gap_after = right_start - candidate_end
    # Any temporal overlap is unclear evidence — keep Recall's assignment.
    if gap_before < 0 or gap_after < 0:
        return None
    return gap_before, gap_after


def _should_move_trailing_word(prev_words: list[dict], next_words: list[dict]) -> bool:
    """Move prev's last word onto next when punctuation + timestamps agree."""
    if len(prev_words) < 2 or not next_words:
        return False
    anchor = prev_words[-2]
    candidate = prev_words[-1]
    next_first = next_words[0]
    if not _ends_sentence(_word_text(anchor)):
        return False
    # Closed answers like "No." stay with their attributed speaker.
    if _is_closed_answer(_word_text(candidate)):
        return False
    anchor_t = _word_relative_times(anchor)
    candidate_t = _word_relative_times(candidate)
    next_t = _word_relative_times(next_first)
    if anchor_t is None or candidate_t is None or next_t is None:
        return False
    gaps = _boundary_gaps(anchor_t[1], candidate_t[0], candidate_t[1], next_t[0])
    if gaps is None:
        return False
    gap_before, gap_after = gaps
    # Stuck trailing word sits closer to the next turn than to the sentence end.
    return gap_after < gap_before


def _should_move_leading_word(prev_words: list[dict], next_words: list[dict]) -> bool:
    """Move next's first word onto prev when mid-sentence + timestamps agree."""
    if not prev_words or len(next_words) < 2:
        return False
    prev_last = prev_words[-1]
    candidate = next_words[0]
    next_second = next_words[1]
    if _ends_sentence(_word_text(prev_last)):
        return False
    if _is_closed_answer(_word_text(candidate)):
        return False
    prev_t = _word_relative_times(prev_last)
    candidate_t = _word_relative_times(candidate)
    next_t = _word_relative_times(next_second)
    if prev_t is None or candidate_t is None or next_t is None:
        return False
    gaps = _boundary_gaps(prev_t[1], candidate_t[0], candidate_t[1], next_t[0])
    if gaps is None:
        return False
    gap_before, gap_after = gaps
    # Stuck leading word sits closer to the previous turn than to the rest of next.
    return gap_before < gap_after


def _repair_speaker_boundary_words(
    speakers: list[str],
    segment_words: list[list[dict]],
) -> list[list[dict]]:
    """Reassign clearly misattributed boundary words; never drop or invent words."""
    if len(segment_words) < 2:
        return segment_words
    repaired = [list(words) for words in segment_words]
    # Walk speaker-change boundaries left-to-right. One move per boundary.
    for index in range(len(repaired) - 1):
        if speakers[index] == speakers[index + 1]:
            continue
        prev_words = repaired[index]
        next_words = repaired[index + 1]
        if not prev_words or not next_words:
            continue
        if _should_move_trailing_word(prev_words, next_words):
            moved = prev_words.pop()
            next_words.insert(0, moved)
            continue
        if _should_move_leading_word(prev_words, next_words):
            moved = next_words.pop(0)
            prev_words.append(moved)
    return repaired


def _map_transcript_entries(raw_data: list[dict]) -> list[TranscriptEntry]:
    speakers: list[str] = []
    segment_words: list[list[dict]] = []
    for segment in raw_data:
        words = segment.get("words") or []
        if not isinstance(words, list) or not words:
            continue
        speakers.append(_speaker_name(segment))
        segment_words.append(list(words))

    if RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED:
        segment_words = _repair_speaker_boundary_words(speakers, segment_words)

    entries = []
    for speaker, words in zip(speakers, segment_words, strict=True):
        if not words:
            continue
        try:
            # Match master: missing "text" KeyErrors into PermanentWebhookError
            # (dead-letter). Non-dict words TypeError the same way. Do not use
            # .get here — that would swallow KeyError and turn non-dicts into
            # AttributeError (retryable) when the repair flag is off.
            content = " ".join(str(word["text"]) for word in words)
            start_ms = int(words[0]["start_timestamp"]["relative"] * 1000)
            end_ms = int(words[-1]["end_timestamp"]["relative"] * 1000)
        except (KeyError, TypeError, ValueError):
            raise PermanentWebhookError() from None
        entries.append(
            TranscriptEntry(
                speaker=str(speaker),
                content=content,
                startTime=start_ms,
                endTime=end_ms,
            )
        )
    return entries


def _compute_duration_seconds(entries: list[TranscriptEntry]) -> int:
    if not entries:
        return 0
    return entries[-1].endTime // 1000


HANDLERS = {
    **{
        event: zoom_capture_status.handle_bot_terminal
        for event in zoom_capture_status.EVENTS
    },
    "recording.done": handle_recording_done,
    "transcript.done": handle_transcript_done,
    "transcript.failed": handle_transcript_failed,
    "transcript.processing": handle_transcript_processing,
}


def dispatch(event_type: str, payload: dict[str, Any]) -> None:
    handler = HANDLERS.get(event_type)
    if not handler:
        log.info("no handler for recall event type", event_type=event_type)
        return
    handler(payload)
