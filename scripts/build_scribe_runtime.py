"""Rebuild the reviewed Scribe runtime locally, verify its OCI pin, layer Core.

No registry writes, runtime settings, application startup or release commands.
Scribe's source is fetched from the reviewed vendor bundle of the immutable
commit pin (or, when that bundle is absent, an authenticated GitHub fetch).
Anonymous HTTPS fallback is refused. The OCI is rebuilt from locked
dependencies, so no published runtime image or tag is needed.

When production api_enabled is true, the final Core layer also ships the sealed
receiver tree at /app/provider (identity-source + manifests, uid 10001) so the
bundle child can start. Runtime-only layering (#995) omitted that tree and left
CHILD_SCRIPT missing while the gateway still spawned it.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import uuid
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from scripts.scribe_runtime_check import PIN, command, runtime_required, verify_runtime
from scripts.scribe_runtime_lineage import MODULE_PATH, RUNTIME_SHA256
from scripts.scribe_runtime_oci import (
    digest,
    docker_archive_to_oci,
    normalize_build_runtime,
    package,
)
from scripts.scribe_runtime_pin import (
    BUILDKIT_IMAGE,
    DOCKERFILE_FRONTEND,
    PROVIDER_CONTRACT_LABEL,
    RUNTIME_DIGEST_LABEL,
    SCRIBE_PROVIDER_CONTRACT_SHA256,
    SCRIBE_QUALIFIED_IDENTITY_FIXTURE_SHA256,
    SCRIBE_QUALIFIED_IDENTITY_FIXTURE_URL,
    SCRIBE_RECEIVER_PYTHON_RUNTIME_IMAGE,
    SCRIBE_RECEIVER_UV_BUILDER_IMAGE,
    SCRIBE_RUNTIME_IMAGE_DIGEST,
    SCRIBE_SOURCE_REPOSITORY,
    SCRIBE_SOURCE_REVISION,
    SCRIBE_SOURCE_VENDOR,
    SCRIBE_SOURCE_VENDOR_SHA256,
    UV_BUILDER_IMAGE,
)

ROOT = Path(__file__).resolve().parents[1]


def source_auth_token() -> str | None:
    """Return a fetch token from the environment without printing it."""
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = os.environ.get(key)
        if value:
            return value
    return None


def clone_scribe_source(
    source: str, destination: Path, *, token: str | None = None
) -> None:
    """Clone Scribe source. Remote clones require a token; never log it."""
    if token is None:
        command(
            [
                "git",
                "clone",
                "--quiet",
                "--no-checkout",
                source,
                str(destination),
            ]
        )
        return
    if not source.startswith("https://"):
        raise ValueError("scribe_runtime_source_auth_unsupported")
    # Username in the URL; password only via GIT_ASKPASS so argv/logs stay clean.
    authenticated = "https://x-access-token@" + source.removeprefix("https://")
    with tempfile.TemporaryDirectory(prefix="core-scribe-askpass-") as temporary:
        askpass = Path(temporary) / "askpass"
        askpass.write_text("#!/bin/sh\nprintf '%s\\n' \"$SCRIBE_FETCH_TOKEN\"\n")
        askpass.chmod(0o700)
        environment = dict(os.environ)
        for key in (
            "OP_SERVICE_ACCOUNT_TOKEN",
            "OP_SOCK",
            "OP_CONNECT_TOKEN",
            "SENTRY_AUTH_TOKEN",
            "SENTRY_ORG",
            "SENTRY_PROJECT",
        ):
            environment.pop(key, None)
        environment["SCRIBE_FETCH_TOKEN"] = token
        environment["GIT_ASKPASS"] = str(askpass)
        environment["GIT_TERMINAL_PROMPT"] = "0"
        environment["GIT_CONFIG_COUNT"] = "1"
        environment["GIT_CONFIG_KEY_0"] = "credential.helper"
        environment["GIT_CONFIG_VALUE_0"] = ""
        result = subprocess.run(
            [
                "git",
                "clone",
                "--quiet",
                "--no-checkout",
                authenticated,
                str(destination),
            ],
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        if result.returncode:
            raise ValueError("scribe_runtime_source_auth_rejected")


def fetch_scribe_source(destination: Path) -> None:
    """Fetch the pinned revision; prefer the hash-checked vendor bundle."""
    vendor = ROOT / SCRIBE_SOURCE_VENDOR
    if vendor.is_file():
        actual = hashlib.sha256(vendor.read_bytes()).hexdigest()
        if actual != SCRIBE_SOURCE_VENDOR_SHA256:
            raise ValueError("scribe_runtime_source_vendor_hash_rejected")
        clone_scribe_source(str(vendor), destination)
    else:
        token = source_auth_token()
        if token is None:
            raise ValueError("scribe_runtime_source_auth_required")
        clone_scribe_source(SCRIBE_SOURCE_REPOSITORY, destination, token=token)
    command(
        [
            "git",
            "-C",
            str(destination),
            "checkout",
            "--quiet",
            "--detach",
            SCRIBE_SOURCE_REVISION,
        ]
    )


@contextmanager
def runtime_builder(builder: str | None) -> Iterator[str]:
    """Own a fresh pinned OCI-capable builder unless the caller supplies one."""
    if builder is not None:
        yield builder
        return
    name = "core-scribe-" + uuid.uuid4().hex
    try:
        command(
            [
                "docker",
                "buildx",
                "create",
                "--name",
                name,
                "--driver",
                "docker-container",
                "--driver-opt",
                "image=" + BUILDKIT_IMAGE,
                "--bootstrap",
            ]
        )
        yield name
    finally:
        command(["docker", "buildx", "rm", name])


def source_context(repository: Path, output: Path) -> None:
    if (
        command(["git", "-C", str(repository), "rev-parse", "HEAD"])
        != SCRIBE_SOURCE_REVISION
    ):
        raise ValueError("scribe_runtime_source_revision_rejected")
    names = command(
        [
            "git",
            "-C",
            str(repository),
            "ls-files",
            "--",
            "README.md",
            "pyproject.toml",
            "uv.lock",
            "services/api",
            "deployment/Dockerfile.core-bundle",
            "deployment/scribe-runtime-python",
            "scripts/standalone-provider/prepare_core_bundle_context.py",
        ]
    ).splitlines()
    if not names:
        raise ValueError("scribe_runtime_source_missing")
    # Adapt the sealed runtime subset from prepare_core_bundle_context.py for the
    # scribe-builder stage. The sealed receiver tree is prepared separately in
    # stage_provider_tree() and layered beside /opt/scribe/runtime when api is on.
    for name in names:
        source = repository / name
        expected = subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "-C",
                str(repository),
                "show",
                f"{SCRIBE_SOURCE_REVISION}:{name}",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout
        if (
            source.is_symlink()
            or not source.is_file()
            or source.read_bytes() != expected
        ):
            raise ValueError("scribe_runtime_source_bytes_rejected")
        if name in {
            "deployment/Dockerfile.core-bundle",
            "deployment/scribe-runtime-python",
        }:
            target = output / source.name
        elif name.startswith("scripts/"):
            continue
        else:
            target = output / "sealed" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(expected)
        target.chmod(0o644)
    dockerfile = output / "Dockerfile.core-bundle"
    original = dockerfile.read_text()
    if not original.startswith("# syntax=docker/dockerfile:1\n"):
        raise ValueError("scribe_runtime_dockerfile_rejected")
    dockerfile.write_text(
        original.replace(
            "# syntax=docker/dockerfile:1\n",
            f"# syntax={DOCKERFILE_FRONTEND}\n",
            1,
        )
    )


def prepare_runtime(
    core_image: str, root: Path, builder: str | None = None
) -> tuple[Path, str, str, str, str, str, list[str]]:
    """Run the identical refused-unless-reviewed builder and package path."""
    core_archive = root / "core.tar"
    command(["docker", "image", "save", "--output", str(core_archive), core_image])
    core_digest, core = docker_archive_to_oci(core_archive, root / "core-oci")
    if core.get("architecture") != "amd64" or core.get("os") != "linux":
        raise ValueError("scribe_runtime_core_platform_rejected")
    core_config = core.get("config")
    if not isinstance(core_config, dict):
        raise ValueError("scribe_runtime_core_config_rejected")
    core_revision = (core_config.get("Labels") or {}).get(
        "org.opencontainers.image.revision", ""
    )
    if not re.fullmatch(r"[0-9a-f]{40}", core_revision):
        raise ValueError("scribe_runtime_core_revision_rejected")
    core_user = core_config.get("User") or "0:0"
    if not re.fullmatch(r"[0-9]+(?::[0-9]+)?", core_user):
        raise ValueError("scribe_runtime_core_user_rejected")
    repository = root / "source"
    fetch_scribe_source(repository)
    context = root / "context"
    context.mkdir()
    source_context(repository, context)
    core_ref = "core-substrate@" + core_digest
    core_context = f"{core_ref}=oci-layout://{root / 'core-oci'}@{core_digest}"
    base = [
        "docker",
        "buildx",
        "build",
        "--platform",
        "linux/amd64",
        "--provenance=false",
        "--sbom=false",
    ]
    if builder:
        base.extend(["--builder", builder])
    stage = root / "runtime-stage.tar"
    command(
        [
            *base,
            "--target",
            "scribe-builder",
            "--build-context",
            core_context,
            "--build-arg",
            "CORE_IMAGE=" + core_ref,
            "--build-arg",
            "UV_BUILDER_IMAGE=" + UV_BUILDER_IMAGE,
            "--build-arg",
            "CORE_SOURCE_REVISION=" + core_revision,
            "--build-arg",
            "SCRIBE_SOURCE_REVISION=" + SCRIBE_SOURCE_REVISION,
            "--build-arg",
            "CORE_RUNTIME_USER=" + core_user,
            "--output",
            "type=docker,dest=" + str(stage),
            "-f",
            str(context / "Dockerfile.core-bundle"),
            str(context),
        ]
    )
    # Export/load only an untagged local builder image. Inspect its saved
    # configuration digest; never select a registry tag or publish it.
    with tarfile.open(stage) as archive:
        source = archive.extractfile("manifest.json")
        if source is None:
            raise ValueError("scribe_runtime_build_archive_rejected")
        entries = json.load(source)
        if len(entries) != 1 or entries[0].get("RepoTags"):
            raise ValueError("scribe_runtime_build_archive_rejected")
        source = archive.extractfile(entries[0]["Config"])
        if source is None:
            raise ValueError("scribe_runtime_build_archive_rejected")
        source.read()
    loaded = command(["docker", "image", "load", "--input", str(stage)])
    identities = re.findall(r"(?m)^Loaded image ID: (sha256:[0-9a-f]{64})$", loaded)
    if len(identities) != 1:
        raise ValueError("scribe_runtime_loaded_image_ambiguous")
    image_id = identities[0]
    container = command(
        [
            "docker",
            "create",
            "--network",
            "none",
            "--entrypoint",
            "/bin/true",
            image_id,
        ]
    )
    try:
        runtime = root / "runtime"
        command(["docker", "cp", container + ":/opt/scribe/runtime", str(runtime)])
    finally:
        command(["docker", "rm", container])
    module = (
        runtime
        / "lib/python3.13/site-packages/cosmaneura_scribe"
        / Path(MODULE_PATH).name
    )
    if digest(module.read_bytes()) != "sha256:" + RUNTIME_SHA256:
        raise ValueError("scribe_runtime_built_module_rejected")
    normalize_build_runtime(runtime)
    actual = package(runtime, root / "runtime-oci")
    return runtime, actual, core_ref, core_context, core_revision, core_user, base


def _load_scribe_module(repository: Path, name: str):
    path = repository / "scripts/standalone-provider" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"scribe_provider_{name}", path)
    if spec is None or spec.loader is None:
        raise ValueError("scribe_provider_module_unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    # prepare_receiver imports sibling modules by bare name.
    provider_dir = str(path.parent)
    if provider_dir not in sys.path:
        sys.path.insert(0, provider_dir)
    spec.loader.exec_module(module)
    return module


def fetch_qualified_identity_fixture(destination: Path) -> Path:
    """Download and verify the reviewed offline identity fixture zip."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(
        SCRIBE_QUALIFIED_IDENTITY_FIXTURE_URL, timeout=60
    ) as response:
        payload = response.read()
    if hashlib.sha256(payload).hexdigest() != SCRIBE_QUALIFIED_IDENTITY_FIXTURE_SHA256:
        raise ValueError("scribe_provider_identity_fixture_rejected")
    destination.write_bytes(payload)
    destination.chmod(0o644)
    return destination


