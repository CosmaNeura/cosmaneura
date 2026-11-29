"""
Public, unauthenticated API endpoints for the chat interface.
"""

from typing import Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.types import Message, Receive, Scope, Send
from typeid import TypeID
from typeid.errors import TypeIDException

import app.commands.intake.chat
import app.commands.intake.create
from app.routes.dependencies.view_as import deny_view_as_browser_activity
from app.routes.errors import EarlyResponseException
from app.services.doctor_access import doctor_access_in_force

from activemodel.session_manager import aglobal_session, get_session
from app.models.ai_visit_transcript import PydanticBaseModel
from app.models.doctor import Doctor
from app.models.intake.intake import (
    Intake,
    IntakeAnswerTooLong,
    IntakeSchemaQuestion,
    ensure_intake_answer_bounded,
)
from sqlalchemy.exc import NoResultFound
from sqlmodel import Session, select

# Room for a maximum-length answer, the expected question, JSON escaping, and
# the envelope. FastAPI buffers the whole body before any dependency runs, so
# the limit is enforced on the ASGI receive channel.
MAX_INTAKE_REQUEST_BYTES = 32 * 1024


def _too_large() -> HTTPException:
    return HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)


class BoundedIntakeChatRoute(APIRoute):
    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().handle(scope, receive, send)
            return

        for name, value in scope["headers"]:
            if name.lower() != b"content-length":
                continue
            if not value.isdigit():
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
            if int(value) > MAX_INTAKE_REQUEST_BYTES:
                raise _too_large()

        received = 0

        async def bounded_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_INTAKE_REQUEST_BYTES:
                    raise _too_large()
            return message

        await super().handle(scope, bounded_receive, send)


chat_api_app = APIRouter(
    route_class=BoundedIntakeChatRoute,
    prefix="/external/chat",
    dependencies=[
        # NOTE this line could not be more important, look at the underlying implementation!
        Depends(aglobal_session),
        # Opaque patient intake links are interactive and can append PHI.
        # They must not be usable from an active support view-as browser.
        Depends(deny_view_as_browser_activity),
    ],
)


def process_intake(intake_id: str = Path(title="Intake ID")) -> Intake | JSONResponse:
    try:
        normalized_intake_id = TypeID.from_string(intake_id)
        intake = Intake.one(normalized_intake_id)
    except (TypeIDException, NoResultFound):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
        )

    doctor = Doctor.get(id=intake.doctor_id)
    if doctor is None or not doctor_access_in_force(doctor):
        # The opaque intake URL is a bearer credential. Return the same
        # response as an unknown token after offboarding so it cannot be used
        # to read or append PHI.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    if intake.is_processing():
        raise EarlyResponseException(
            data=ChatResponse(
                question=None,
                status="in_progress",
            ),
        )

    if intake.appointment.is_expired() or intake.is_complete():
        raise EarlyResponseException(
            data=ChatResponse(
                question=None,
                status="completed",
            ),
        )

    return intake


class ChatInput(PydanticBaseModel):
    answer: str
    expected_question: str | None = None


class ChatResponse(PydanticBaseModel):
    question: str | None
    status: Literal["processing", "completed", "in_progress"]
    retry_safe: bool = True


@chat_api_app.get("/intake/{intake_id}/question")
def get_last_question(
    request: Request, intake: Intake = Depends(process_intake)
) -> ChatResponse:
    "when returning to the page, return the last question without accepting any user input"
    chat = app.commands.intake.chat.perform(intake, None)
    assert chat

    return ChatResponse(question=chat.question, status="in_progress")


@chat_api_app.post("/intake/{intake_id}/question")
def get_next_question(
    request: Request, data: ChatInput, intake: Intake = Depends(process_intake)
) -> ChatResponse:
    try:
        ensure_intake_answer_bounded(data.answer)
    except IntakeAnswerTooLong:
        raise _too_large() from None

    # Refresh under the lock: a GET before retry is not an atomic comparison.
    # All public answer submissions share this lock, including legacy clients.
    with get_session() as managed:
        session = cast(Session, managed)
        locked = session.exec(
            select(Intake)
            .where(Intake.id == intake.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one()
        # Direct SQL refresh bypasses ActiveModel's Pydantic JSON conversion.
        locked.intake_questions = [
            IntakeSchemaQuestion.model_validate(question)
            for question in locked.intake_questions
        ]
        try:
            chat = app.commands.intake.chat.perform(
                locked, data.answer, expected_question=data.expected_question
            )
        except app.commands.intake.chat.IntakeAnswerConflict:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT) from None
        except IntakeAnswerTooLong:
            raise _too_large() from None

    return ChatResponse(
        question=chat and chat.question,
        status="completed" if not chat else "processing",
    )
