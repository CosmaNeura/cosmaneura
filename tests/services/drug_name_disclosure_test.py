"""Outbound drug lookups must not carry unchecked clinical text.

These tests describe the safe behavior. They fail while a model-returned or
caller-supplied name is placed on a public drug-lookup request, or copied into
the failure log, before a clinician has confirmed the row.
"""

import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import unquote, unquote_plus

import pytest
from structlog.testing import capture_logs

import app.jobs.extract_medications as extract_job
import app.jobs.fetch_drug_reference as reference_job
import app.services.openfda as openfda
import app.services.rxnorm as rxnorm
from app.services.reference_links import resource_links_for

from app.models.ai_visit_transcript import AIVisitTranscript, TranscriptEntry
from app.models.patient_medication import MedicationKind

from tests.factories import AppointmentFactory, DoctorFactory, PatientFactory

# Synthetic spoken identifier. Not a real person, date, or record number.
IDENTIFIER_NAME = "Alex Example born 1900-01-01 record 000111"
LEAK_TOKENS = ("alex example", "1900-01-01", "000111")
SHORT_DRUG_NAME = "metformin"


class _RecordingHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self.server.paths.append(self.path)  # type: ignore[attr-defined]
        body = b'{"error":"unavailable"}'
        self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def public_lookup_sink():
    """Local stand-in that records the request line httpx actually sends.

    RxNav and openFDA are not contacted. The application still builds the URL
    with the httpx version it ships; only the host is redirected here.
    """

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    server.paths = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"
    try:
        yield server, base
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _haystack(*parts: str) -> str:
    chunks: list[str] = []
    for part in parts:
        chunks.append(part.casefold())
        chunks.append(unquote_plus(part).casefold())
        chunks.append(unquote(part).casefold())
    return "\n".join(chunks)


def _assert_no_leak(blob: str) -> None:
    text = _haystack(blob)
    leaked = [token for token in LEAK_TOKENS if token in text]
    assert leaked == [], blob


def _assert_logs_omit(logs: list[dict], *needles: str) -> None:
    serialized = json.dumps(logs, default=str)
    text = _haystack(serialized)
    leaked = [needle for needle in needles if needle.casefold() in text]
    assert leaked == [], serialized


def _point_lookups_at_sink(monkeypatch, base: str) -> None:
    # Production skips this branch. The test environment returns before any
    # request, so leaving it on would hide the disclosure.
    monkeypatch.setattr(rxnorm, "should_use_test_fallback", lambda: False)
    monkeypatch.setattr(rxnorm, "RXNAV_BASE", f"{base}/REST")
    monkeypatch.setattr(openfda, "OPENFDA_LABEL_URL", f"{base}/label.json")


def _model_response(name: str):
    def complete(**_kwargs):
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "medications": [
                                    {
                                        "name": name,
                                        "kind": "supplement",
                                        "dosage": None,
                                        "status": "active",
                                    }
                                ]
                            }
                        )
                    )
                )
            ]
        )

    return complete


def _transcript(doctor, patient, line: str) -> AIVisitTranscript:
    appointment = AppointmentFactory.build(
        doctor_id=doctor.id,
        patient_id=patient.id,
        appointment_date=datetime.now(),
    ).save()
    return AIVisitTranscript(
        doctor_id=doctor.id,
        appointment_id=appointment.id,
        patient_id=patient.id,
        duration=60,
        transcript_data=[
            TranscriptEntry(speaker="Patient", content=line, startTime=0, endTime=1)
        ],
    ).save()


def test_normalize_drug_name_does_not_transmit_or_log_identifier(
    monkeypatch, public_lookup_sink
):
    server, base = public_lookup_sink
    _point_lookups_at_sink(monkeypatch, base)

    with capture_logs() as logs:
        rxnorm.normalize_drug_name(f"  {IDENTIFIER_NAME}  ")

    assert server.paths == []
    _assert_logs_omit(logs, *LEAK_TOKENS)


def test_normalize_drug_name_failure_log_omits_request_query(
    monkeypatch, public_lookup_sink
):
    _server, base = public_lookup_sink
    _point_lookups_at_sink(monkeypatch, base)

    with capture_logs() as logs:
        rxnorm.normalize_drug_name(SHORT_DRUG_NAME)

    # A short drug name may be looked up when this function is called on
    # purpose. The failure record still must not keep the request target.
    _assert_logs_omit(logs, SHORT_DRUG_NAME, "name=", "rxcui.json")


@pytest.mark.parametrize(
    "returned_name",
    [
        IDENTIFIER_NAME,
        "I was born on 1900-01-01 and my record number is 000111",
        SHORT_DRUG_NAME,
    ],
)
def test_extraction_does_not_query_rxnav_before_confirmation(
    monkeypatch, public_lookup_sink, returned_name
):
    server, base = public_lookup_sink
    _point_lookups_at_sink(monkeypatch, base)
    monkeypatch.setattr(extract_job, "doctor_access_in_force", lambda _doctor: True)
    monkeypatch.setattr(extract_job, "should_use_test_openai_fallback", lambda: False)
    prompts: list[str] = []

    def complete(**kwargs):
        prompts.append(kwargs["messages"][0]["content"])
        return _model_response(returned_name)()

    monkeypatch.setattr(extract_job.openai.chat.completions, "create", complete)

    doctor = DoctorFactory.build().save()
    patient = PatientFactory.build(doctor_id=doctor.id).save()
    spoken = f"I am taking {returned_name}."
    transcript = _transcript(doctor, patient, spoken)

    with capture_logs() as logs:
        extract_job.perform(transcript.id)

    assert prompts, "extraction returned before the model saw the transcript"
    assert spoken in prompts[0]
    assert server.paths == [], server.paths
    _assert_logs_omit(logs, *LEAK_TOKENS)


def test_openfda_does_not_transmit_or_log_identifier(monkeypatch, public_lookup_sink):
    server, base = public_lookup_sink
    _point_lookups_at_sink(monkeypatch, base)

    with capture_logs() as logs:
        openfda.fetch_label_sections(IDENTIFIER_NAME)

    assert server.paths == [], server.paths
    _assert_logs_omit(logs, *LEAK_TOKENS)


def test_openfda_failure_log_omits_request_query(monkeypatch, public_lookup_sink):
    _server, base = public_lookup_sink
    _point_lookups_at_sink(monkeypatch, base)

    with capture_logs() as logs:
        openfda.fetch_label_sections(SHORT_DRUG_NAME)

    _assert_logs_omit(logs, SHORT_DRUG_NAME, "openfda.generic_name", "label.json")


def test_fetch_drug_reference_does_not_transmit_or_log_identifier(
    monkeypatch, public_lookup_sink
):
    server, base = public_lookup_sink
    _point_lookups_at_sink(monkeypatch, base)

    with capture_logs() as logs:
        reference_job.perform(IDENTIFIER_NAME)

    assert server.paths == [], server.paths
    _assert_logs_omit(logs, *LEAK_TOKENS)


@pytest.mark.parametrize(
    "kind",
    [MedicationKind.supplement, MedicationKind.prescription, MedicationKind.unknown],
)
def test_reference_links_do_not_embed_identifier(kind):
    links = resource_links_for(IDENTIFIER_NAME, kind, has_natmed_subscription=True)
    blob = " ".join(f"{link.label} {link.url}" for link in links)
    _assert_no_leak(blob)
    daily = openfda.dailymed_search_url(IDENTIFIER_NAME)
    _assert_no_leak(daily)