def stage_provider_tree(repository: Path, output: Path) -> str:
    """Prepare sealed receiver files into the final /app/provider layout.

    Uses prepare_receiver_image_context only. The Scribe check module imports
    httpx for an ASGI smoke that Core's bare python3 build path does not carry;
    contract identity is the sha256 of receiver-image-manifest.json vs the pin.
    """
    if output.exists():
        raise ValueError("scribe_provider_output_exists")
    with tempfile.TemporaryDirectory(prefix="core-scribe-provider-") as temporary:
        root = Path(temporary)
        archive = fetch_qualified_identity_fixture(
            root / "qualified-native-identity-v1.zip"
        )
        qualified = root / "qualified-receiver"
        with zipfile.ZipFile(archive) as zipped:
            zipped.extractall(qualified)
        sealed = root / "sealed"
        preparer = _load_scribe_module(repository, "prepare_receiver_image_context")
        preparer.prepare_context(
            repository,
            qualified,
            sealed,
            source_revision=SCRIBE_SOURCE_REVISION,
            uv_builder_image=SCRIBE_RECEIVER_UV_BUILDER_IMAGE,
            python_runtime_image=SCRIBE_RECEIVER_PYTHON_RUNTIME_IMAGE,
        )
        manifest = sealed / "receiver-image-manifest.json"
        if manifest.is_symlink() or not manifest.is_file():
            raise ValueError("scribe_provider_manifest_rejected")
        with manifest.open("rb") as handle:
            contract = hashlib.file_digest(handle, "sha256").hexdigest()
        if contract != SCRIBE_PROVIDER_CONTRACT_SHA256:
            raise ValueError("scribe_provider_contract_rejected")
        if not (sealed / "identity-source").is_dir():
            raise ValueError("scribe_provider_identity_rejected")
        if not (sealed / "receiver" / "core_bundle_child.py").is_file():
            raise ValueError("scribe_provider_child_missing")
        output.mkdir(parents=True)
        shutil.copytree(sealed / "receiver", output, dirs_exist_ok=True)
        shutil.copytree(sealed / "identity-source", output / "identity-source")
        for name in (
            "identity-source-manifest.json",
            "receiver-image-manifest.json",
        ):
            shutil.copyfile(sealed / name, output / name)
            (output / name).chmod(0o644)
        child = output / "core_bundle_child.py"
        if not child.is_file():
            raise ValueError("scribe_provider_child_missing")
        return contract


