"""Bounds for the external intake document and the public intake chat body.

These tests are the specification for the missing limit. They fail while an
API client can store an oversized intake document and while a public chat
answer of the same class is saved onto the intake. They pass once those
bodies are refused before any intake row is written and before question
generation or summarization is queued.

The ceiling is the UTF-8 size of json.dumps(..., indent=2), which is the
form question generation and intake summarization embed in the model
request. A check of only the Content-Length header, only a top-level string,
or only the raw Python length of one field still fails these tests.
"""

import json
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

import app.commands.intake.chat as intake_chat
import app.commands.intake.create as create_command
import app.jobs.intake.generate_questions as generate_questions
from app.jobs.intake.summarize import generate_prompt
from app.server import api_app
from app.services.view_as import (
    INACTIVE_VIEW_AS_REQUEST_BINDING,
    VIEW_AS_REQUEST_BINDING_HEADER,
)

from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.intake.intake import Intake, IntakeSchemaQuestion
from app.models.patient import Patient

from tests.factories import (
    AppointmentRequestFactory,
    DoctorFactory,
    SimpleIncompleteIntakeFactory,
)
from tests.routes.utils import provision_practice_in_force

# Small enough that one request cannot fill the database or the model prompt.
# Large enough for the nested external-intake documents the API already accepts.
MAX_INTAKE_DOCUMENT_BYTES = 64 * 1024
MANY_MEGABYTES = 2 * 1024 * 1024
_MARKER = "INTAKE-DOCUMENT-MARKER"


def _serialized_document_bytes(document: object) -> int:
    return len(json.dumps(document, indent=2).encode("utf-8"))


def _clinician(email: str | None = None) -> Doctor:
    user = DoctorFactory.build() if email is None else DoctorFactory.build(email=email)
    user.generate_api_key()
    user.save()
    provision_practice_in_force(user)
    return user


def _request_json(user: Doctor, document: object) -> dict:
    payload = AppointmentRequestFactory.build_json()
    payload["id"] = f"ext-{uuid4()}"
    payload["doctor_email"] = user.email
    payload["patient"] = {
        "name": f"Synthetic Patient {uuid4()}",
        "dob": "1990-01-02",
    }
    payload["intake_json"] = document
    return payload


def _counts() -> tuple[int, int, int]:
    return (Intake.count(), Appointment.count(), Patient.count())


def _post_intake(client: TestClient, user: Doctor, document: object):
    return client.post(
        api_app.url_path_for("create_intake"),
        headers={"Authorization": f"Bearer {user.api_key}"},
        json=_request_json(user, document),
    )


class _ModelExchange:
    """Records the prompt the product hands to the model client.

    The stand-in does not build the prompt. extract_intake_data and
    generate_intake_questions do, then this object returns the smallest JSON
    those functions already require so the worker can finish.
    """

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def create(self, **kwargs):
        messages = kwargs["messages"]
        self.prompts.append(messages[0]["content"])

        class _Message:
            content = json.dumps(
                {
                    "reason": "Not provided",
                    "appointment_type": "General consultation",
                    "additional_info": "Not provided",
                    "appointment_category": None,
                    "chief_complaint": "Not provided",
                    "relation_to_previous_visit": None,
                    "questions": [
                        {
                            "order": 1,
                            "question": "How long has this been going on?",
                            "required_details": "Duration",
                        }
                    ],
                }
            )

        class _Choice:
            message = _Message()

        class _Response:
            choices = [_Choice()]

        return _Response()


def _run_question_generation(intake_id: object) -> list[str]:
    exchange = _ModelExchange()
    previous_fallback = generate_questions.should_use_test_openai_fallback
    previous_create = generate_questions.openai.chat.completions.create
    generate_questions.should_use_test_openai_fallback = lambda: False
    generate_questions.openai.chat.completions.create = exchange.create
    try:
        generate_questions.perform(intake_id)
    finally:
        generate_questions.should_use_test_openai_fallback = previous_fallback
        generate_questions.openai.chat.completions.create = previous_create
    return exchange.prompts


