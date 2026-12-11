"""Bounds for the example-note template name.

The template editor accepts a name of at most 160 characters. Example-note
registration must apply that same maximum, reject control characters, and
refuse a registration body above a small fixed size before the name is
buffered. These tests fail while an unbounded name is still accepted.
"""

import json
import unicodedata
from unittest.mock import Mock
from urllib.parse import urlparse

import pytest
from fastapi import status
from fastapi.testclient import TestClient

import app.jobs.extract as extract_job
import app.services.example_note_upload as example_note_upload
from app.jobs.extract import perform as extract_example_note
from app.server import api_app

from app.models.doctor import Doctor
from app.models.doctor_note_file import DoctorNoteFile
from app.models.doctor_note_schema import DoctorNoteSchema

from tests.routes.utils import base_server_url, get_clerk_dev_user

TEMPLATE_NAME_LIMIT = 160
# A legitimate body is the 43-character token, a 160-character name, and the
# JSON object around them (about 250 bytes). 1024 is the small fixed ceiling.
REGISTRATION_BODY_LIMIT = 1024
_TOKEN = "A" * 43
_CONTROL_CHARACTERS = ("\n", "\r", "\t", "\x00", "\x1b", "\x7f")


def _v2_body(note_type: str) -> dict[str, str]:
    return {"registration_token": _TOKEN, "note_type": note_type}


def _mock_registration(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock, Mock]:
    registered = example_note_upload.RegisteredExampleNoteBlob(
        blob_key="pending/AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA.pdf",
        doctor_id="doctor_bound",
        etag='"etag-1"',
        size=17,
        sha256="a" * 64,
        claim_token="B" * 43,
    )
    consume = Mock(return_value=registered)
    validate = Mock(return_value=registered)
    queue = Mock()
    monkeypatch.setattr(
        example_note_upload,
        "consume_validated_example_note_upload",
        consume,
    )
    monkeypatch.setattr(
        example_note_upload,
        "validate_legacy_example_note_upload",
        validate,
    )
    monkeypatch.setattr(
        example_note_upload,
        "serialize_registered_blob",
        Mock(return_value="example-note:v2:encrypted-bound-reference"),
    )
    monkeypatch.setattr(
        example_note_upload,
        "registered_example_note_blob_matches",
        Mock(return_value=False),
    )
    monkeypatch.setattr(
        example_note_upload,
        "complete_example_note_upload",
        Mock(return_value=True),
    )
    monkeypatch.setattr(extract_job, "queue", queue)
    return consume, validate, queue


def _assert_nothing_stored(
    *,
    files_before: int,
    schemas_before: int,
    consume: Mock,
    validate: Mock,
    queue: Mock,
) -> None:
    assert DoctorNoteFile.count() == files_before
    assert DoctorNoteSchema.count() == schemas_before
    consume.assert_not_called()
    validate.assert_not_called()
    queue.assert_not_called()


def test_openapi_caps_example_note_template_name_at_editor_limit() -> None:
    schemas = api_app.openapi()["components"]["schemas"]
    note_type = schemas["ExampleNoteUploadRegistration"]["properties"]["note_type"]
    assert note_type["maxLength"] == TEMPLATE_NAME_LIMIT

    legacy = api_app.openapi()["paths"][api_app.url_path_for("upload_example_note")][
        "post"
    ]
    query_names = {parameter["name"]: parameter for parameter in legacy["parameters"]}
    assert query_names["note_type"]["schema"]["maxLength"] == TEMPLATE_NAME_LIMIT


