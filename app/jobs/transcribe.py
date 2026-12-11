"""

This is the first step in the visit upload process

"""

import os
import subprocess
import uuid
from typing import Any, cast

import assemblyai as assembly
import sentry_sdk
from azure.storage.blob import BlobServiceClient

import app.jobs.extract_medications
import app.jobs.score_engagement
import app.jobs.summarize
from app import log
from app.celery import celery_app
from app.configuration.azure import (
    AZURE_UPLOADS_ACCOUNT_KEY,
    AZURE_UPLOADS_ACCOUNT_URL,
    AZURE_UPLOADS_CONTAINER_NAME,
)
from app.configuration.openai import openai as openai
from app.services.doctor_access import doctor_access_in_force
from app.services.external_webhook_inbox import provider_log_ref

from activemodel.types import TypeIDType
from app.models.ai_visit_transcript import AIVisitTranscript, TranscriptEntry
from app.models.doctor import Doctor
from app.models.doctor_note_schema import DoctorNoteSchema
from app.models.visit_audio_file import VisitAudioFile

# https://support.assemblyai.com/articles/2616970375-what-audio-and-video-file-types-are-supported-by-your-api
SUPPORTED_AUDIO_FILE_TYPES = ["wav", "mp3", "m4a", "flac", "ogg", "aac"]
SUPPORTED_VIDEO_FILE_TYPES = ["mp4", "m4a", "mov", "avi"]


class TranscriptionResult:
    def __init__(self, transcript: list[TranscriptEntry], duration: int):
        self.transcript = transcript
        self.duration = duration


def perform(visit_audio_file_id: str | TypeIDType):
    """
    Perform transcription via assembly of visit audio or video file.
    """

    log.info(
        "starting transcription job",
        audio_ref=provider_log_ref(str(visit_audio_file_id)),
    )
    visit_audio_file = VisitAudioFile.get(id=visit_audio_file_id)
    assert visit_audio_file

    # TODO extract out to helper
    doctor_ref = provider_log_ref(str(visit_audio_file.doctor_id))
    sentry_sdk.set_user({"id": doctor_ref})
    log.local(doctor_ref=doctor_ref)

    doctor = Doctor.get(id=visit_audio_file.doctor_id)
    if doctor is None or not doctor_access_in_force(doctor):
        log.info(
            "transcription skipped: access unavailable",
            event_code="transcription_access_not_in_force",
            audio_ref=provider_log_ref(str(visit_audio_file.id)),
            doctor_ref=doctor_ref,
        )
        return

    existing_transcript = AIVisitTranscript.get(
        doctor_id=visit_audio_file.doctor_id,
        appointment_id=visit_audio_file.appointment_id,
        patient_id=visit_audio_file.patient_id,
    )

    if existing_transcript is not None:
        log.info("transcript already exists, skipping job")
        return

    result = transcribe_audio(visit_audio_file)

    log.info("creating transcript record", duration=result.duration)
    transcript = AIVisitTranscript.find_or_create_by(
        doctor_id=visit_audio_file.doctor_id,
        appointment_id=visit_audio_file.appointment_id,
        patient_id=visit_audio_file.patient_id,
        duration=result.duration,
        # TODO I *think* this was fixed in a recent AM update, should check later
        transcript_data=[item.model_dump() for item in result.transcript],
    )

    queue_schema_transcription(transcript)

    # Engagement engine v2 (staging): score the patient's enacted communication
    # role from this transcript. Independent of note schemas, so enqueue once here.
    app.jobs.score_engagement.queue(transcript_id=transcript.id)

    # Extract medications/supplements into structured, provider-confirmable rows.
    app.jobs.extract_medications.queue(transcript_id=transcript.id)


perform_celery = celery_app.task(perform)


# TODO we lose the typing with this approach... is there a better way?
def queue(*args, **kwargs):
    log.info("queuing transcription")
    perform_celery.delay(*args, **kwargs)


def queue_schema_transcription(
    transcript: AIVisitTranscript, *, note_policy: str | None = None
):
    # now that the transcript exists, let's summarize it for each note type the doctor has
    # Get all note schemas for the doctor and issue summary jobs
    note_schemas = DoctorNoteSchema.where(
        (DoctorNoteSchema.doctor_id == transcript.doctor_id)
        & cast(Any, DoctorNoteSchema.deleted_at).is_(None)
    ).all()

    if not note_schemas:
        log.warning(
            "no note schemas found for doctor",
            doctor_ref=provider_log_ref(str(transcript.doctor_id)),
        )
        return

    for schema in cast(list[DoctorNoteSchema], note_schemas):
        options = {"note_policy": note_policy} if note_policy is not None else {}
        app.jobs.summarize.queue(
            transcript_id=transcript.id, schema_id=schema.id, **options
        )


def download_blob(visit: VisitAudioFile) -> str:
    filename = visit.azure_file_name

    temp_download_path = f"./tmp/visit-audio-{uuid.uuid4()}-{filename}"

    service_client = BlobServiceClient(
        AZURE_UPLOADS_ACCOUNT_URL,
        credential=AZURE_UPLOADS_ACCOUNT_KEY,
    )

    blob_client = service_client.get_blob_client(
        container=AZURE_UPLOADS_CONTAINER_NAME,
        blob=filename,
    )

    log.info("blob download starting")

    # TODO Set a timeout, this seems to hang.
    download_stream = blob_client.download_blob(max_concurrency=8)

    with open(temp_download_path, "wb") as file:
        for chunk in download_stream.chunks():
            file.write(chunk)

    log.info("blob download complete")

    return temp_download_path


