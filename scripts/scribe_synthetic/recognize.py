"""Compare each captured synthetic WAV to the pinned spoken reference inside the Speech job."""

import asyncio
import base64
import hashlib
import re
import sys
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

# These are canonical WAVs emitted by the two platform-specific capture adapters.
CASES = (
    (
        "desktop",
        "mixed",
        "sample-001",
        "b28bb0dc7ec42f34fd3bce44ccdce0e8961077b830fdbbf8abf6475372558236",
    ),
    (
        "mobile",
        "microphone",
        "sample-002",
        "2ba1a1d641b327d457708b389cda8f1cc058e09aedea6be2fe1823168495bcd2",
    ),
)


def words(text):
    # The first reference says "three days". Azure may render that as "3 days".
    return [
        "three" if word == "3" else word for word in re.findall(r"\w+", text.casefold())
    ]


async def run(directory):
    # These modules come from the immutable Speech image, outside the Core package.
    smoke = import_module("cosmaneura_scribe.speech_smoke_runner")
    stt = import_module("cosmaneura_scribe.transcription")
    schemas = import_module("cosmaneura_scribe.schemas")
    normalize = import_module(
        "cosmaneura_scribe.azure_speech_source"
    ).normalize_azure_source
    manifest = smoke._load_validated_manifest(smoke.FIXTURE_ROOT)
    cases = {case.case_id: case for case in manifest.cases}
    provider = stt.build_speech_to_text_provider(smoke.get_settings())
    try:
        offset = 1
        for device, channel, case_id, digest in CASES:
            count = int(sys.argv[offset])
            if not 1 <= count <= 48:
                raise ValueError("Invalid synthetic input count")
            raw = base64.b64decode(
                "".join(sys.argv[offset + 1 : offset + 1 + count]), validate=True
            )
            offset += count + 1
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("Unrecognized synthetic recording")
            path = directory / (device + ".wav")
            path.write_bytes(raw)
            case = cases[case_id]
            track = stt.AudioTrack(uuid4(), schemas.CaptureChannel(channel), path)
            request = stt.TranscriptionRequest(
                uuid4(), case.consent_record_id, "en-US", (track,)
            )
            result = await provider.transcribe(request)
            source = normalize(result)
            actual = " ".join(segment.content for segment in source.segments)
            if result.duration_ms <= 0 or words(actual) != words(
                case.reference_path.read_text()
            ):
                raise ValueError(device + " transcript wrong or empty")
            print(device + " transcript matches", flush=True)
        if offset != len(sys.argv):
            raise ValueError("Unexpected synthetic input")
    finally:
        await provider.close()


if __name__ == "__main__":
    try:
        with TemporaryDirectory() as tmp:
            asyncio.run(run(Path(tmp)))
    except Exception as error:
        # Only the two closed mismatch messages may reach CI. SDK errors can
        # carry request details and are deliberately suppressed here.
        message = str(error)
        if message not in (
            "desktop transcript wrong or empty",
            "mobile transcript wrong or empty",
        ):
            message = "Synthetic Speech pipeline failed"
        print(message, file=sys.stderr)
        raise SystemExit(1) from None
