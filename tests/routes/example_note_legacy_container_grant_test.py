"""Spec for the legacy example-note container grant.

A signed-in clinician whose practice access is in force can call
``POST /internal/v1/notes/get-signed-url``. These tests require that the
credential from that call cannot create blobs the server did not name, and
cannot leave an object larger than the 10 MB registration limit in the
example-notes container when registration is never called.

The checks run against Azurite 3.38.0, which verifies the service SAS and
allows Put Blob (BlockBlob_Upload) when the container SAS permission includes
create. The tests fail while that credential is still issued.
"""

from __future__ import annotations

import base64
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from azure.core.exceptions import HttpResponseError, ResourceExistsError
from azure.storage.blob import BlobClient, BlobServiceClient
from fastapi import status
from fastapi.testclient import TestClient

import app.commands.uploads.sas as clinical_uploads
import app.services.example_note_upload as example_note_upload
from app.server import api_app

from app.models.doctor_note_file import DoctorNoteFile

# Obvious placeholder. Azurite decodes it as the account key; it is not a
# deployed credential.
_ACCOUNT_NAME = "exampleuploads"
_ACCOUNT_KEY = base64.b64encode(b"placeholder-example-note-upload-key").decode("ascii")
_CONTAINER_NAME = "example-notes"
_AZURITE_VERSION = "3.38.0"
_AZURITE_PREFIX = Path("/tmp/azurite-3.38.0")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _node_binary() -> str:
    found = shutil.which("node")
    if found:
        return found
    raise RuntimeError("node is required to run Azurite 3.38.0")


def _azurite_script() -> Path:
    script = (
        _AZURITE_PREFIX / "node_modules" / "azurite" / "dist" / "src" / "azurite.js"
    )
    if script.is_file():
        return script
    subprocess.run(
        [
            "npm",
            "install",
            "--prefix",
            str(_AZURITE_PREFIX),
            f"azurite@{_AZURITE_VERSION}",
            "--no-fund",
            "--no-audit",
            "--loglevel=error",
        ],
        check=True,
    )
    if not script.is_file():
        raise RuntimeError(f"azurite {_AZURITE_VERSION} did not install")
    return script


def _wait_until_ready(service: BlobServiceClient) -> None:
    deadline = time.monotonic() + 20
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            service.create_container(_CONTAINER_NAME)
            return
        except ResourceExistsError:
            return
        except Exception as exc:
            last_error = exc
            time.sleep(0.2)
    raise RuntimeError("azurite did not accept a container create") from last_error


