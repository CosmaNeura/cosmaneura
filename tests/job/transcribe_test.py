# pyright: reportReturnType=false

import os

import pytest

from app.jobs.transcribe import perform, transcribe_audio

from app.models.ai_visit_transcript import AIVisitTranscript
from app.models.visit_audio_file import VisitAudioFile

_RUN_LIVE_TRANSCRIPTION_TESTS = os.getenv("RUN_LIVE_TRANSCRIPTION_TESTS") == "true"
_HAS_TRANSCRIPTION_CREDS = all(
    os.getenv(env_var)
    for env_var in [
        "AZURE_UPLOADS_ACCOUNT_URL",
        "AZURE_UPLOADS_ACCOUNT_KEY",
        "AZURE_UPLOADS_CONTAINER_NAME",
        "ASSEMBLY_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_ENDPOINT",
    ]
)

pytestmark = pytest.mark.skipif(
    not (_RUN_LIVE_TRANSCRIPTION_TESTS and _HAS_TRANSCRIPTION_CREDS),
    reason=(
        "requires live transcription services; set RUN_LIVE_TRANSCRIPTION_TESTS=true "
        "and Azure uploads, AssemblyAI, and Azure OpenAI credentials"
    ),
)


def count_transcripts_for_audio_file(audio_file: VisitAudioFile) -> int:
    return AIVisitTranscript.where(
        (AIVisitTranscript.doctor_id == audio_file.doctor_id)
        & (AIVisitTranscript.appointment_id == audio_file.appointment_id)
        & (AIVisitTranscript.patient_id == audio_file.patient_id)
    ).count()


def assert_unverified_speakers(transcript) -> None:
    # Uploaded audio carries no role evidence; diarized speakers stay unverified.
    speakers = {te.speaker for te in transcript}
    assert len(speakers) >= 2
    assert all(speaker.startswith("Unverified speaker (") for speaker in speakers)


def test_perform_idempotency():
    # Created in test seeds.
    audio_file = VisitAudioFile.get(
        azure_file_name="SHORT-teresa-jensen-mock-appointment-11-15-2024.m4a"
    )
    assert audio_file is not None
    assert count_transcripts_for_audio_file(audio_file) == 0

    perform(audio_file.id)
    assert count_transcripts_for_audio_file(audio_file) == 1

    transcript = AIVisitTranscript.get(
        doctor_id=audio_file.doctor_id,
        appointment_id=audio_file.appointment_id,
        patient_id=audio_file.patient_id,
    )
    assert transcript is not None

    perform(audio_file.id)
    assert count_transcripts_for_audio_file(audio_file) == 1

    latest_transcript = AIVisitTranscript.get(
        doctor_id=audio_file.doctor_id,
        appointment_id=audio_file.appointment_id,
        patient_id=audio_file.patient_id,
    )
    assert latest_transcript is not None
    assert transcript.id == latest_transcript.id


def test_wav_transcription():
    # Created in test seeds.
    audio_file = VisitAudioFile.get(
        azure_file_name="SHORT-teresa-jensen-mock-appointment-11-15-2024.wav"
    )
    assert audio_file is not None

    result = transcribe_audio(audio_file)

    assert result.duration <= 305  # SHORT versions were trimmed to 5 min exactly.
    assert_unverified_speakers(result.transcript)


def test_m4a_transcription():
    # Created in test seeds.
    audio_file = VisitAudioFile.get(
        azure_file_name="SHORT-teresa-jensen-mock-appointment-11-15-2024.m4a"
    )
    assert audio_file is not None

    result = transcribe_audio(audio_file)

    assert result.duration <= 305  # SHORT versions were trimmed to 5 min exactly.
    assert_unverified_speakers(result.transcript)


def test_mp4_transcription():
    # Created in test seeds.
    audio_file = VisitAudioFile.get(
        azure_file_name="SHORT-teresa-jensen-mock-appointment-11-15-2024.mp4"
    )
    assert audio_file is not None

    result = transcribe_audio(audio_file)

    assert result.duration <= 305  # SHORT versions were trimmed to 5 min exactly.
    assert_unverified_speakers(result.transcript)


def test_avi_transcription():
    # Created in test seeds.
    audio_file = VisitAudioFile.get(
        azure_file_name="SHORT-teresa-jensen-mock-appointment-11-15-2024.avi"
    )
    assert audio_file is not None

    result = transcribe_audio(audio_file)

    assert result.duration <= 305  # SHORT versions were trimmed to 5 min exactly.
    assert_unverified_speakers(result.transcript)


def test_mov_transcription():
    # Created in test seeds.
    audio_file = VisitAudioFile.get(
        azure_file_name="SHORT-teresa-jensen-mock-appointment-11-15-2024.mov"
    )
    assert audio_file is not None

    result = transcribe_audio(audio_file)

    assert result.duration <= 305  # SHORT versions were trimmed to 5 min exactly.
    assert_unverified_speakers(result.transcript)