def _refusal_problems(
    response,
    *,
    before: tuple[int, int, int],
    queued: list,
    user: Doctor,
    marker: str | None = None,
) -> list[str]:
    problems: list[str] = []
    if response.status_code not in (
        status.HTTP_413_CONTENT_TOO_LARGE,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
    ):
        problems.append(f"status {response.status_code}")

    after = _counts()
    if after != before:
        problems.append(f"rows changed from {before} to {after}")

    if queued:
        problems.append(f"queued {len(queued)} job(s)")
        for intake_id in queued:
            reloaded = Intake.get(intake_id)
            if reloaded is None:
                problems.append("queued id was not stored")
                continue
            stored = _serialized_document_bytes(reloaded.external_intake_data)
            problems.append(f"stored document bytes {stored}")
            prompts = _run_question_generation(reloaded.id)
            if not prompts:
                # Access can skip the worker. The serialization function is
                # still the one the worker calls when access is in force.
                prompts = [generate_questions.extraction_prompt(reloaded, user)]
            prompt_bytes = len(prompts[0].encode("utf-8"))
            contains = marker is None or marker in prompts[0]
            problems.append(
                f"model request bytes {prompt_bytes}; contains submitted document {contains}"
            )
    elif after[0] != before[0]:
        problems.append("an intake row exists without a recorded queue call")

    return problems


def _install_queue_spy(monkeypatch: pytest.MonkeyPatch) -> list:
    queued: list = []

    def spy(intake_id):
        queued.append(intake_id)

    monkeypatch.setattr(create_command, "queue_question_generation", spy)
    return queued


def _assert_refused(problems: list[str]) -> None:
    assert not problems, "; ".join(problems)


