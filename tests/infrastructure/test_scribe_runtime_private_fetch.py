"""Authenticated / vendored Scribe source fetch; pin and hash stay fixed."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from scripts import build_scribe_runtime as builder
from scripts.scribe_runtime_lineage import RUNTIME_SHA256
from scripts.scribe_runtime_pin import (
    SCRIBE_RUNTIME_IMAGE_DIGEST,
    SCRIBE_SOURCE_REPOSITORY,
    SCRIBE_SOURCE_REVISION,
    SCRIBE_SOURCE_VENDOR,
    SCRIBE_SOURCE_VENDOR_SHA256,
)

ROOT = Path(__file__).resolve().parents[2]

# Frozen expectations for this change: the reviewed pin and content hash must
# not move. Update only with an intentional pin bump, never as a side effect.
PINNED_REVISION = "45e979fd680ed7b9aa5e3a5a4f6f7e72ff27618f"
PINNED_RUNTIME_DIGEST = (
    "sha256:42c62756b5a4a62eda41400a8dcd4181499504b33887928d4dd2950cda9ecffc"
)
PINNED_VENDOR_SHA256 = (
    "2b2d9357e33172872d2ec513cbb3075e3a241b58b6fc994b9cfb2c943c7d7441"
)


def test_pin_and_runtime_module_hash_unchanged():
    assert SCRIBE_SOURCE_REVISION == PINNED_REVISION
    assert SCRIBE_RUNTIME_IMAGE_DIGEST == PINNED_RUNTIME_DIGEST
    assert SCRIBE_SOURCE_VENDOR.endswith(f"{PINNED_REVISION}.bundle")
    assert SCRIBE_SOURCE_VENDOR_SHA256 == PINNED_VENDOR_SHA256
    assert len(RUNTIME_SHA256) == 64
    assert SCRIBE_SOURCE_REPOSITORY == (
        "https://github.com/CosmaNeura/cosmaneura-scribe.git"
    )


def test_vendor_bundle_matches_pinned_sha256():
    vendor = ROOT / SCRIBE_SOURCE_VENDOR
    assert vendor.is_file()
    assert (
        hashlib.sha256(vendor.read_bytes()).hexdigest() == SCRIBE_SOURCE_VENDOR_SHA256
    )


def test_fetch_prefers_vendor_without_network_or_token(tmp_path, monkeypatch):
    recorded: list[tuple[str, str | None]] = []
    checkouts: list[list[str]] = []

    def clone(source: str, destination: Path, *, token: str | None = None) -> None:
        recorded.append((source, token))
        destination.mkdir()

    def command(arguments: list[str]) -> str:
        checkouts.append(arguments)
        return ""

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(builder, "clone_scribe_source", clone)
    monkeypatch.setattr(builder, "command", command)

    builder.fetch_scribe_source(tmp_path / "source")
    assert recorded == [(str(ROOT / SCRIBE_SOURCE_VENDOR), None)]
    assert checkouts == [
        [
            "git",
            "-C",
            str(tmp_path / "source"),
            "checkout",
            "--quiet",
            "--detach",
            SCRIBE_SOURCE_REVISION,
        ]
    ]


def test_fetch_fails_closed_on_vendor_hash_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "SCRIBE_SOURCE_VENDOR_SHA256", "0" * 64)

    def refuse(*args, **kwargs):
        raise AssertionError("must not clone after hash mismatch")

    monkeypatch.setattr(builder, "clone_scribe_source", refuse)
    with pytest.raises(ValueError, match="scribe_runtime_source_vendor_hash_rejected"):
        builder.fetch_scribe_source(tmp_path / "source")


def test_remote_fetch_sends_authentication_and_fails_closed_without_it(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    with pytest.raises(ValueError, match="scribe_runtime_source_auth_required"):
        builder.fetch_scribe_source(tmp_path / "missing-auth")

    seen_argv: list[str] = []
    seen_token_in_argv = False
    seen_askpass: str | None = None
    seen_fetch_token: str | None = None
    seen_url: str | None = None

    def fake_run(arguments, **kwargs):
        nonlocal seen_token_in_argv, seen_askpass, seen_fetch_token, seen_url
        environment = kwargs["env"]
        seen_argv[:] = list(arguments)
        seen_token_in_argv = any(
            "synthetic-token" in part for part in arguments if isinstance(part, str)
        )
        seen_askpass = environment.get("GIT_ASKPASS")
        seen_fetch_token = environment.get("SCRIBE_FETCH_TOKEN")
        seen_url = arguments[arguments.index("--no-checkout") + 1]
        Path(arguments[-1]).mkdir()
        return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    monkeypatch.setattr(builder.subprocess, "run", fake_run)
    monkeypatch.setattr(builder, "command", lambda arguments: "")
    builder.fetch_scribe_source(tmp_path / "authed")
    assert seen_fetch_token == "synthetic-token"
    assert seen_askpass
    assert seen_token_in_argv is False
    assert seen_url is not None
    assert seen_url.startswith("https://x-access-token@github.com/")
    assert "synthetic-token" not in seen_url
    assert seen_argv[:3] == ["git", "clone", "--quiet"]


def test_remote_auth_failure_is_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")

    def fake_run(arguments, **kwargs):
        return subprocess.CompletedProcess(arguments, 128, stdout="", stderr="auth")

    monkeypatch.setattr(builder.subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="scribe_runtime_source_auth_rejected"):
        builder.clone_scribe_source(
            SCRIBE_SOURCE_REPOSITORY, tmp_path / "dest", token="synthetic-token"
        )
