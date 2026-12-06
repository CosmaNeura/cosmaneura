"""Recall adapter handlers invoked only from the durable webhook inbox."""

from typing import Any

import app.jobs.transcribe as transcribe_job
from app import log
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
        entries = transcribe_job.label_speakers(
            entries, clinician_label=_host_speaker_label(raw_entries)
        )
    except transcribe_job.SpeakerRolesUnbound:
        entries = transcribe_job.unverified_speakers(entries)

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


def _speaker_label(segment: dict) -> str:
    participant = segment.get("participant")
    return str(
        participant.get("name")
        if isinstance(participant, dict) and participant.get("name")
        else "Unknown"
    )


def _spoken_segments(raw_data: list[dict]) -> list[dict]:
    return [
        segment
        for segment in raw_data
        if isinstance(segment.get("words"), list) and segment["words"]
    ]


def _host_speaker_label(raw_data: list[dict]) -> str | None:
    """The speaker label of the Zoom meeting host, when Recall binds it exactly.

    Recall reports ``participant.is_host`` from Zoom on every segment; speech
    cannot change it. Refuse when a label covers more than one participant id
    (a shared or copied display name), when a label's host flag changes, or
    when the host is not exactly one label.
    """
    ids: dict[str, set[str]] = {}
    host_flags: dict[str, set[bool]] = {}
    for segment in _spoken_segments(raw_data):
        label = _speaker_label(segment)
        participant = segment.get("participant")
        participant = participant if isinstance(participant, dict) else {}
        ids.setdefault(label, set()).add(repr(participant.get("id")))
        host_flags.setdefault(label, set()).add(participant.get("is_host") is True)

    if any(len(values) != 1 for values in ids.values()):
        return None
    if any(len(flags) != 1 for flags in host_flags.values()):
        return None
    hosts = [label for label, flags in host_flags.items() if flags == {True}]
    return hosts[0] if len(hosts) == 1 else None


def _map_transcript_entries(raw_data: list[dict]) -> list[TranscriptEntry]:
    entries = []
    for segment in _spoken_segments(raw_data):
        speaker = _speaker_label(segment)
        words = segment["words"]
        try:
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