def test_v2_accepts_template_name_at_editor_limit(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consume, _validate, queue = _mock_registration(monkeypatch)
    name = "S" * TEMPLATE_NAME_LIMIT
    files_before = DoctorNoteFile.count()

    response = authenticated_client.post(
        api_app.url_path_for("upload_example_note_v2"),
        json=_v2_body(name),
    )

    assert response.status_code == status.HTTP_200_OK
    assert DoctorNoteFile.count() == files_before + 1
    stored = DoctorNoteFile.get(note_type=name)
    assert stored is not None
    consume.assert_called_once()
    queue.assert_called_once_with(stored.id)


def test_v2_rejects_template_name_longer_than_editor_limit(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consume, validate, queue = _mock_registration(monkeypatch)
    files_before = DoctorNoteFile.count()
    schemas_before = DoctorNoteSchema.count()

    response = authenticated_client.post(
        api_app.url_path_for("upload_example_note_v2"),
        json=_v2_body("S" * (TEMPLATE_NAME_LIMIT + 1)),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    _assert_nothing_stored(
        files_before=files_before,
        schemas_before=schemas_before,
        consume=consume,
        validate=validate,
        queue=queue,
    )


def test_legacy_rejects_template_name_longer_than_editor_limit(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consume, validate, queue = _mock_registration(monkeypatch)
    files_before = DoctorNoteFile.count()
    schemas_before = DoctorNoteSchema.count()

    response = authenticated_client.post(
        api_app.url_path_for("upload_example_note"),
        params={
            "file_name": "user_legacy_1234567890_note.pdf",
            "note_type": "S" * (TEMPLATE_NAME_LIMIT + 1),
        },
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    _assert_nothing_stored(
        files_before=files_before,
        schemas_before=schemas_before,
        consume=consume,
        validate=validate,
        queue=queue,
    )


@pytest.mark.parametrize("control", _CONTROL_CHARACTERS)
def test_v2_rejects_control_characters_in_template_name(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    control: str,
) -> None:
    assert unicodedata.category(control) == "Cc"
    consume, validate, queue = _mock_registration(monkeypatch)
    files_before = DoctorNoteFile.count()
    schemas_before = DoctorNoteSchema.count()

    response = authenticated_client.post(
        api_app.url_path_for("upload_example_note_v2"),
        json=_v2_body(f"SOAP{control}Note"),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    _assert_nothing_stored(
        files_before=files_before,
        schemas_before=schemas_before,
        consume=consume,
        validate=validate,
        queue=queue,
    )


@pytest.mark.parametrize("control", ("\n", "\r", "\t", "\x1b", "\x7f"))
def test_legacy_rejects_control_characters_in_template_name(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    control: str,
) -> None:
    consume, validate, queue = _mock_registration(monkeypatch)
    files_before = DoctorNoteFile.count()
    schemas_before = DoctorNoteSchema.count()

    response = authenticated_client.post(
        api_app.url_path_for("upload_example_note"),
        params={
            "file_name": "user_legacy_1234567890_note.pdf",
            "note_type": f"SOAP{control}Note",
        },
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    _assert_nothing_stored(
        files_before=files_before,
        schemas_before=schemas_before,
        consume=consume,
        validate=validate,
        queue=queue,
    )


async def _post_raw(
    path: str,
    *,
    body: bytes,
    headers: list[tuple[bytes, bytes]],
    chunk_size: int,
    query: bytes,
    delivered: list[int],
) -> int:
    """POST through the real ASGI app, counting bytes it actually reads.

    The body is offered in ``chunk_size`` pieces. A check that still buffers
    the whole body, including one that looks at Content-Length and then reads
    the stream, pushes ``delivered`` past the registration ceiling.
    """

    status_code = 500
    chunks = [
        body[index : index + chunk_size] for index in range(0, len(body), chunk_size)
    ]
    if not chunks:
        chunks = [b""]
    index = 0

    async def receive():
        nonlocal index
        if index >= len(chunks):
            return {"type": "http.disconnect"}
        piece = chunks[index]
        index += 1
        delivered[0] += len(piece)
        return {
            "type": "http.request",
            "body": piece,
            "more_body": index < len(chunks),
        }

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]

    host = urlparse(base_server_url()).netloc
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": [(b"host", host.encode()), *headers],
        "client": ("127.0.0.1", 1234),
        "server": (host, 443),
    }
    await api_app(scope, receive, send)
    return status_code


def _megabyte_registration_body() -> bytes:
    payload = _v2_body("M" * (2 * 1024 * 1024))
    encoded = json.dumps(payload).encode()
    assert len(encoded) > REGISTRATION_BODY_LIMIT
    return encoded


@pytest.mark.asyncio
@pytest.mark.parametrize("path_name", ["upload_example_note_v2", "upload_example_note"])
async def test_registration_refuses_oversized_body_before_buffering_it(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path_name: str,
) -> None:
    """Both registration routes share the unbounded-name input.

    ``authenticated_client`` keeps the app lifespan and auth overrides active.
    The body is delivered in small chunks so a fix that reads the stream after
    a Content-Length check still fails.
    """

    consume, validate, queue = _mock_registration(monkeypatch)
    files_before = DoctorNoteFile.count()
    schemas_before = DoctorNoteSchema.count()
    body = _megabyte_registration_body()
    path = api_app.url_path_for(path_name)
    query = b""
    if path_name == "upload_example_note":
        query = b"file_name=user_legacy_1234567890_note.pdf&note_type=SOAP"
    delivered = [0]
    status_code = await _post_raw(
        path,
        body=body,
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"x-cosmaneura-view-as-binding", b"inactive"),
        ],
        chunk_size=256,
        query=query,
        delivered=delivered,
    )

    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert delivered[0] <= REGISTRATION_BODY_LIMIT
    _assert_nothing_stored(
        files_before=files_before,
        schemas_before=schemas_before,
        consume=consume,
        validate=validate,
        queue=queue,
    )


@pytest.mark.asyncio
async def test_v2_understated_content_length_is_not_fully_buffered(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consume, validate, queue = _mock_registration(monkeypatch)
    files_before = DoctorNoteFile.count()
    schemas_before = DoctorNoteSchema.count()
    body = _megabyte_registration_body()
    delivered = [0]

    status_code = await _post_raw(
        api_app.url_path_for("upload_example_note_v2"),
        body=body,
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", b"200"),
            (b"x-cosmaneura-view-as-binding", b"inactive"),
        ],
        chunk_size=256,
        query=b"",
        delivered=delivered,
    )

    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert delivered[0] <= REGISTRATION_BODY_LIMIT
    _assert_nothing_stored(
        files_before=files_before,
        schemas_before=schemas_before,
        consume=consume,
        validate=validate,
        queue=queue,
    )


@pytest.mark.asyncio
async def test_v2_chunked_body_without_content_length_is_not_fully_buffered(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consume, validate, queue = _mock_registration(monkeypatch)
    files_before = DoctorNoteFile.count()
    schemas_before = DoctorNoteSchema.count()
    body = _megabyte_registration_body()
    delivered = [0]

    status_code = await _post_raw(
        api_app.url_path_for("upload_example_note_v2"),
        body=body,
        headers=[
            (b"content-type", b"application/json"),
            (b"x-cosmaneura-view-as-binding", b"inactive"),
        ],
        chunk_size=256,
        query=b"",
        delivered=delivered,
    )

    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert delivered[0] <= REGISTRATION_BODY_LIMIT
    _assert_nothing_stored(
        files_before=files_before,
        schemas_before=schemas_before,
        consume=consume,
        validate=validate,
        queue=queue,
    )


def _dev_doctor() -> Doctor:
    _email, _password, user = get_clerk_dev_user()
    doctor = Doctor.get(clerk_id=user.id)
    assert doctor is not None
    return doctor


def test_extraction_does_not_copy_overlong_template_name_onto_schema(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = _dev_doctor()
    note_type = "E" * (TEMPLATE_NAME_LIMIT + 1)
    note_file = DoctorNoteFile(
        doctor_id=doctor.id,
        azure_file_name="example-note:v2:synthetic-overlong-name",
        note_type=note_type,
    ).save()
    monkeypatch.setattr(extract_job, "doctor_access_in_force", lambda _doctor: True)
    monkeypatch.setattr(extract_job, "download_note", lambda _note: ["synthetic-page"])
    monkeypatch.setattr(
        extract_job, "extract_note_fields", lambda _pages: ["Subjective"]
    )
    monkeypatch.setattr(
        extract_job,
        "explain_note_fields",
        lambda _fields: {"Subjective": "One sentence."},
    )
    monkeypatch.setattr(
        extract_job,
        "extract_note_content",
        lambda _pages, _fields: {"Subjective": "Synthetic visit reason."},
    )
    schemas_before = DoctorNoteSchema.count()

    extract_example_note(note_file.id)

    assert DoctorNoteSchema.count() == schemas_before
    assert DoctorNoteSchema.get(note_type=note_type) is None


def test_extraction_still_copies_template_name_at_editor_limit(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor = _dev_doctor()
    note_type = "E" * TEMPLATE_NAME_LIMIT
    note_file = DoctorNoteFile(
        doctor_id=doctor.id,
        azure_file_name="example-note:v2:synthetic-bounded-name",
        note_type=note_type,
    ).save()
    monkeypatch.setattr(extract_job, "doctor_access_in_force", lambda _doctor: True)
    monkeypatch.setattr(extract_job, "download_note", lambda _note: ["synthetic-page"])
    monkeypatch.setattr(
        extract_job, "extract_note_fields", lambda _pages: ["Subjective"]
    )
    monkeypatch.setattr(
        extract_job,
        "explain_note_fields",
        lambda _fields: {"Subjective": "One sentence."},
    )
    monkeypatch.setattr(
        extract_job,
        "extract_note_content",
        lambda _pages, _fields: {"Subjective": "Synthetic visit reason."},
    )

    extract_example_note(note_file.id)

    schema = DoctorNoteSchema.get(doctor_id=doctor.id, note_type=note_type)
    assert schema is not None
    assert schema.note_type == note_type


def test_settings_does_not_load_overlong_template_name(
    authenticated_client: TestClient,
) -> None:
    doctor = _dev_doctor()
    note_type = "G" * (TEMPLATE_NAME_LIMIT + 1)
    DoctorNoteSchema(
        doctor_id=doctor.id,
        note_type=note_type,
        fields={"Subjective": "One sentence."},
    ).save()

    response = authenticated_client.get(api_app.url_path_for("settings_data"))

    assert response.status_code == status.HTTP_200_OK
    assert note_type not in response.text
    listed = response.json()["notes_schema"]
    assert all(len(schema["note_type"]) <= TEMPLATE_NAME_LIMIT for schema in listed)


def test_registration_does_not_load_stored_overlong_name_before_refusing(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A length check after the handler lists every example-note file is too late."""

    doctor = _dev_doctor()
    stored_name = "Q" * (TEMPLATE_NAME_LIMIT + 50)
    DoctorNoteFile(
        doctor_id=doctor.id,
        azure_file_name="example-note:v2:already-stored-overlong-name",
        note_type=stored_name,
    ).save()
    loaded: list[str] = []
    original_where = DoctorNoteFile.where

    def _spy_where(*args, **kwargs):
        query = original_where(*args, **kwargs)
        original_all = query.all

        def _all():
            rows = original_all()
            loaded.extend(
                row.note_type for row in rows if isinstance(row, DoctorNoteFile)
            )
            return rows

        query.all = _all
        return query

    monkeypatch.setattr(DoctorNoteFile, "where", _spy_where)
    consume, validate, queue = _mock_registration(monkeypatch)

    response = authenticated_client.post(
        api_app.url_path_for("upload_example_note_v2"),
        json=_v2_body("S" * (TEMPLATE_NAME_LIMIT + 1)),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert stored_name not in loaded
    consume.assert_not_called()
    validate.assert_not_called()
    queue.assert_not_called()