def test_many_megabyte_nested_intake_document_is_refused_before_storage(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    user = _clinician()
    queued = _install_queue_spy(monkeypatch)
    before = _counts()
    blob = _MARKER + ("A" * MANY_MEGABYTES)
    document = {"forms": [{"values": [{"name": "notes", "value": blob}]}]}
    assert _serialized_document_bytes(document) > MANY_MEGABYTES

    response = _post_intake(client, user, document)

    _assert_refused(
        _refusal_problems(
            response, before=before, queued=queued, user=user, marker=_MARKER
        )
    )


def test_document_over_cap_only_after_json_escaping_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """A raw field under the cap must still be refused once json.dumps expands it."""

    user = _clinician()
    queued = _install_queue_spy(monkeypatch)
    before = _counts()
    value = "\\" * (MAX_INTAKE_DOCUMENT_BYTES // 2)
    document = {"notes": value}
    assert len(value.encode("utf-8")) <= MAX_INTAKE_DOCUMENT_BYTES
    assert _serialized_document_bytes(document) > MAX_INTAKE_DOCUMENT_BYTES

    response = _post_intake(client, user, document)

    _assert_refused(
        _refusal_problems(response, before=before, queued=queued, user=user)
    )


def test_many_short_fields_over_the_total_cap_are_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    user = _clinician()
    queued = _install_queue_spy(monkeypatch)
    before = _counts()
    field = "a" * 500
    count = (MAX_INTAKE_DOCUMENT_BYTES // len(field)) + 8
    document = {f"field_{index}": field for index in range(count)}
    assert max(len(item.encode("utf-8")) for item in document.values()) < (
        MAX_INTAKE_DOCUMENT_BYTES
    )
    assert _serialized_document_bytes(document) > MAX_INTAKE_DOCUMENT_BYTES

    response = _post_intake(client, user, document)

    _assert_refused(
        _refusal_problems(response, before=before, queued=queued, user=user)
    )


def test_chunked_intake_body_without_content_length_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """Chunked delivery has no Content-Length. The parsed document is the limit."""

    user = _clinician()
    queued = _install_queue_spy(monkeypatch)
    before = _counts()
    document = {"notes": _MARKER + ("B" * (MAX_INTAKE_DOCUMENT_BYTES + 1))}
    raw = json.dumps(_request_json(user, document)).encode("utf-8")
    status_code = _invoke_chunked(
        raw,
        base_url=str(client.base_url),
        headers=[
            (b"content-type", b"application/json"),
            (b"authorization", f"Bearer {user.api_key}".encode()),
            (
                VIEW_AS_REQUEST_BINDING_HEADER.lower().encode(),
                INACTIVE_VIEW_AS_REQUEST_BINDING.encode(),
            ),
        ],
    )

    class _Response:
        def __init__(self, code: int):
            self.status_code = code

    _assert_refused(
        _refusal_problems(
            _Response(status_code),
            before=before,
            queued=queued,
            user=user,
            marker=_MARKER,
        )
    )
    assert client.app is api_app


def _invoke_chunked(
    raw: bytes, headers: list[tuple[bytes, bytes]], *, base_url: str
) -> int:
    """Deliver the body the way uvicorn 0.34.2 delivers h11 chunked data.

    Several http.request messages, no content-length header, more_body true
    until the last chunk. Starlette request.body joins them with no cap.
    """

    chunk_size = 16 * 1024
    pieces = [
        raw[index : index + chunk_size] for index in range(0, len(raw), chunk_size)
    ]
    cursor = 0
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal cursor
        if cursor >= len(pieces):
            return {"type": "http.request", "body": b"", "more_body": False}
        piece = pieces[cursor]
        cursor += 1
        return {
            "type": "http.request",
            "body": piece,
            "more_body": cursor < len(pieces),
        }

    async def send(message: Message) -> None:
        sent.append(message)

    parsed = urlsplit(base_url)
    host = parsed.hostname or "api-test.cosma.localhost"
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": parsed.scheme or "https",
        "path": "/external/v1/intake",
        "raw_path": b"/external/v1/intake",
        "query_string": b"",
        "headers": [(b"host", host.encode()), *headers],
        "client": ("127.0.0.1", 12345),
        "server": (host, parsed.port or 443),
        "state": {},
    }

    import anyio

    anyio.run(_call_app, api_app, scope, receive, send)
    start = next(
        message for message in sent if message["type"] == "http.response.start"
    )
    return int(start["status"])


async def _call_app(app, scope: Scope, receive: Receive, send: Send) -> None:
    await app(scope, receive, send)


def test_repeat_post_of_an_oversized_document_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    user = _clinician()
    queued = _install_queue_spy(monkeypatch)
    small = {"forms": [{"values": [{"name": "notes", "value": "rash"}]}]}
    assert _serialized_document_bytes(small) <= MAX_INTAKE_DOCUMENT_BYTES
    created = _post_intake(client, user, small)
    assert created.status_code == status.HTTP_200_OK
    created_id = created.json()["id"]
    stored = Intake.get(created_id)
    assert stored is not None
    original = json.dumps(stored.external_intake_data, sort_keys=True)
    queued.clear()
    before = _counts()

    payload = _request_json(user, {"notes": "C" * (MAX_INTAKE_DOCUMENT_BYTES + 1)})
    # Same external appointment id as the intake that was just created.
    payload["id"] = Appointment.get(stored.appointment_id).external_id
    response = client.post(
        api_app.url_path_for("create_intake"),
        headers={"Authorization": f"Bearer {user.api_key}"},
        json=payload,
    )

    problems = _refusal_problems(response, before=before, queued=queued, user=user)
    reloaded = Intake.get(created_id)
    assert reloaded is not None
    if json.dumps(reloaded.external_intake_data, sort_keys=True) != original:
        problems.append("existing intake document was replaced")
    _assert_refused(problems)


def test_small_nested_intake_document_is_still_accepted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    user = _clinician()
    queued = _install_queue_spy(monkeypatch)
    document = {"forms": [{"values": [{"name": "notes", "value": "rash on the arm"}]}]}
    assert _serialized_document_bytes(document) <= MAX_INTAKE_DOCUMENT_BYTES
    before = _counts()

    response = _post_intake(client, user, document)

    assert response.status_code == status.HTTP_200_OK
    assert queued
    assert _counts()[0] == before[0] + 1
    intake = Intake.get(response.json()["id"])
    assert intake is not None
    assert intake.external_intake_data["forms"][0]["values"][0]["value"] == (
        "rash on the arm"
    )
    prompts = _run_question_generation(intake.id)
    assert prompts
    assert "rash on the arm" in prompts[0]
    assert len(prompts[0].encode("utf-8")) < MAX_INTAKE_DOCUMENT_BYTES * 4


def _one_question_intake() -> tuple[Intake, str]:
    intake = SimpleIncompleteIntakeFactory.build().save()
    doctor = Doctor.get(intake.doctor_id)
    assert doctor is not None
    provision_practice_in_force(doctor)
    question = "What changed since the last visit?"
    intake.intake_questions = [
        IntakeSchemaQuestion(order=1, question=question, required_details="Changes")
    ]
    intake.flag_modified("intake_questions")
    intake.save()
    return intake, question


def test_public_chat_refuses_an_oversized_answer_before_saving_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    intake, question = _one_question_intake()
    queued: list = []

    def spy(intake_id):
        queued.append(intake_id)

    monkeypatch.setattr(intake_chat, "queue_intake_summarization", spy)
    answer = _MARKER + ("D" * MANY_MEGABYTES)

    response = client.post(
        api_app.url_path_for("get_next_question", intake_id=str(intake.id)),
        json={"answer": answer, "expected_question": question},
    )

    reloaded = Intake.get(intake.id)
    assert reloaded is not None
    saved = [item.answer for item in reloaded.intake_questions]
    problems: list[str] = []
    if response.status_code not in (
        status.HTTP_413_CONTENT_TOO_LARGE,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
    ):
        problems.append(f"status {response.status_code}")
    if any(item is not None for item in saved):
        problems.append("answer was stored")
        prompt = generate_prompt(reloaded)
        problems.append(
            f"summary prompt bytes {len(prompt.encode('utf-8'))}; "
            f"contains answer {_MARKER in prompt}"
        )
    if queued:
        problems.append("summarization was queued")
    if reloaded.summary is not None:
        problems.append("summary was written")
    _assert_refused(problems)


def test_public_chat_refuses_an_answer_that_expands_past_the_cap_when_serialized(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    intake, question = _one_question_intake()
    monkeypatch.setattr(
        intake_chat, "queue_intake_summarization", lambda intake_id: None
    )
    answer = "\\" * (MAX_INTAKE_DOCUMENT_BYTES // 2)
    assert len(answer.encode("utf-8")) <= MAX_INTAKE_DOCUMENT_BYTES
    assert len(json.dumps(answer, indent=2).encode("utf-8")) > MAX_INTAKE_DOCUMENT_BYTES

    response = client.post(
        api_app.url_path_for("get_next_question", intake_id=str(intake.id)),
        json={"answer": answer, "expected_question": question},
    )

    reloaded = Intake.get(intake.id)
    assert reloaded is not None
    assert response.status_code in (
        status.HTTP_413_CONTENT_TOO_LARGE,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
    )
    assert all(item.answer is None for item in reloaded.intake_questions)


def test_public_chat_still_accepts_a_short_answer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    intake, question = _one_question_intake()
    queued: list = []
    monkeypatch.setattr(
        intake_chat,
        "queue_intake_summarization",
        lambda intake_id: queued.append(intake_id),
    )

    response = client.post(
        api_app.url_path_for("get_next_question", intake_id=str(intake.id)),
        json={"answer": "It has spread.", "expected_question": question},
    )

    assert response.status_code == status.HTTP_200_OK
    reloaded = Intake.get(intake.id)
    assert reloaded is not None
    assert reloaded.intake_questions[0].answer == "It has spread."
    assert [str(item) for item in queued] == [str(intake.id)]
    prompt = generate_prompt(reloaded)
    assert "It has spread." in prompt
