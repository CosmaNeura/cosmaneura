"""Regression for Scribe bundle child health vs #995 runtime-only layering.

Live pin: infra/production_live_settings.tf receiver_contract_sha256 =
97008da096194099a55fa8c1f0d8e32fb0cbf3791802a8fa719f3b3f6940e19a
(sha256 of sealed /app/provider/receiver-image-manifest.json). That seal is
produced by Scribe prepare_receiver_image_context.py + a retained
--qualified-receiver checkpoint, then layered by Dockerfile.core-bundle's
runtime stage. Those exact sealed bytes are not in this repo; they live in the
operator-held sealed context / production image. Public fixture rebuilds do not
match 97008da0 and must not replace the pin.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from scripts import build_scribe_runtime as builder
from scripts.scribe_runtime_pin import RUNTIME_DIGEST_LABEL

LIVE_RECEIVER_CONTRACT = (
    "97008da096194099a55fa8c1f0d8e32fb0cbf3791802a8fa719f3b3f6940e19a"
)


def _layer_dockerfile_from_build_text(source: str) -> str | None:
    match = re.search(
        r'\(layer / "Dockerfile"\)\.write_text\(\n(?P<body>(?:            .*\n)+?)        \)',
        source,
    )
    return match.group("body") if match else None


@pytest.mark.xfail(
    strict=True,
    reason=(
        "blocked: Core just build still runtime-only (#995); cannot layer "
        "/app/provider matching live 97008da0… without retained sealed context "
        "(not in repo; ACR/operator-held). Remove xfail when seal is supplied."
    ),
)
def test_production_layer_copies_provider_tree_for_child():
    """Fails on M (runtime-only); passes once matching sealed /app/provider is layered."""
    source = Path(builder.__file__).read_text()
    body = _layer_dockerfile_from_build_text(source)
    assert body is not None, "build() must still emit a final layer Dockerfile"
    joined = "".join(
        line.strip().strip("f").strip('"').strip("'") for line in body.splitlines()
    )
    assert "/opt/scribe/runtime" in joined
    assert "chown=10001:10001" in joined
    assert "/app/provider" in joined
    assert "provider-config" in joined
    assert "encrypted-audio" in joined
    assert "{RUNTIME_DIGEST_LABEL}" in joined or RUNTIME_DIGEST_LABEL in joined


def test_live_receiver_contract_pin_remains_97008da0():
    pin = Path("infra/production_live_settings.tf").read_text()
    match = re.search(
        r'receiver_contract_sha256\s*=\s*"([0-9a-f]{64})"',
        pin,
    )
    assert match is not None
    assert match.group(1) == LIVE_RECEIVER_CONTRACT


def test_child_spawn_contract_still_expects_provider_layout():
    source = Path("app/scribe_bundle.py").read_text()
    assert 'CHILD_SCRIPT = "/app/provider/core_bundle_child.py"' in source
    assert 'PYTHON = "/opt/scribe/runtime/bin/python"' in source
    assert 'PYTHONPATH="/app/provider/identity-source:/app/provider"' in source
    assert "user=10001" in source and "group=10001" in source
    assert 'cwd="/opt/scribe"' in source
    assert 'AZURE_TOKEN_CREDENTIALS="ManagedIdentityCredential"' in source


def test_m_layer_dockerfile_is_still_runtime_only():
    """Documents the current blocked publish path (no fake seal shipped)."""
    source = Path(builder.__file__).read_text()
    body = _layer_dockerfile_from_build_text(source)
    assert body is not None
    joined = "".join(
        line.strip().strip("f").strip('"').strip("'") for line in body.splitlines()
    )
    assert "/opt/scribe/runtime" in joined
    assert "/app/provider" not in joined


@pytest.mark.parametrize(
    "fragment",
    [
        "COPY --from={runtime_ref} /opt/scribe/runtime /opt/scribe/runtime\n",
    ],
)
def test_runtime_only_layer_fragment_is_insufficient_alone(fragment):
    assert "/app/provider" not in fragment
