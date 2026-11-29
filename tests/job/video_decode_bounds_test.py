"""Bounds for visit-video decode.

Visit transcription turns an uploaded video into PCM WAV with ffmpeg and does
not limit how long that process runs or how large the WAV may grow. These
tests are the spec for that gap: they fail while a signed-in clinician can
queue a supported video extension and the worker decodes it without a
duration cap and without a decoded-size cap.

The worker container is 1 vCPU, so the replica's ephemeral disk is 4 GiB, and
the downloaded object stays on disk until ffmpeg returns. Visit uploads may
be as large as ``MAX_VISIT_UPLOAD_BYTES``. Decoded PCM has to stay inside the
remainder, and a recording past the duration cap has to be refused before
transcription is queued.
"""

from __future__ import annotations

import json
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.jobs.transcribe as transcribe
from app.commands.uploads import upload_visit_audio_file as upload_command
from app.commands.uploads.sas import MAX_VISIT_UPLOAD_BYTES

from tests.factories import DoctorFactory

# 512 MiB of PCM plus a 2 GiB source still fits in the 4 GiB replica disk
# with room for the image. 45 minutes is the longest decoded recording the
# worker may accept. ffmpeg's file-size limit can close slightly past -fs.
MAX_DECODED_WAV_BYTES = 512 * 1024 * 1024
DECODED_WAV_SLACK_BYTES = 2 * 1024 * 1024
MAX_DECODED_DURATION_SECONDS = 45 * 60
_WAV_BYTES_PER_SAMPLE = 2
_POLL_SECONDS = 0.02


def _run(args: list[str]) -> None:
    subprocess.run(args, check=True, timeout=180)


def _probe(path: Path) -> tuple[float, int, int]:
    completed = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    payload = json.loads(completed.stdout)
    stream = next(
        item for item in payload["streams"] if item.get("codec_type") == "audio"
    )
    duration = float(payload["format"]["duration"])
    return duration, int(stream["sample_rate"]), int(stream["channels"])


def _pcm_bytes(duration: float, sample_rate: int, channels: int) -> int:
    return int(duration * sample_rate * channels * _WAV_BYTES_PER_SAMPLE)


def _write_compressed_audio(
    path: Path,
    *,
    sample_rate: int,
    channels: int,
    duration_seconds: int,
) -> tuple[float, int, int]:
    layout = "mono" if channels == 1 else "stereo"
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r={sample_rate}:cl={layout}",
            "-t",
            str(duration_seconds),
            "-c:a",
            "flac",
            str(path),
        ]
    )
    return _probe(path)


@pytest.fixture(scope="module")
def over_size_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """96 kHz stereo silence, long enough that PCM exceeds the disk budget.

    FLAC keeps the sample rate, so the decoded WAV is much larger than the
    upload. The encoded file itself stays far under the 2 GB visit limit.
    """

    path = tmp_path_factory.mktemp("over-size") / "visit.mp4"
    duration, sample_rate, channels = _write_compressed_audio(
        path,
        sample_rate=96000,
        channels=2,
        duration_seconds=1450,
    )
    assert _pcm_bytes(duration, sample_rate, channels) > (
        MAX_DECODED_WAV_BYTES + DECODED_WAV_SLACK_BYTES
    )
    assert path.stat().st_size < MAX_VISIT_UPLOAD_BYTES
    return path


@pytest.fixture(scope="module")
def over_duration_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """8 kHz mono silence past the duration cap, still under the byte cap."""

    path = tmp_path_factory.mktemp("over-duration") / "visit.mp4"
    duration, sample_rate, channels = _write_compressed_audio(
        path,
        sample_rate=8000,
        channels=1,
        duration_seconds=MAX_DECODED_DURATION_SECONDS + 60,
    )
    assert duration > MAX_DECODED_DURATION_SECONDS
    pcm_bytes = _pcm_bytes(duration, sample_rate, channels)
    assert pcm_bytes <= MAX_DECODED_WAV_BYTES
    assert path.stat().st_size < MAX_VISIT_UPLOAD_BYTES
    return path


@pytest.fixture(scope="module")
def short_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("short-video") / "visit.mp4"
    duration, _sample_rate, _channels = _write_compressed_audio(
        path,
        sample_rate=16000,
        channels=1,
        duration_seconds=2,
    )
    assert duration < 5
    return path


class _WavObservation:
    def __init__(self) -> None:
        self.max_bytes = 0
        self.max_duration = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, roots: list[Path]) -> None:
        def watch() -> None:
            while not self._stop.is_set():
                self._sample(roots)
                self._stop.wait(_POLL_SECONDS)
            self._sample(roots)

        self._thread = threading.Thread(target=watch, daemon=True)
        self._thread.start()

    def _sample(self, roots: list[Path]) -> None:
        for root in roots:
            if not root.exists():
                continue
            candidates = [root] if root.is_file() else list(root.glob("*.wav"))
            for path in candidates:
                if not path.is_file():
                    continue
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                self.max_bytes = max(self.max_bytes, size)
                if (
                    size < 64
                    or path.suffix != ".wav"
                    or size > MAX_DECODED_WAV_BYTES + DECODED_WAV_SLACK_BYTES
                ):
                    continue
                try:
                    duration, _rate, _channels = _probe(path)
                except (
                    subprocess.CalledProcessError,
                    json.JSONDecodeError,
                    StopIteration,
                    OSError,
                    ValueError,
                ):
                    continue
                self.max_duration = max(self.max_duration, duration)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _decode(video: Path, output: Path) -> tuple[Exception | None, _WavObservation]:
    observation = _WavObservation()
    observation.start([output, output.parent, Path("/tmp"), Path("tmp")])
    error: Exception | None = None
    try:
        transcribe.extract_audio_from_video(
            video_path=str(video),
            format="mp4",
            output_audio_path=str(output),
        )
    except Exception as exc:
        error = exc
    finally:
        observation.stop()
    return error, observation


