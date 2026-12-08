"""Reviewed immutable inputs for the unpublished, locally rebuilt runtime OCI."""

SCRIBE_SOURCE_REPOSITORY = "https://github.com/CosmaNeura/cosmaneura-scribe.git"
SCRIBE_SOURCE_REVISION = "45e979fd680ed7b9aa5e3a5a4f6f7e72ff27618f"
# Reviewed git bundle of SCRIBE_SOURCE_REVISION. CI fetches this pin locally so
# the required scribe-runtime-real-build check stays green once the upstream
# repository is private, without a new secret or cross-repo token.
SCRIBE_SOURCE_VENDOR = (
    "vendor/cosmaneura-scribe/45e979fd680ed7b9aa5e3a5a4f6f7e72ff27618f.bundle"
)
SCRIBE_SOURCE_VENDOR_SHA256 = (
    "2b2d9357e33172872d2ec513cbb3075e3a241b58b6fc994b9cfb2c943c7d7441"
)
# Canonical OCI manifest of the fresh runtime, not a tag or Core image ID.
SCRIBE_RUNTIME_IMAGE_DIGEST = (
    "sha256:42c62756b5a4a62eda41400a8dcd4181499504b33887928d4dd2950cda9ecffc"
)
UV_BUILDER_IMAGE = "ghcr.io/astral-sh/uv@sha256:8f1995ceab97517a621cbdd9c795bba9e8119cf6c472e2b9983bc7a70ac5e3e0"
DOCKERFILE_FRONTEND = "docker/dockerfile:1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e"
RUNTIME_DIGEST_LABEL = "com.cosmaneura.scribe-runtime-image-digest"
PROVIDER_CONTRACT_LABEL = "com.cosmaneura.scribe-provider-contract-sha256"

# Sealed receiver layered beside the runtime when production api_enabled is true.
# John-approved new seal (draft): public Scribe pin + CI identity fixture.
# Must match infra/production_live_settings.tf receiver_contract_sha256.
SCRIBE_PROVIDER_CONTRACT_SHA256 = (
    "01833b9d45cb5c75ae5070d9dd2cbd593cf39eba70f8fc45d6dcd076073d709b"
)
SCRIBE_QUALIFIED_IDENTITY_FIXTURE_URL = (
    "https://github.com/CosmaNeura/cosmaneura-scribe/releases/download/"
    "ci-fixture-qualified-native-identity-v1/qualified-native-identity-v1.zip"
)
SCRIBE_QUALIFIED_IDENTITY_FIXTURE_SHA256 = (
    "09b0533f42506651c78ba247a3ffc8472ca07f67a814b566d1e4a377295a59df"
)
SCRIBE_RECEIVER_UV_BUILDER_IMAGE = (
    "ghcr.io/astral-sh/uv:0.11.32-python3.12-trixie-slim@"
    "sha256:519357e414a4240af8b3ac657466c20f9d6041b5a3ce999d96fa9d576ef7fd29"
)
SCRIBE_RECEIVER_PYTHON_RUNTIME_IMAGE = (
    "docker.io/library/python:3.12-slim-trixie@"
    "sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
)

BUILDKIT_IMAGE = "moby/buildkit:v0.35.0@sha256:aa632b921ef07411d2cb77292cd34213d4f7b384001d6fceef1e1f25bf9752bb"
