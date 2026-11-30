"""Spec for bounded lab-PDF rasterization.

These tests exercise the signed-in upload-complete path into
``app.jobs.extract_labs``. They fail while that job rasterizes an uploaded PDF
with poppler at 500 DPI and no page, dimension, or time limit. A fix should
apply the same bounds example-note extraction already uses, and should refuse
a blob body over the 25 MB lab cap even when an earlier size property was
smaller. The Azure blob is stubbed because these tests cannot call storage;
registration's size and content-type checks are represented by the stub's
declared size, and the bytes the worker reads are the attacker's PDF.
"""

import base64
import io
from pathlib import Path
from types import SimpleNamespace

import pdf2image.pdf2image as pdf2image_mod
import pytest
from fastapi import status
from fastapi.testclient import TestClient
from PIL import Image

import app.commands.uploads.sas as upload_sas
import app.jobs.extract as example_notes
import app.jobs.extract_labs as extract_labs_job
import app.services.reference_labs_gate as lab_gate
from app.commands.uploads.sas import MAX_LAB_UPLOAD_BYTES
from app.server import api_app

from app.models.doctor import Doctor
from app.models.lab_panel import LabPanel, LabPanelStatus

from tests.factories import PatientFactory
from tests.routes.utils import get_clerk_dev_user

_REAL_POPEN = pdf2image_mod.Popen


class _PopplerCall:
    def __init__(self, args: list[str], proc: object) -> None:
        self.argv = args
        self.timeout: float | None = None
        self._proc = proc

    def communicate(self, input: bytes | None = None, timeout: float | None = None):
        self.timeout = timeout
        return self._proc.communicate(input=input, timeout=timeout)  # type: ignore[attr-defined]

    def __getattr__(self, name: str):
        return getattr(self._proc, name)


def _pdf(page_boxes: list[tuple[int, int]]) -> bytes:
    """Minimal PDF whose MediaBox is the given page size in points."""

    content = b"q\nQ\n"
    objects: dict[int, bytes] = {}
    catalog_id = 1
    pages_id = 2
    next_id = 3
    kids: list[str] = []
    for width, height in page_boxes:
        content_id = next_id
        page_id = next_id + 1
        next_id += 2
        objects[content_id] = (
            f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"endstream"
        )
        objects[page_id] = (
            f"<< /Type /Page /Parent {pages_id} 0 R "
            f"/MediaBox [0 0 {width} {height}] "
            f"/Contents {content_id} 0 R /Resources << >> >>"
        ).encode()
        kids.append(f"{page_id} 0 R")
    objects[pages_id] = (
        f"<< /Type /Pages /Count {len(page_boxes)} /Kids [{' '.join(kids)}] >>"
    ).encode()
    objects[catalog_id] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode()

    chunks = [b"%PDF-1.4\n"]
    offsets = [0]
    for object_id in range(1, next_id):
        offsets.append(sum(len(chunk) for chunk in chunks))
        chunks.append(
            f"{object_id} 0 obj\n".encode() + objects[object_id] + b"\nendobj\n"
        )
    xref_pos = sum(len(chunk) for chunk in chunks)
    xref = [b"xref\n", f"0 {next_id}\n".encode(), b"0000000000 65535 f \n"]
    for object_id in range(1, next_id):
        xref.append(f"{offsets[object_id]:010d} 00000 n \n".encode())
    trailer = (
        f"trailer\n<< /Size {next_id} /Root {catalog_id} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode()
    return b"".join(chunks + xref + [trailer])


def _command_name(argv0: str) -> str:
    return Path(argv0).name


def _render_calls(calls: list[_PopplerCall]) -> list[_PopplerCall]:
    return [
        call
        for call in calls
        if _command_name(call.argv[0]) == "pdftoppm" and "-v" not in call.argv
    ]


def _scale_limit(argv: list[str]) -> int | None:
    if "-scale-to" in argv:
        return int(argv[argv.index("-scale-to") + 1])
    limits: list[int] = []
    for flag in ("-scale-to-x", "-scale-to-y"):
        if flag not in argv:
            return None
        value = int(argv[argv.index(flag) + 1])
        if value < 0:
            return None
        limits.append(value)
    return max(limits)


def _png_size(data_uri: str) -> tuple[int, int]:
    prefix = "data:image/png;base64,"
    assert data_uri.startswith(prefix)
    with Image.open(
        io.BytesIO(base64.b64decode(data_uri.removeprefix(prefix)))
    ) as image:
        return image.size


@pytest.fixture(autouse=True)
def _enable_labs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab_gate, "REFERENCE_LABS_ENABLED", True)