def test_short_video_still_decodes(short_video: Path, tmp_path: Path) -> None:
    output = tmp_path / "short.wav"
    error, observation = _decode(short_video, output)
    assert error is None
    assert output.exists()
    duration, _rate, _channels = _probe(output)
    assert 0 < duration < 5
    assert observation.max_bytes <= MAX_DECODED_WAV_BYTES


def test_decoded_wav_cannot_grow_past_the_worker_disk_budget(
    over_size_video: Path, tmp_path: Path
) -> None:
    output = tmp_path / "decoded.wav"
    error, observation = _decode(over_size_video, output)
    assert observation.max_bytes <= MAX_DECODED_WAV_BYTES + DECODED_WAV_SLACK_BYTES
    if output.exists():
        assert output.stat().st_size <= (
            MAX_DECODED_WAV_BYTES + DECODED_WAV_SLACK_BYTES
        )
    assert error is not None


def test_decoded_duration_cannot_pass_the_visit_cap(
    over_duration_video: Path, tmp_path: Path
) -> None:
    output = tmp_path / "decoded.wav"
    error, observation = _decode(over_duration_video, output)
    assert observation.max_duration <= MAX_DECODED_DURATION_SECONDS
    assert observation.max_bytes <= MAX_DECODED_WAV_BYTES + DECODED_WAV_SLACK_BYTES
    assert error is not None


@pytest.mark.parametrize("extension", ["mp4", "mov", "avi"])
def test_transcribe_audio_refuses_overlong_video_before_assembly(
    over_duration_video: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extension: str,
) -> None:
    blob_name = f"visit_{'a' * 43}.{extension}"
    assembly_called = False

    def download(visit: object) -> str:
        destination = tmp_path / f"downloaded-{blob_name}"
        destination.write_bytes(over_duration_video.read_bytes())
        assert destination.stat().st_size == over_duration_video.stat().st_size
        return str(destination)

    def transcribe_stub(*_args: object, **_kwargs: object) -> None:
        nonlocal assembly_called
        assembly_called = True
        raise AssertionError("assembly must not run for an over-cap video")

    monkeypatch.setattr(transcribe, "download_blob", download)
    monkeypatch.setattr(transcribe.assembly.Transcriber, "transcribe", transcribe_stub)

    observation = _WavObservation()
    observation.start([tmp_path, Path("/tmp"), Path("tmp")])
    try:
        with pytest.raises(Exception):
            transcribe.transcribe_audio(SimpleNamespace(azure_file_name=blob_name))
    finally:
        observation.stop()

    assert observation.max_duration <= MAX_DECODED_DURATION_SECONDS
    assert observation.max_bytes <= MAX_DECODED_WAV_BYTES + DECODED_WAV_SLACK_BYTES
    assert assembly_called is False


def test_overlong_video_is_not_queued(
    over_duration_video: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[object] = []

    def download(visit: object) -> str:
        name = getattr(visit, "azure_file_name", "blob.mp4")
        destination = tmp_path / f"downloaded-{name}"
        destination.write_bytes(over_duration_video.read_bytes())
        return str(destination)

    monkeypatch.setattr(transcribe, "download_blob", download)
    monkeypatch.setattr(
        transcribe,
        "queue",
        lambda *args, **kwargs: queued.append((args, kwargs)),
    )

    doctor = DoctorFactory.build().save()
    observation = _WavObservation()
    observation.start([tmp_path, Path("/tmp"), Path("tmp")])
    try:
        upload_command.perform(
            doctor=doctor,
            file_name=f"visit_{'b' * 43}.mp4",
            patient_name="Synthetic Patient",
            appointment_date=datetime(2026, 1, 15, tzinfo=timezone.utc),
            date_of_birth=datetime(1990, 1, 1, tzinfo=timezone.utc),
        )
    finally:
        observation.stop()

    assert queued == []
    assert observation.max_duration <= MAX_DECODED_DURATION_SECONDS
    assert observation.max_bytes <= MAX_DECODED_WAV_BYTES + DECODED_WAV_SLACK_BYTES


def test_disk_budget_is_below_the_visit_upload_plus_replica_disk() -> None:
    """The cap has to leave the 2 GB source on disk beside the WAV."""

    replica_ephemeral_bytes = 4 * 1024 * 1024 * 1024
    assert (
        MAX_VISIT_UPLOAD_BYTES + MAX_DECODED_WAV_BYTES + DECODED_WAV_SLACK_BYTES
        < replica_ephemeral_bytes
    )
    assert transcribe.extract_audio_from_video.__code__.co_filename.endswith(
        "transcribe.py"
    )
