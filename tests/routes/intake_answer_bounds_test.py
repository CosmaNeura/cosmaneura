"""Bounds for the public intake-chat answer.

The intake link is an unauthenticated bearer. These tests are the contract for
rejecting an oversized answer before the request body is buffered, before the
intake row is updated, and before summarization builds a model prompt.

They fail while that answer is still accepted.
"""

import asyncio
import json

import pytest
from fastapi import status
from fastapi.testclient import TestClient

import app.commands.intake.chat as intake_chat
import app.jobs.intake.summarize as intake_summarize
import app.routes.chat as chat_route
from app.server import api_app

from app.models.intake.intake import IntakeSchemaQuestion

from tests.factories import SimpleIncompleteIntakeFactory
from tests.routes.utils import assert_status

# A long clinical reply. One character past this is refused.
MAX_INTAKE_ANSWER_CHARS = 4_000
# Large enough for a maximum answer, its JSON envelope, and escaping.
# A multi-megabyte body is past this and must not be buffered.
MAX_INTAKE_REQUEST_BYTES = 32 * 1024
_OVERSIZED_BODY_BYTES = 2 * 1024 * 1024
_CHUNK_BYTES = 8 * 1024


@pytest.fixture(autouse=True)
def _allow_doctor_access(monkeypatch):
    # A live intake link already means the doctor's access is in force.
    # process_intake returns 404 otherwise, before the answer is saved.
    monkeypatch.setattr(chat_route, "doctor_access_in_force", lambda _doctor: True)
    monkeypatch.setattr(
        intake_summarize, "doctor_access_in_force", lambda _doctor: True
    )


def _questions(intake) -> list[IntakeSchemaQuestion]:
    return [question.model_copy(deep=True) for question in intake.intake_questions]


def _single_question(intake) -> None:
    first = intake.intake_questions[0]
    intake.intake_questions = [first.model_copy(deep=True)]
    intake.flag_modified("intake_questions")
    intake.save()


def _endpoint(intake) -> str:
    return api_app.url_path_for("get_next_question", intake_id=intake.id)


def _record_queue(monkeypatch) -> list:
    queued: list = []

    def capture(*args, **kwargs):
        queued.append((args, kwargs))

    monkeypatch.setattr(intake_chat, "queue_intake_summarization", capture)
    return queued


def _post(client: TestClient, intake, answer: str, *, expected_question: str | None):
    payload: dict[str, str] = {"answer": answer}
    if expected_question is not None:
        payload["expected_question"] = expected_question
    return client.post(_endpoint(intake), json=payload)


def _stored_answer_length(intake) -> int:
    intake.refresh()
    return max(
        (
            len(question.answer)
            for question in intake.intake_questions
            if question.answer
        ),
        default=0,
    )


def _unchanged(intake, before: list[IntakeSchemaQuestion]) -> None:
    intake.refresh()
    assert intake.intake_questions == before
    assert intake.summary is None


def test_answer_at_the_clinical_limit_is_stored(client: TestClient, monkeypatch):
    queued = _record_queue(monkeypatch)
    intake = SimpleIncompleteIntakeFactory.build().save()
    _single_question(intake)
    answer = "A" * MAX_INTAKE_ANSWER_CHARS

    response = _post(
        client,
        intake,
        answer,
        expected_question=intake.intake_questions[0].question,
    )

    assert_status(response)
    intake.refresh()
    assert intake.intake_questions[0].answer == answer
    assert queued


def test_legacy_post_rejects_answer_past_the_clinical_limit(client: TestClient):
    intake = SimpleIncompleteIntakeFactory.build().save()
    before = _questions(intake)
    answer = "B" * (MAX_INTAKE_ANSWER_CHARS + 1)

    response = _post(client, intake, answer, expected_question=None)

    stored = _stored_answer_length(intake)
    assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, (
        f"stored {stored} characters"
    )
    assert stored == 0
    _unchanged(intake, before)