@pytest.fixture
def poppler_calls(monkeypatch: pytest.MonkeyPatch) -> list[_PopplerCall]:
    calls: list[_PopplerCall] = []

    def recording_popen(args, *popen_args, **kwargs):
        call = _PopplerCall(
            [str(arg) for arg in args], _REAL_POPEN(args, *popen_args, **kwargs)
        )
        calls.append(call)
        return call

    monkeypatch.setattr(pdf2image_mod, "Popen", recording_popen)
    return calls


def _install_blob(
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    declared_size: int,
) -> None:
    """Blob properties stay at ``declared_size`` even if ``body`` is larger.

    A fix that reads properties again and then downloads that declared length
    still misses the extra bytes. The worker has to bound the bytes it actually
    reads.
    """

    class _Downloader:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload
            self.size = declared_size

        def readall(self) -> bytes:
            return self._payload

    class _Blob:
        def get_blob_properties(self):
            return SimpleNamespace(size=declared_size)

        def download_blob(
            self, offset: int | None = None, length: int | None = None, **_kwargs
        ):
            start = 0 if offset is None else offset
            payload = body[start:] if length is None else body[start : start + length]
            return _Downloader(payload)

    class _Service:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def get_blob_client(self, *_args, **_kwargs) -> _Blob:
            return _Blob()

    monkeypatch.setattr(extract_labs_job, "BlobServiceClient", _Service)


def _authed_doctor() -> Doctor:
    _clerk_id, _session, clerk_user = get_clerk_dev_user()
    return Doctor.find_or_create_by(clerk_id=clerk_user.id)


def _complete_lab_upload(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    declared_size: int,
) -> tuple[object, dict[str, object]]:
    monkeypatch.setattr(
        extract_labs_job, "should_use_test_openai_fallback", lambda: False
    )
    seen: dict[str, object] = {"called": False, "pages": None}

    def _extract(pages: list[str]) -> list[dict]:
        seen["called"] = True
        seen["pages"] = pages
        return []

    monkeypatch.setattr(extract_labs_job, "extract_lab_values", _extract)
    _install_blob(monkeypatch, body, declared_size)
    monkeypatch.setattr(
        upload_sas,
        "consume_upload",
        lambda *_args, **_kwargs: upload_sas.RegisteredClinicalUpload(
            blob_key="lab_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA.pdf",
            content_type="application/pdf",
            size=declared_size,
            etag='"etag-v1"',
            claim_token="B" * 43,
        ),
    )
    monkeypatch.setattr(upload_sas, "complete_upload", lambda *_args, **_kwargs: True)

    doctor = _authed_doctor()
    patient = PatientFactory.build(doctor_id=doctor.id).save()
    response = authenticated_client.post(
        api_app.url_path_for("lab_panel_upload_complete", patient_id=str(patient.id)),
        json={"registration_token": "A" * 43},
    )
    return response, seen


def _assert_render_is_bounded(call: _PopplerCall) -> None:
    assert isinstance(call.timeout, (int, float)) and not isinstance(call.timeout, bool)
    assert 0 < call.timeout <= example_notes._PDF_RENDER_TIMEOUT_SECONDS
    limit = _scale_limit(call.argv)
    assert limit is not None
    assert 0 < limit <= example_notes._MAX_RENDER_DIMENSION


