"""Clinical upload grants must not be able to fill the shared uploads account.

Visit and lab issuance check the file size a clinician declares, then hand
back a create-only service SAS. These tests put a body through that credential.
The storage stand-in commits a Put Blob only when the signature produced by
azure-storage-blob 12.25.1 authorizes it: the string-to-sign is the one built
in ``_BlobSharedAccessHelper.add_resource_signature``, and Put Blob of a new
block blob is allowed by create permission up to 5,000 MiB. That signed
material does not include Content-Length.

A declared-size write must still succeed. A larger write must not be stored.
Registration that rejects the object must delete that object and no other.
An unused object must be gone once its registration record expires. One
clinician may hold at most ``MAX_OUTSTANDING_GRANTS_PER_CLINICIAN`` unregistered
grants.

Not covered here, and the same class of unsized create grant:

- ``app.services.example_note_upload.issue_example_note_upload``
- ``app.services.example_note_upload.issue_legacy_example_note_upload_url``

Example-note validation deliberately leaves a rejected PDF in place. The
legacy grant is container-scoped, so the client chooses the blob name.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.storage.blob._shared_access_signature import _BlobSharedAccessHelper
from fastapi.testclient import TestClient

import app.commands.uploads.sas as uploads
import app.services.reference_labs_gate as reference_labs_gate
from app.routes.dependencies.doctor import inject_doctor_record
from app.routes.dependencies.practice_gate import (
    EXEMPT_ROUTE_NAMES,
    require_practice_in_force,
)
from app.routes.dependencies.view_as import apply_view_as
from app.routes.internal import (
    ClinicalUploadGrantRequest,
    authenticate_clerk_request_middleware,
    generate_signed_lab_upload_url,
    generate_signed_visit_recording_upload_url,
)
from app.server import api_app

from activemodel.session_manager import aglobal_session

# Put Blob maximum for service versions 2019-12-12 and later, which includes
# the 2025-05-05 version this SDK signs. Create permission on that version
# allows this single-shot write and does not allow Put Block.
PUT_BLOB_MAX_BYTES = 5000 * 1024 * 1024

# One clinician's unregistered visit and lab grants, counted together.
MAX_OUTSTANDING_GRANTS_PER_CLINICIAN = 16

_ACCOUNT_NAME = "placeholderaccount"
_ACCOUNT_KEY = base64.b64encode(b"placeholder-not-a-secret").decode("ascii")
_CONTAINER = "uploads"
_BLOB_ORIGIN = "https://uploads.test.invalid"
_ISSUER = "https://issuer.invalid"
_REAL_GENERATE_BLOB_SAS = uploads.generate_blob_sas


@dataclass
class StoredBlob:
    body: bytes
    size: int
    content_type: str
    etag: str


@dataclass(frozen=True)
class PutResult:
    status_code: int
    committed: bool


class _Clock:
    def __init__(self) -> None:
        self.moment = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    def now(self, tz: timezone | None = None) -> datetime:
        if tz is None:
            return self.moment
        return self.moment.astimezone(tz)


class _Redis:
    """In-process Redis. Expired keys disappear on read, as they do in Redis."""

    def __init__(self, now: Callable[[], datetime]) -> None:
        self._now = now
        self.values: dict[str, str] = {}
        self.expirations: dict[str, datetime | None] = {}

    def _live(self, key: str) -> bool:
        if key not in self.values:
            return False
        deadline = self.expirations.get(key)
        if deadline is not None and self._now() >= deadline:
            self.values.pop(key, None)
            self.expirations.pop(key, None)
            return False
        return True

    def set(
        self, key: str, value: str, nx: bool = False, ex: int | None = None
    ) -> bool:
        if nx and self._live(key):
            return False
        self.values[key] = value
        self.expirations[key] = (
            None if ex is None else self._now() + timedelta(seconds=ex)
        )
        return True

    def get(self, key: str) -> bytes | None:
        if not self._live(key):
            return None
        return self.values[key].encode("utf-8")

    def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.values:
                removed += 1
            self.values.pop(key, None)
            self.expirations.pop(key, None)
        return removed

    def scan_iter(self, match: str | None = None):
        prefix = ""
        suffix = ""
        if match:
            if match.startswith("*") and match.endswith("*"):
                prefix = ""
                suffix = ""
            elif match.endswith("*"):
                prefix = match[:-1]
            elif match.startswith("*"):
                suffix = match[1:]
        for key in list(self.values):
            if not self._live(key):
                continue
            if prefix and not key.startswith(prefix):
                continue
            if suffix and not key.endswith(suffix):
                continue
            yield key

    def eval(self, script: str, key_count: int, *args: str) -> int:
        if script == uploads._ATOMIC_ACQUIRE_MATCHING_CLAIM:
            assert key_count == 2
            intent_key, claim_key, expected_intent, claim, claim_ttl = args
            if (
                not self._live(intent_key)
                or self.values.get(intent_key) != expected_intent
                or self._live(claim_key)
            ):
                return 0
            self.values[claim_key] = claim
            claim_deadline = self._now() + timedelta(seconds=int(claim_ttl))
            self.expirations[claim_key] = claim_deadline
            intent_deadline = self.expirations.get(intent_key)
            if intent_deadline is not None and intent_deadline < claim_deadline:
                self.expirations[intent_key] = claim_deadline
            return 1

        if script == uploads._ATOMIC_COMPLETE_MATCHING_CLAIM:
            assert key_count == 2
            intent_key, claim_key, expected_intent, expected_claim = args
            if (
                not self._live(intent_key)
                or not self._live(claim_key)
                or self.values.get(intent_key) != expected_intent
                or self.values.get(claim_key) != expected_claim
            ):
                return 0
            self.delete(intent_key, claim_key)
            return 1

        assert key_count == 1
        key, expected = args
        if not self._live(key) or self.values.get(key) != expected:
            return 0
        self.delete(key)
        return 1


class _Store:
    def __init__(self) -> None:
        self.objects: dict[str, StoredBlob] = {}
        self.writes: list[tuple[str, int]] = []
        self.deletes: list[str] = []

    def save(
        self, key: str, body: bytes, content_type: str, *, size: int | None = None
    ) -> None:
        reported = len(body) if size is None else size
        self.writes.append((key, reported))
        self.objects[key] = StoredBlob(
            body=body,
            size=reported,
            content_type=content_type,
            etag='"etag-v1"',
        )

    def plant(
        self,
        key: str,
        *,
        size: int,
        content_type: str,
        body: bytes | None = None,
    ) -> None:
        self.objects[key] = StoredBlob(
            body=b"" if body is None else body,
            size=size,
            content_type=content_type,
            etag='"etag-v1"',
        )


class _Blob:
    def __init__(self, store: _Store, key: str, url: str) -> None:
        self._store = store
        self._key = key
        self.url = url

    def get_blob_properties(self, **_kwargs: object) -> SimpleNamespace:
        blob = self._store.objects.get(self._key)
        if blob is None:
            raise ResourceNotFoundError()
        return SimpleNamespace(
            etag=blob.etag,
            size=blob.size,
            content_settings=SimpleNamespace(content_type=blob.content_type),
        )

    def delete_blob(self, **_kwargs: object) -> None:
        self._store.objects.pop(self._key, None)
        self._store.deletes.append(self._key)

    def upload_blob(self, data: object, **kwargs: object) -> None:
        if self._key in self._store.objects and not kwargs.get("overwrite"):
            raise ResourceExistsError()
        if isinstance(data, bytes):
            raw = data
        elif isinstance(data, str):
            raw = data.encode("utf-8")
        elif hasattr(data, "read"):
            raw = data.read()  # type: ignore[union-attr]
            if isinstance(raw, str):
                raw = raw.encode("utf-8")
        else:
            raw = bytes(data)  # type: ignore[arg-type]
        settings = kwargs.get("content_settings")
        content_type = getattr(settings, "content_type", None) or kwargs.get(
            "content_type"
        )
        self._store.save(
            self._key,
            raw,
            content_type
            if isinstance(content_type, str)
            else "application/octet-stream",
        )


class _Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = _Clock()
        self.redis = _Redis(lambda: self.clock.moment)
        self.store = _Store()
        self.sas_mints = 0
        self.doctor_id = "doctor_owner"
        self.clerk_id = "user_owner"
        monkeypatch.setattr(uploads, "AZURE_UPLOADS_ACCOUNT_NAME", _ACCOUNT_NAME)
        monkeypatch.setattr(uploads, "AZURE_UPLOADS_ACCOUNT_KEY", _ACCOUNT_KEY)
        monkeypatch.setattr(uploads, "AZURE_UPLOADS_ACCOUNT_URL", _BLOB_ORIGIN)
        monkeypatch.setattr(uploads, "AZURE_UPLOADS_CONTAINER_NAME", _CONTAINER)
        monkeypatch.setattr(uploads, "get_redis", lambda: self.redis)
        monkeypatch.setattr(uploads, "datetime", self.clock)
        monkeypatch.setattr(uploads, "_blob_client", self._blob_client)
        monkeypatch.setattr(uploads, "generate_blob_sas", self._generate_blob_sas)
        monkeypatch.setattr(reference_labs_gate, "REFERENCE_LABS_ENABLED", True)
        monkeypatch.setattr(
            reference_labs_gate,
            "reference_labs_enabled_for",
            lambda _email: True,
        )

    def _generate_blob_sas(self, **kwargs: Any) -> str:
        self.sas_mints += 1
        return _REAL_GENERATE_BLOB_SAS(**kwargs)

    def _blob_client(self, blob_key: str) -> _Blob:
        return _Blob(
            self.store,
            blob_key,
            f"{_BLOB_ORIGIN}/{_CONTAINER}/{blob_key}",
        )

    def advance(self, seconds: int) -> None:
        self.clock.moment += timedelta(seconds=seconds)

    def issue(
        self,
        *,
        upload_type: uploads.UploadType = uploads.UploadType.VISIT,
        file_name: str = "session.mp3",
        file_size: int = 128,
        doctor_id: str | None = None,
        clerk_id: str | None = None,
        via_route: bool = False,
    ) -> Any:
        doctor = doctor_id or self.doctor_id
        clerk = clerk_id or self.clerk_id
        if not via_route:
            return uploads.issue_upload(
                upload_type=upload_type,
                doctor_id=doctor,
                clerk_issuer=_ISSUER,
                clerk_id=clerk,
                file_name=file_name,
                file_size=file_size,
            )
        request = SimpleNamespace(
            state=SimpleNamespace(
                doctor=SimpleNamespace(
                    id=doctor, clerk_id=clerk, email="c@example.invalid"
                ),
                auth_state=SimpleNamespace(payload={"iss": _ISSUER, "sub": clerk}),
            )
        )
        payload = ClinicalUploadGrantRequest(file_name=file_name, file_size=file_size)
        if upload_type is uploads.UploadType.VISIT:
            return generate_signed_visit_recording_upload_url(request, payload)
        return generate_signed_lab_upload_url(request, payload)

    def _blob_name(self, upload_url: str) -> tuple[str, str, dict[str, str]]:
        parsed = urlsplit(upload_url)
        path = unquote(parsed.path).lstrip("/")
        container, _, blob_name = path.partition("/")
        query = {
            key: values[-1]
            for key, values in parse_qs(parsed.query, keep_blank_values=True).items()
        }
        return container, blob_name, query

    def _signature_matches(
        self, container: str, blob_name: str, query: dict[str, str]
    ) -> bool:
        provided = query.get("sig")
        if not provided or not container or not blob_name:
            return False
        helper = _BlobSharedAccessHelper()
        for key, value in query.items():
            if key == "sig":
                continue
            helper.query_dict[key] = value
        helper.add_resource_signature(
            _ACCOUNT_NAME,
            _ACCOUNT_KEY,
            f"{container}/{blob_name}",
        )
        return helper.query_dict.get("sig") == provided

    def sas_authorizes_put(self, upload_url: str, content_length: int) -> bool:
        """Return whether a new block-blob Put Blob of this length is authorized.

        Create permission authorizes Put Blob of a blob that does not exist.
        The signed fields do not include the request body length. The service
        maximum for one Put Blob on the signed API version is 5,000 MiB.
        """

        if content_length <= 0 or content_length > PUT_BLOB_MAX_BYTES:
            return False
        parsed = urlsplit(upload_url)
        if parsed.scheme != "https":
            return False
        container, blob_name, query = self._blob_name(upload_url)
        if query.get("spr") not in {None, "https"}:
            return False
        if query.get("sr") != "b":
            return False
        if "c" not in (query.get("sp") or ""):
            return False
        if not self._signature_matches(container, blob_name, query):
            return False
        expiry = datetime.strptime(query["se"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
        start = datetime.strptime(query["st"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
        current = self.clock.moment
        if current < start or current > expiry:
            return False
        if blob_name in self.store.objects:
            return False
        return True

    def put(self, upload_url: str, body: bytes, content_type: str) -> PutResult:
        writes_before = len(self.store.writes)
        container, blob_name, _query = self._blob_name(upload_url)
        if self.sas_authorizes_put(upload_url, len(body)):
            self.store.save(blob_name, body, content_type)
            return PutResult(201, True)

        status_code = self._put_via_application(upload_url, body, content_type)
        new_writes = self.store.writes[writes_before:]
        committed = (
            any(
                key == blob_name and length == len(body) and container == _CONTAINER
                for key, length in new_writes
            )
            and blob_name in self.store.objects
            and self.store.objects[blob_name].size == len(body)
        )
        return PutResult(status_code, committed)

    def _put_via_application(
        self, upload_url: str, body: bytes, content_type: str
    ) -> int:
        parsed = urlsplit(upload_url)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        doctor = SimpleNamespace(
            id=self.doctor_id,
            clerk_id=self.clerk_id,
            email="c@example.invalid",
        )

        def _auth(request: object) -> None:
            request.state.auth_state = SimpleNamespace(  # type: ignore[attr-defined]
                payload={"iss": _ISSUER, "sub": self.clerk_id}
            )

        def _inject(request: object) -> None:
            request.state.doctor = doctor  # type: ignore[attr-defined]

        def _noop(_request: object) -> None:
            return None

        overrides = {
            authenticate_clerk_request_middleware: _auth,
            aglobal_session: _noop,
            inject_doctor_record: _inject,
            apply_view_as: _noop,
            require_practice_in_force: _noop,
        }
        previous = {key: api_app.dependency_overrides.get(key) for key in overrides}
        api_app.dependency_overrides.update(overrides)
        try:
            response = TestClient(api_app).put(
                target,
                content=body,
                headers={
                    "content-type": content_type,
                    "x-ms-blob-type": "BlockBlob",
                },
            )
            return response.status_code
        finally:
            for key, old in previous.items():
                if old is None:
                    api_app.dependency_overrides.pop(key, None)
                else:
                    api_app.dependency_overrides[key] = old


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> _Harness:
    return _Harness(monkeypatch)


def _reap_expired() -> None:
    reaper = getattr(uploads, "reap_expired_clinical_uploads", None)
    assert callable(reaper), (
        "an unused clinical upload must be deleted when its registration record expires"
    )
    reaper()


def test_upload_grant_routes_are_practice_gated() -> None:
    assert "generate_signed_visit_recording_upload_url" not in EXEMPT_ROUTE_NAMES
    assert "generate_signed_lab_upload_url" not in EXEMPT_ROUTE_NAMES


@pytest.mark.parametrize(
    ("upload_type", "file_name", "via_route"),
    [
        (uploads.UploadType.VISIT, "session.mp3", False),
        (uploads.UploadType.VISIT, "session.mp3", True),
        (uploads.UploadType.LAB, "panel.pdf", False),
        (uploads.UploadType.LAB, "panel.pdf", True),
    ],
)
def test_grant_rejects_a_body_larger_than_declared(
    harness: _Harness,
    upload_type: uploads.UploadType,
    file_name: str,
    via_route: bool,
) -> None:
    declared = 128
    grant = harness.issue(
        upload_type=upload_type,
        file_name=file_name,
        file_size=declared,
        via_route=via_route,
    )
    body = b"x" * (declared + 4096)
    writes_before = len(harness.store.writes)

    result = harness.put(grant.upload_url, body, grant.content_type)

    assert result.committed is False
    assert harness.store.writes[writes_before:] == []
    assert harness.store.objects == {}


def test_visit_grant_rejects_a_put_over_the_visit_maximum(harness: _Harness) -> None:
    grant = harness.issue(file_size=128)
    length = uploads.MAX_VISIT_UPLOAD_BYTES + 1

    assert length < PUT_BLOB_MAX_BYTES
    assert harness.sas_authorizes_put(grant.upload_url, length) is False


def test_lab_grant_does_not_store_a_body_over_the_lab_maximum(
    harness: _Harness,
) -> None:
    declared = 1024
    grant = harness.issue(
        upload_type=uploads.UploadType.LAB,
        file_name="panel.pdf",
        file_size=declared,
    )
    body = b"p" * (uploads.MAX_LAB_UPLOAD_BYTES + 1)

    result = harness.put(grant.upload_url, body, grant.content_type)

    assert result.committed is False
    assert harness.store.objects == {}


def test_exact_declared_body_is_stored_and_registered(harness: _Harness) -> None:
    declared = 128
    grant = harness.issue(file_size=declared)
    body = b"a" * declared

    result = harness.put(grant.upload_url, body, grant.content_type)

    assert result.committed is True
    registered = uploads.consume_upload(
        grant.registration_token,
        upload_type=uploads.UploadType.VISIT,
        doctor_id=harness.doctor_id,
        clerk_issuer=_ISSUER,
        clerk_id=harness.clerk_id,
    )
    assert registered.size == declared
    assert harness.store.objects[registered.blob_key].size == declared


def test_create_grant_cannot_write_a_different_blob(harness: _Harness) -> None:
    grant = harness.issue(file_size=128)
    parsed = urlsplit(grant.upload_url)
    other = parsed._replace(path=f"/{_CONTAINER}/visit_other_blob.mp3")
    result = harness.put(other.geturl(), b"a" * 128, grant.content_type)

    assert result.committed is False
    assert harness.store.objects == {}


def test_create_grant_does_not_overwrite(harness: _Harness) -> None:
    declared = 64
    grant = harness.issue(file_size=declared)
    first = harness.put(grant.upload_url, b"a" * declared, grant.content_type)
    _container, blob_name, _query = harness._blob_name(grant.upload_url)

    second = harness.put(grant.upload_url, b"b" * declared, grant.content_type)

    assert first.committed is True
    assert second.committed is False
    assert harness.store.objects[blob_name].body == b"a" * declared


@pytest.mark.parametrize(
    ("upload_type", "file_name", "declared", "reported_size", "expected_status"),
    [
        (uploads.UploadType.VISIT, "session.mp3", 128, 256, 415),
        (
            uploads.UploadType.VISIT,
            "session.mp3",
            128,
            uploads.MAX_VISIT_UPLOAD_BYTES + 1,
            413,
        ),
        (uploads.UploadType.LAB, "panel.pdf", 128, 256, 415),
        (
            uploads.UploadType.LAB,
            "panel.pdf",
            128,
            uploads.MAX_LAB_UPLOAD_BYTES + 1,
            413,
        ),
    ],
)
def test_rejected_registration_deletes_only_the_granted_blob(
    harness: _Harness,
    upload_type: uploads.UploadType,
    file_name: str,
    declared: int,
    reported_size: int,
    expected_status: int,
) -> None:
    grant = harness.issue(
        upload_type=upload_type,
        file_name=file_name,
        file_size=declared,
    )
    _container, blob_name, _query = harness._blob_name(grant.upload_url)
    harness.store.plant(
        blob_name,
        size=reported_size,
        content_type=grant.content_type,
    )
    other = "visit_unrelated_object.mp3"
    harness.store.plant(other, size=4, content_type="audio/mpeg", body=b"keep")

    with pytest.raises(uploads.ClinicalUploadValidationError) as exc:
        uploads.consume_upload(
            grant.registration_token,
            upload_type=upload_type,
            doctor_id=harness.doctor_id,
            clerk_issuer=_ISSUER,
            clerk_id=harness.clerk_id,
        )

    assert exc.value.status_code == expected_status
    assert blob_name not in harness.store.objects
    assert harness.store.objects[other].body == b"keep"


def test_unused_grant_is_deleted_when_the_registration_record_expires(
    harness: _Harness,
) -> None:
    declared = 128
    grant = harness.issue(file_size=declared)
    stored = harness.put(grant.upload_url, b"a" * declared, grant.content_type)
    _container, blob_name, _query = harness._blob_name(grant.upload_url)
    other = "visit_unrelated_object.mp3"
    harness.store.plant(other, size=4, content_type="audio/mpeg", body=b"keep")
    assert stored.committed is True
    assert blob_name in harness.store.objects

    harness.advance(uploads._registration_ttl_seconds(declared) + 1)
    assert blob_name in harness.store.objects

    _reap_expired()

    assert blob_name not in harness.store.objects
    assert harness.store.objects[other].body == b"keep"


def test_clinician_cannot_hold_unbounded_outstanding_grants(harness: _Harness) -> None:
    grants = [
        harness.issue(file_size=128, file_name="session.mp3")
        for _ in range(MAX_OUTSTANDING_GRANTS_PER_CLINICIAN)
    ]
    minted = harness.sas_mints
    values_before = dict(harness.redis.values)

    with pytest.raises(uploads.ClinicalUploadValidationError) as blocked:
        harness.issue(
            upload_type=uploads.UploadType.LAB,
            file_name="panel.pdf",
            file_size=128,
        )

    assert blocked.value.status_code == 429
    assert harness.sas_mints == minted
    assert harness.redis.values == values_before

    other = harness.issue(
        doctor_id="doctor_other",
        clerk_id="user_other",
        file_size=128,
    )
    assert other.upload_url

    first = grants[0]
    _container, blob_name, _query = harness._blob_name(first.upload_url)
    harness.store.plant(
        blob_name, size=128, content_type=first.content_type, body=b"a" * 128
    )
    registered = uploads.consume_upload(
        first.registration_token,
        upload_type=uploads.UploadType.VISIT,
        doctor_id=harness.doctor_id,
        clerk_issuer=_ISSUER,
        clerk_id=harness.clerk_id,
    )
    assert (
        uploads.complete_upload(first.registration_token, registered.claim_token)
        is True
    )

    replacement = harness.issue(file_size=128)
    assert replacement.registration_token != first.registration_token