def extract_audio_to_temp(visit: VisitAudioFile, format: str) -> str:
    filename = visit.azure_file_name
    basename_no_ext = os.path.splitext(filename)[0]
    temp_audio_path = f"/tmp/{uuid.uuid4()}-{basename_no_ext}.wav"
    temp_download_path = ""

    try:
        temp_download_path = download_blob(visit)

        log.info("extracting audio from video")
        extract_audio_from_video(
            video_path=temp_download_path,
            format=format,
            output_audio_path=temp_audio_path,
        )

        return temp_audio_path

    finally:
        if temp_download_path and os.path.exists(temp_download_path):
            log.info("cleaning up temp download file")
            os.remove(temp_download_path)


def extract_audio_from_video(
    video_path, format, output_audio_path="extracted_audio.wav"
):
    subprocess.run(
        [
            "ffmpeg",
            "-i",
            video_path,  # Input video file
            "-vn",  # Disable video
            "-acodec",
            "pcm_s16le",  # Use WAV-compatible codec
            "-f",
            "wav",  # Output format
            output_audio_path,  # Output file
        ],
        check=True,
    )


# Function to transcribe and concatenate results
def transcribe_audio(visit_audio_file: VisitAudioFile) -> TranscriptionResult:
    log.info("starting audio transcription")
    audio_file = ""

    try:
        ext = os.path.splitext(visit_audio_file.azure_file_name.lower())[1][1:]
        if ext in SUPPORTED_AUDIO_FILE_TYPES:
            audio_file = download_blob(visit_audio_file)
        elif ext in SUPPORTED_VIDEO_FILE_TYPES:
            audio_file = extract_audio_to_temp(visit_audio_file, format=ext)
        else:
            log.error("unsupported file format", extension=ext)
            raise ValueError(f"Unsupported file format: .{ext}")

        transcriber = assembly.Transcriber()
        config = assembly.TranscriptionConfig(speaker_labels=True, speakers_expected=2)

        log.info("transcribing audio")
        transcript = transcriber.transcribe(audio_file, config)
    except Exception as exc:
        log.error("transcription failed", error_type=type(exc).__name__)
        raise ValueError("Transcription failed") from exc
    else:
        if (
            transcript.status == assembly.TranscriptStatus.error
            or transcript.utterances is None
        ):
            log.error("transcription failed", provider_status="error")
            raise ValueError("Transcription failed")
    finally:
        if audio_file and os.path.exists(audio_file):
            log.info("cleaning up audio file")
            os.remove(audio_file)

    # AssemblyAI diarization carries no role evidence, so uploaded speakers stay
    # unverified; see label_speakers.
    log.info("structuring transcript data")
    structured_transcript = unverified_speakers(
        [
            TranscriptEntry(
                speaker=utterance.speaker or "Unknown",
                content=utterance.text,
                startTime=utterance.start,
                endTime=utterance.end,
            )
            for utterance in transcript.utterances
        ]
    )

    log.info("transcription complete", duration=transcript.audio_duration)
    return TranscriptionResult(
        transcript=structured_transcript,
        duration=transcript.audio_duration or 0,
    )


class SpeakerRolesUnbound(ValueError):
    """Two source speakers, but no source metadata binds either to the clinician."""


def unverified_speakers(entries: list[TranscriptEntry]) -> list[TranscriptEntry]:
    """Keep distinct source labels without claiming a clinical role."""
    return [
        entry.model_copy(update={"speaker": f"Unverified speaker ({entry.speaker})"})
        for entry in entries
    ]


def label_speakers(
    entries: list[TranscriptEntry], *, clinician_label: str | None = None
) -> list[TranscriptEntry]:
    """Assign Doctor/Patient only from source metadata, never from speech.

    The raw speaker labels differ by source: AssemblyAI (audio upload) uses
    ``"A"``/``"B"``, while Recall (Zoom bot) uses the participant display name.
    Downstream consumers -- note generation and, critically,
    ``reconstruct_patient_text`` for engagement scoring -- only recognize the
    literal ``"Patient"``/``"Doctor"`` labels.

    The transcript is spoken by the people being labeled, so neither its text
    nor a model reading it may decide a role. The only role evidence accepted
    is ``clinician_label``: a source label the caller bound to the clinician
    from provider metadata (the Zoom meeting host). A participant label is not
    acoustic diarization, so one or three-plus source labels keep distinct
    unverified labels. Two source labels without a bound clinician raise
    ``SpeakerRolesUnbound``; callers then store ``unverified_speakers``.
    ``openai`` is re-exported here only so tests can assert no model is called.
    """
    if not entries:
        return entries

    raw_labels: list[str] = []
    for entry in entries:
        if entry.speaker not in raw_labels:
            raw_labels.append(entry.speaker)

    if len(raw_labels) != 2:
        log.info("speaker roles unresolved", speaker_count=len(raw_labels))
        return unverified_speakers(entries)

    if clinician_label not in raw_labels:
        log.info("speaker roles unbound", speaker_count=2)
        raise SpeakerRolesUnbound("No source metadata binds a clinician speaker.")

    log.info("speaker roles bound from source metadata", speaker_count=2)
    return [
        entry.model_copy(
            update={
                "speaker": "Doctor" if entry.speaker == clinician_label else "Patient"
            }
        )
        for entry in entries
    ]


def extract_doctor_classification(reasoning: str | None) -> str | None:
    """Free-text reasoning over a transcript never selects a clinical speaker.

    Such reasoning quotes what participants said, so a participant can dictate
    its conclusion. Roles come only from ``label_speakers(clinician_label=...)``.
    """
    if reasoning is not None:
        log.warning("free-text speaker classification refused")
    return None