def test_lab_upload_over_page_limit_never_rasterizes(
    authenticated_client: TestClient,
    sync_celery,
    monkeypatch: pytest.MonkeyPatch,
    poppler_calls: list[_PopplerCall],
) -> None:
    page_count = example_notes._MAX_EXAMPLE_NOTE_PAGES + 1
    pdf = _pdf([(72, 72)] * page_count)
    assert len(pdf) <= MAX_LAB_UPLOAD_BYTES

    response, seen = _complete_lab_upload(
        authenticated_client, monkeypatch, pdf, len(pdf)
    )

    assert response.status_code == status.HTTP_200_OK
    panel = LabPanel.one(id=response.json()["id"])
    assert _render_calls(poppler_calls) == [], [call.argv for call in poppler_calls]
    assert all(_command_name(call.argv[0]) != "pdftoppm" for call in poppler_calls)
    assert panel.status == LabPanelStatus.failed
    assert seen["called"] is False
    info_calls = [
        call for call in poppler_calls if _command_name(call.argv[0]) == "pdfinfo"
    ]
    assert info_calls
    for call in info_calls:
        assert isinstance(call.timeout, (int, float)) and not isinstance(
            call.timeout, bool
        )
        assert 0 < call.timeout <= example_notes._PDF_INFO_TIMEOUT_SECONDS
    assert list(Path("tmp").glob("lab-*")) == []


def test_lab_upload_oversize_page_is_scaled_or_refused_before_unbounded_render(
    authenticated_client: TestClient,
    sync_celery,
    monkeypatch: pytest.MonkeyPatch,
    poppler_calls: list[_PopplerCall],
) -> None:
    # 6 inch MediaBox at 500 DPI is 3000 px on a side, over the example-note cap,
    # while the file itself is far under the 25 MB registration limit.
    pdf = _pdf([(6 * 72, 6 * 72)])
    assert len(pdf) <= MAX_LAB_UPLOAD_BYTES
    assert (6 * 72) * 500 / 72 > example_notes._MAX_RENDER_DIMENSION

    response, seen = _complete_lab_upload(
        authenticated_client, monkeypatch, pdf, len(pdf)
    )

    assert response.status_code == status.HTTP_200_OK
    panel = LabPanel.one(id=response.json()["id"])
    renders = _render_calls(poppler_calls)
    if not renders:
        assert panel.status == LabPanelStatus.failed
        assert seen["called"] is False
        return

    pages = seen["pages"]
    assert isinstance(pages, list)
    assert 0 < len(pages) <= example_notes._MAX_EXAMPLE_NOTE_PAGES
    for page in pages:
        width, height = _png_size(page)
        assert max(width, height) <= example_notes._MAX_RENDER_DIMENSION, (
            width,
            height,
        )
    for call in renders:
        _assert_render_is_bounded(call)
    assert panel.status == LabPanelStatus.completed
    assert list(Path("tmp").glob("lab-*")) == []


def test_lab_upload_within_page_bounds_still_caps_scale_and_time(
    authenticated_client: TestClient,
    sync_celery,
    monkeypatch: pytest.MonkeyPatch,
    poppler_calls: list[_PopplerCall],
) -> None:
    pdf = _pdf([(3 * 72, 3 * 72)])
    assert len(pdf) <= MAX_LAB_UPLOAD_BYTES

    response, seen = _complete_lab_upload(
        authenticated_client, monkeypatch, pdf, len(pdf)
    )

    assert response.status_code == status.HTTP_200_OK
    panel = LabPanel.one(id=response.json()["id"])
    assert panel.status == LabPanelStatus.completed
    renders = _render_calls(poppler_calls)
    assert renders
    for call in renders:
        _assert_render_is_bounded(call)
    pages = seen["pages"]
    assert isinstance(pages, list)
    assert len(pages) == 1
    width, height = _png_size(pages[0])
    assert max(width, height) <= example_notes._MAX_RENDER_DIMENSION
    assert list(Path("tmp").glob("lab-*")) == []


def test_lab_download_rejects_body_past_cap_when_size_property_is_stale(
    authenticated_client: TestClient,
    sync_celery,
    monkeypatch: pytest.MonkeyPatch,
    poppler_calls: list[_PopplerCall],
) -> None:
    declared_size = 1024
    body = b"%PDF-1.4\n" + b"0" * MAX_LAB_UPLOAD_BYTES
    assert declared_size <= MAX_LAB_UPLOAD_BYTES < len(body)

    response, seen = _complete_lab_upload(
        authenticated_client, monkeypatch, body, declared_size
    )

    assert response.status_code == status.HTTP_200_OK
    panel = LabPanel.one(id=response.json()["id"])
    assert panel.status == LabPanelStatus.failed
    assert seen["called"] is False
    assert poppler_calls == []
    assert list(Path("tmp").glob("lab-*")) == []