def test_expected_question_post_rejects_answer_past_the_clinical_limit(
    client: TestClient, monkeypatch
):
    queued = _record_queue(monkeypatch)
    intake = SimpleIncompleteIntakeFactory.build().save()
    _single_question(intake)
    before = _questions(intake)
    answer = "C" * (MAX_INTAKE_ANSWER_CHARS + 1)

    response = _post(
        client,
        intake,
        answer,
        expected_question=before[0].question,
    )

    stored = _stored_answer_length(intake)
    assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, (
        f"stored {stored} characters and queued {len(queued)}"
    )
    assert stored == 0
    _unchanged(intake, before)
    assert queued == []


def test_declared_body_over_the_request_limit_is_413_and_is_not_stored(
    client: TestClient,
):
    intake = SimpleIncompleteIntakeFactory.build().save()
    before = _questions(intake)
    body = b"{" * (MAX_INTAKE_REQUEST_BYTES + 1)

    response = client.post(
        _endpoint(intake),
        content=body,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    _unchanged(intake, before)


def _as_text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _scope(client: TestClient, path: str, content_length: int | None) -> dict:
    host = _as_text(client.base_url.netloc)
    headers = [
        (b"host", host.encode()),
        (b"content-type", b"application/json"),
        (b"x-cosmaneura-view-as-binding", b"inactive"),
    ]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode("ascii")))
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": client.base_url.scheme,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("203.0.113.8", 4242),
        "server": (_as_text(client.base_url.host), client.base_url.port or 443),
        "root_path": "",
    }


async def _post_stream(scope: dict, chunks: list[bytes]) -> tuple[int, int]:
    pulled = 0
    index = 0

    async def receive():
        nonlocal pulled, index
        if index >= len(chunks):
            return {"type": "http.disconnect"}
        chunk = chunks[index]
        index += 1
        pulled += len(chunk)
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": index < len(chunks),
        }

    messages: list[dict] = []

    async def send(message):
        messages.append(message)

    await api_app(scope, receive, send)
    started = next(
        message for message in messages if message["type"] == "http.response.start"
    )
    return started["status"], pulled


def _chunks(body: bytes) -> list[bytes]:
    return [
        body[start : start + _CHUNK_BYTES]
        for start in range(0, len(body), _CHUNK_BYTES)
    ]


def test_multimegabyte_answer_is_refused_before_the_body_is_buffered(
    client: TestClient, monkeypatch
):
    queued = _record_queue(monkeypatch)
    intake = SimpleIncompleteIntakeFactory.build().save()
    _single_question(intake)
    before = _questions(intake)
    answer = "D" * _OVERSIZED_BODY_BYTES
    body = json.dumps(
        {"answer": answer, "expected_question": before[0].question}
    ).encode()
    assert len(body) > _OVERSIZED_BODY_BYTES
    scope = _scope(client, _endpoint(intake), len(body))

    status_code, pulled = asyncio.run(_post_stream(scope, _chunks(body)))

    stored = _stored_answer_length(intake)
    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, (
        f"status {status_code}, read {pulled} of {len(body)} bytes, stored {stored}"
    )
    # Reading the whole document, then refusing, is still the denial of service.
    assert pulled <= MAX_INTAKE_REQUEST_BYTES + _CHUNK_BYTES
    assert pulled < len(body)
    assert stored == 0
    _unchanged(intake, before)
    assert queued == []


def test_chunked_answer_without_content_length_stops_at_the_request_limit(
    client: TestClient, monkeypatch
):
    queued = _record_queue(monkeypatch)
    intake = SimpleIncompleteIntakeFactory.build().save()
    before = _questions(intake)
    body = json.dumps({"answer": "E" * _OVERSIZED_BODY_BYTES}).encode()
    scope = _scope(client, _endpoint(intake), None)

    status_code, pulled = asyncio.run(_post_stream(scope, _chunks(body)))

    stored = _stored_answer_length(intake)
    assert status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, (
        f"status {status_code}, read {pulled} of {len(body)} bytes, stored {stored}"
    )
    assert pulled <= MAX_INTAKE_REQUEST_BYTES + _CHUNK_BYTES
    assert pulled < len(body)
    assert stored == 0
    _unchanged(intake, before)
    assert queued == []


