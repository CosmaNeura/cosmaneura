"""Create a single-use staging job template containing only pinned synthetic audio."""

import base64
import hashlib
import json
import sys
from pathlib import Path

from recognize import CASES

IMAGE = "cosmaneurastagingregistry.azurecr.io/scribe-beta/api@sha256:300b9c21fa0a230753c41f096a0cd17db6d16861f4287656909589a4190695da"
ENDPOINT = "https://cosmaneura-staging-scribe-speech.cognitiveservices.azure.com"


def template(job, directory):
    (container,) = job["properties"]["template"]["containers"]
    env = {e["name"]: e.get("value") for e in container["env"]}
    if (
        job["name"] != "scribe-staging-synthetic-stt"
        or container["image"] != IMAGE
        or container["command"]
        != ["python", "-m", "cosmaneura_scribe.speech_smoke_runner"]
        or container.get("args")
        or env.get("COSMANEURA_SCRIBE_AZURE_SPEECH_ENDPOINT") != ENDPOINT
    ):
        raise ValueError("Unexpected staging job configuration")
    args = [Path(__file__).with_name("recognize.py").read_text()]
    for device, _, _, expected in CASES:
        audio = (directory / (device + ".wav")).read_bytes()
        if hashlib.sha256(audio).hexdigest() != expected:
            raise ValueError("Refused unknown audio before upload")
        encoded = base64.b64encode(audio).decode("ascii")
        parts = [encoded[i : i + 8192] for i in range(0, len(encoded), 8192)]
        args.extend([str(len(parts)), *parts])
    return {"containers": [{**container, "command": ["python", "-c"], "args": args}]}


if __name__ == "__main__":
    print(json.dumps(template(json.load(sys.stdin), Path(sys.argv[1]))))