@pytest.fixture(scope="module")
def blob_service() -> Iterator[BlobServiceClient]:
    """Local blob service with the SAS rules shipped in Azurite 3.38.0."""

    cert_dir = Path("/tmp/azurite-example-note-grant-cert")
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert = cert_dir / "cert.pem"
    key = cert_dir / "key.pem"
    if not cert.is_file() or not key.is_file():
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "1",
                "-nodes",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
        )

    port = _free_port()
    queue_port = _free_port()
    table_port = _free_port()
    env = os.environ.copy()
    env["AZURITE_ACCOUNTS"] = f"{_ACCOUNT_NAME}:{_ACCOUNT_KEY}"
    log_path = Path("/tmp/azurite-example-note-grant.log")
    log_file = log_path.open("w")
    process = subprocess.Popen(
        [
            _node_binary(),
            str(_azurite_script()),
            "--blobHost",
            "127.0.0.1",
            "--blobPort",
            str(port),
            "--queuePort",
            str(queue_port),
            "--tablePort",
            str(table_port),
            "--cert",
            str(cert),
            "--key",
            str(key),
            "--silent",
            "--disableProductStyleUrl",
            "--skipApiVersionCheck",
            "--disableTelemetry",
            "--inMemoryPersistence",
        ],
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    account_url = f"https://127.0.0.1:{port}/{_ACCOUNT_NAME}"
    service = BlobServiceClient(
        account_url,
        credential=_ACCOUNT_KEY,
        connection_verify=False,
    )
    try:
        try:
            _wait_until_ready(service)
        except Exception:
            log_file.flush()
            detail = log_path.read_text(errors="replace")[-2000:]
            raise RuntimeError(
                "azurite failed to start: " + detail.replace(_ACCOUNT_KEY, "[key]")
            ) from None
        yield service
    finally:
        log_file.close()
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def _point_example_notes_at(
    monkeypatch: pytest.MonkeyPatch, service: BlobServiceClient
) -> None:
    monkeypatch.setattr(
        example_note_upload, "AZURE_UPLOADS_ACCOUNT_NAME", _ACCOUNT_NAME
    )
    monkeypatch.setattr(example_note_upload, "AZURE_UPLOADS_ACCOUNT_KEY", _ACCOUNT_KEY)
    monkeypatch.setattr(
        example_note_upload,
        "AZURE_UPLOADS_ACCOUNT_URL",
        service.url.rstrip("/"),
    )
    monkeypatch.setattr(
        example_note_upload,
        "AZURE_UPLOADS_EXAMPLE_NOTES_CONTAINER_NAME",
        _CONTAINER_NAME,
    )


def _stored_blobs(service: BlobServiceClient) -> list[tuple[str, int]]:
    container = service.get_container_client(_CONTAINER_NAME)
    return sorted((blob.name, blob.size) for blob in container.list_blobs())


def _clear_blobs(service: BlobServiceClient) -> None:
    container = service.get_container_client(_CONTAINER_NAME)
    for blob in container.list_blobs():
        container.delete_blob(blob.name)


def _put_with_grant(grant_url: str, blob_name: str, payload: bytes) -> int | None:
    """Put Blob through the issued SAS. Returns an HTTP status when rejected."""

    split = urlsplit(grant_url)
    segments = [segment for segment in split.path.split("/") if segment]
    # Path-style URL is /{account}/{container}[/{blob}]. The blob name is not
    # part of the container resource the legacy SAS signs.
    base = segments[:2] if len(segments) >= 2 else segments
    blob_path = "/" + "/".join([*base, blob_name])
    blob_url = urlunsplit((split.scheme, split.netloc, blob_path, split.query, ""))
    client = BlobClient.from_blob_url(blob_url, connection_verify=False)
    try:
        client.upload_blob(payload, overwrite=False)
    except HttpResponseError as exc:
        return exc.status_code
    return None


def _legacy_grant(client: TestClient) -> tuple[int, str | None]:
    response = client.post(
        api_app.url_path_for("generate_signed_example_note_upload_url")
    )
    if response.status_code != status.HTTP_200_OK:
        return response.status_code, None
    body = response.json()
    if not isinstance(body, str) or not body:
        return response.status_code, None
    return response.status_code, body


def test_example_note_container_is_the_clinical_upload_account() -> None:
    """Both grants are signed for the uploads account named in configuration."""

    assert (
        example_note_upload.AZURE_UPLOADS_ACCOUNT_NAME
        == clinical_uploads.AZURE_UPLOADS_ACCOUNT_NAME
    )
    assert (
        example_note_upload.AZURE_UPLOADS_ACCOUNT_URL
        == clinical_uploads.AZURE_UPLOADS_ACCOUNT_URL
    )


def test_clinician_without_practice_access_receives_no_legacy_grant(
    blob_service: BlobServiceClient,
    monkeypatch: pytest.MonkeyPatch,
    bare_authenticated_client: TestClient,
) -> None:
    _point_example_notes_at(monkeypatch, blob_service)
    _clear_blobs(blob_service)

    status_code, grant = _legacy_grant(bare_authenticated_client)

    assert status_code == status.HTTP_403_FORBIDDEN
    assert grant is None
    assert _stored_blobs(blob_service) == []


def test_legacy_grant_cannot_store_unregistered_or_oversized_blobs(
    blob_service: BlobServiceClient,
    monkeypatch: pytest.MonkeyPatch,
    authenticated_client: TestClient,
) -> None:
    """The attack path: two container grants, several direct puts, no registration."""

    _point_example_notes_at(monkeypatch, blob_service)
    _clear_blobs(blob_service)
    notes_before = DoctorNoteFile.count()
    oversized = b"x" * (example_note_upload.MAX_EXAMPLE_NOTE_BYTES + 1)
    small = b"unregistered"
    attempted = (
        ("attacker-unregistered-a.bin", oversized),
        ("attacker-unregistered-b.bin", small),
        ("attacker-renewed-grant.bin", oversized),
    )

    first_status, first_grant = _legacy_grant(authenticated_client)
    second_status, second_grant = _legacy_grant(authenticated_client)
    grants = [grant for grant in (first_grant, second_grant) if grant]
    # One grant must not authorize every attempted name. Repeat the puts
    # against each issued grant, including the second ten-minute renewal.
    for grant in grants:
        for blob_name, payload in attempted:
            _put_with_grant(grant, blob_name, payload)

    persisted = _stored_blobs(blob_service)
    assert persisted == [], (
        "legacy example-note grant left unregistered blobs in the shared "
        f"uploads container after direct puts (statuses {first_status}, "
        f"{second_status}; grants issued: {len(grants)}): {persisted}"
    )
    assert DoctorNoteFile.count() == notes_before


def test_server_named_blob_grant_rejects_a_different_blob_name(
    blob_service: BlobServiceClient,
    monkeypatch: pytest.MonkeyPatch,
    authenticated_client: TestClient,
) -> None:
    """The version-2 grant names one blob. A different name must not be stored."""

    _point_example_notes_at(monkeypatch, blob_service)
    _clear_blobs(blob_service)

    response = authenticated_client.post(
        api_app.url_path_for("generate_signed_example_note_upload_url_v2")
    )
    assert response.status_code == status.HTTP_200_OK
    upload_url = response.json()["upload_url"]
    assert isinstance(upload_url, str)

    status_code = _put_with_grant(upload_url, "attacker-other-name.bin", b"nope")

    assert status_code == status.HTTP_403_FORBIDDEN
    assert _stored_blobs(blob_service) == []