def test_perform_does_not_store_or_queue_an_oversized_answer(monkeypatch):
    queued = _record_queue(monkeypatch)
    intake = SimpleIncompleteIntakeFactory.build().save()
    _single_question(intake)
    before = _questions(intake)
    answer = "F" * (MAX_INTAKE_ANSWER_CHARS + 1)

    try:
        intake_chat.perform(intake, answer, expected_question=before[0].question)
    except Exception:
        refused = True
    else:
        refused = False

    stored = _stored_answer_length(intake)
    assert refused, f"accepted and stored {stored} characters, queued {len(queued)}"
    assert stored == 0
    _unchanged(intake, before)
    assert queued == []


def test_perform_legacy_call_does_not_store_an_oversized_answer():
    intake = SimpleIncompleteIntakeFactory.build().save()
    before = _questions(intake)

    try:
        intake_chat.perform(intake, "G" * (MAX_INTAKE_ANSWER_CHARS + 1))
    except Exception:
        refused = True
    else:
        refused = False

    stored = _stored_answer_length(intake)
    assert refused, f"accepted and stored {stored} characters"
    assert stored == 0
    _unchanged(intake, before)


def _answered_for_summary(intake, answer: str):
    for question in intake.intake_questions:
        question.answer = answer
        question.answer_timestamp = 1
    intake.flag_modified("intake_questions")
    intake.save()


def _stub_model(monkeypatch) -> list[str]:
    prompts: list[str] = []

    def create(**kwargs):
        prompts.append(kwargs["messages"][0]["content"])
        message = type("Message", (), {"content": "Synthetic summary " * 8})()
        choice = type("Choice", (), {"message": message})()
        return type("Response", (), {"choices": [choice]})()

    monkeypatch.setattr(
        intake_summarize, "should_use_test_openai_fallback", lambda: False
    )
    monkeypatch.setattr(intake_summarize.openai.chat.completions, "create", create)
    return prompts


def test_bounded_summary_still_reaches_the_clinical_model(monkeypatch):
    prompts = _stub_model(monkeypatch)
    intake = SimpleIncompleteIntakeFactory.build().save()
    answer = "Headache for three days"
    _answered_for_summary(intake, answer)

    intake_summarize.perform(intake.id)

    intake.refresh()
    assert prompts and answer in prompts[0]
    assert intake.summary


def test_summary_refuses_an_oversized_answer_before_calling_the_model(monkeypatch):
    prompts = _stub_model(monkeypatch)
    intake = SimpleIncompleteIntakeFactory.build().save()
    answer = "H" * (MAX_INTAKE_ANSWER_CHARS + 1)
    _answered_for_summary(intake, answer)

    try:
        intake_summarize.perform(intake.id)
    except Exception:
        refused = True
    else:
        refused = False

    intake.refresh()
    prompt_chars = len(prompts[0]) if prompts else 0
    assert refused, f"model received {prompt_chars} characters"
    assert prompts == []
    assert intake.summary is None


def test_summary_prompt_is_not_built_from_an_oversized_answer():
    intake = SimpleIncompleteIntakeFactory.build().save()
    answer = "I" * (MAX_INTAKE_ANSWER_CHARS + 1)
    _answered_for_summary(intake, answer)

    try:
        prompt = intake_summarize.generate_prompt(intake)
    except Exception:
        prompt = None

    prompt_chars = len(prompt) if isinstance(prompt, str) else 0
    assert prompt is None, f"built a prompt of {prompt_chars} characters"


def test_local_summary_fallback_does_not_keep_an_oversized_answer(monkeypatch):
    monkeypatch.setattr(
        intake_summarize, "should_use_test_openai_fallback", lambda: True
    )
    intake = SimpleIncompleteIntakeFactory.build().save()
    answer = "J" * (MAX_INTAKE_ANSWER_CHARS + 1)
    _answered_for_summary(intake, answer)

    try:
        intake_summarize.perform(intake.id)
    except Exception:
        refused = True
    else:
        refused = False

    intake.refresh()
    summary_chars = len(intake.summary or "")
    assert refused, f"stored a summary of {summary_chars} characters"
    assert intake.summary is None