def derive_runtime_digest(
    core_image: str, manifest_out: Path, builder: str | None = None
) -> str:
    """Derive on the real builder path without building or tagging a Core layer."""
    with (
        runtime_builder(builder) as selected_builder,
        tempfile.TemporaryDirectory(prefix="core-scribe-derive-") as temporary,
    ):
        runtime, actual, *_ = prepare_runtime(
            core_image, Path(temporary), selected_builder
        )
        entries = []
        for path in [runtime, *sorted(runtime.rglob("*"))]:
            info = path.lstat()
            entry: dict[str, object] = {
                "path": path.relative_to(runtime).as_posix(),
                "mode": f"{stat.S_IMODE(info.st_mode):04o}",
            }
            if path.is_symlink():
                target = str(path.readlink())
                entry.update(type="symlink", size=len(target.encode()), target=target)
            elif path.is_dir():
                entry.update(type="directory", size=0)
            elif path.is_file():
                entry.update(
                    type="file", size=info.st_size, sha256=digest(path.read_bytes())
                )
            else:
                raise ValueError("scribe_runtime_manifest_entry_rejected")
            entries.append(json.dumps(entry, sort_keys=True, separators=(",", ":")))
        manifest_out.write_text("\n".join(entries) + "\n")
        return actual


def build(
    core_image: str,
    output_image: str | None,
    builder: str | None = None,
    output_oci: Path | None = None,
) -> str:
    with (
        runtime_builder(builder) as selected_builder,
        tempfile.TemporaryDirectory(prefix="core-scribe-build-") as temporary,
    ):
        root = Path(temporary)
        (
            runtime,
            actual,
            core_ref,
            core_context,
            core_revision,
            core_user,
            base,
        ) = prepare_runtime(core_image, root, selected_builder)
        export = (
            ["--output", "type=oci,dest=" + str(output_oci)]
            if output_oci
            else ["--load", "--tag", output_image]
        )
        verify_runtime(runtime, actual)
        provider = root / "provider"
        contract = stage_provider_tree(root / "source", provider)
        runtime_ref = "scribe-runtime@" + SCRIBE_RUNTIME_IMAGE_DIGEST
        layer = root / "layer"
        layer.mkdir()
        shutil.copytree(provider, layer / "provider")
        (layer / "Dockerfile").write_text(
            f"FROM {core_ref}\n"
            f"USER 0:0\n"
            f"COPY --from={runtime_ref} /opt/scribe/runtime /opt/scribe/runtime\n"
            f"COPY --chown=10001:10001 provider /app/provider\n"
            f"RUN mkdir -p /app/provider-config /opt/scribe/encrypted-audio \\\n"
            f" && chown 10001:10001 /app/provider-config /opt/scribe/encrypted-audio \\\n"
            f" && chmod 0700 /app/provider-config /opt/scribe/encrypted-audio\n"
            f"USER {core_user}\n"
            f'LABEL {RUNTIME_DIGEST_LABEL}="{SCRIBE_RUNTIME_IMAGE_DIGEST}" '
            f'{PROVIDER_CONTRACT_LABEL}="{contract}" '
            f'com.cosmaneura.core-source-revision="{core_revision}" '
            f'com.cosmaneura.scribe-source-revision="{SCRIBE_SOURCE_REVISION}"\n'
        )
        command(
            [
                *base,
                "--build-context",
                core_context,
                "--build-context",
                f"{runtime_ref}=oci-layout://{root / 'runtime-oci'}@{SCRIBE_RUNTIME_IMAGE_DIGEST}",
                *export,
                str(layer),
            ]
        )
        return actual


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-image", required=True)
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument("--output-image")
    output.add_argument("--output-oci", type=Path)
    output.add_argument("--derive-runtime-digest", action="store_true")
    parser.add_argument("--manifest-out", type=Path)
    parser.add_argument("--builder")
    args = parser.parse_args()
    if args.derive_runtime_digest != (args.manifest_out is not None):
        parser.error("--derive-runtime-digest requires --manifest-out, exclusively")
    try:
        if not runtime_required(PIN.read_text()):
            return 0
        if args.derive_runtime_digest:
            print(
                derive_runtime_digest(args.core_image, args.manifest_out, args.builder)
            )
        else:
            print(
                build(args.core_image, args.output_image, args.builder, args.output_oci)
            )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        print("scribe_runtime_build_refused")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
