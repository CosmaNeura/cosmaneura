"""Regression for Scribe bundle child health vs #995 runtime-only layering.

Fails on M (ffe86e2d): final layer Dockerfile copies only /opt/scribe/runtime.
Passes here: sealed /app/provider (+ identity-source) is staged and COPY'd as
uid 10001, and receiver_contract_sha256 matches the reproducible new seal
01833b9d… (John-approved draft seal; live Plan/Apply separate).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from scripts import build_scribe_runtime as builder
from scripts.scribe_runtime_pin import (
    PROVIDER_CONTRACT_LABEL,
    RUNTIME_DIGEST_LABEL,
    SCRIBE_PROVIDER_CONTRACT_SHA256,
)

NEW_RECEIVER_CONTRACT = (
    "01833b9d45cb5c75ae5070d9dd2cbd593cf39eba70f8fc45d6dcd076073d709b"
)


def _layer_dockerfile_from_build_text(source: str) -> str | None:
    """Extract the f-string that writes the final layer Dockerfile."""
    match = re.search(
        r'\(layer / "Dockerfile"\)\.write_text\(\n(?P<body>(?:            .*\n)+?)        \)',
        source,
    )
    return match.group("body") if match else None


def test_production_layer_dockerfile_must_copy_provider_tree_for_child():
    """Fails on M (runtime-only); passes once sealed /app/provider is layered."""
    source = Path(builder.__file__).read_text()
    body = _layer_dockerfile_from_build_text(source)
    assert body is not None, "build() must still emit a final layer Dockerfile"
    joined = "".join(
        line.strip().strip("f").strip('"').strip("'") for line in body.splitlines()
    )
    assert "/opt/scribe/runtime" in joined
    assert "chown=10001:10001" in joined
    assert "COPY --chown=10001:10001 provider /app/provider" in joined
    assert "provider-config" in joined
    assert "encrypted-audio" in joined
    assert "{RUNTIME_DIGEST_LABEL}" in joined
    assert "{PROVIDER_CONTRACT_LABEL}" in joined
    # identity-source + receiver-image-manifest.json are staged into provider/
    # before the COPY (stage_provider_tree), not named again in the Dockerfile.
    assert "def stage_provider_tree" in source
    assert 'output / "identity-source"' in source
    assert "receiver-image-manifest.json" in source
    assert "SCRIBE_PROVIDER_CONTRACT_SHA256" in source
    assert RUNTIME_DIGEST_LABEL == "com.cosmaneura.scribe-runtime-image-digest"
    assert PROVIDER_CONTRACT_LABEL == "com.cosmaneura.scribe-provider-contract-sha256"


def test_receiver_contract_pin_matches_reproducible_new_seal():
    assert SCRIBE_PROVIDER_CONTRACT_SHA256 == NEW_RECEIVER_CONTRACT
    pin = Path("infra/production_live_settings.tf").read_text()
    match = re.search(
        r'receiver_contract_sha256\s*=\s*"([0-9a-f]{64})"',
        pin,
    )
    assert match is not None
    assert match.group(1) == NEW_RECEIVER_CONTRACT


def test_child_spawn_contract_still_expects_provider_layout():
    source = Path("app/scribe_bundle.py").read_text()
    assert 'CHILD_SCRIPT = "/app/provider/core_bundle_child.py"' in source
    assert 'PYTHON = "/opt/scribe/runtime/bin/python"' in source
    assert 'PYTHONPATH="/app/provider/identity-source:/app/provider"' in source
    assert "user=10001" in source and "group=10001" in source
    assert 'cwd="/opt/scribe"' in source
    assert 'AZURE_TOKEN_CREDENTIALS="ManagedIdentityCredential"' in source


@pytest.mark.parametrize(
    "fragment",
    [
        "COPY --from={runtime_ref} /opt/scribe/runtime /opt/scribe/runtime\n",
    ],
)
def test_runtime_only_layer_fragment_is_insufficient_alone(fragment):
    """Documents M's #995 layer: runtime COPY alone cannot start the child."""
    assert "/app/provider" not in fragment
