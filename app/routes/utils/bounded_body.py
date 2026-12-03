"""Refuse an oversized request body before FastAPI buffers and parses it."""

from typing import ClassVar

from fastapi import HTTPException, status
from fastapi.routing import APIRoute
from starlette.types import Message, Receive, Scope, Send

from app.routes.webhooks import MAX_WEBHOOK_BODY_BYTES


class BoundedBodyRoute(APIRoute):
    """Read at most ``max_body_bytes`` before the route's body parsing runs.

    FastAPI reads the whole body before any dependency, so a cap enforced in a
    dependency or the endpoint (including authentication) comes too late.
    ``handle`` runs once the route matches and before that read.
    """

    max_body_bytes: ClassVar[int] = MAX_WEBHOOK_BODY_BYTES

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().handle(scope, receive, send)
            return

        limit = self.max_body_bytes
        declared = [
            value
            for name, value in scope["headers"]
            if name.lower() == b"content-length"
        ]
        if len(declared) > 1 or (declared and not declared[0].isdigit()):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Content-Length",
            )
        if declared:
            significant = declared[0].lstrip(b"0") or b"0"
            if len(significant) > len(str(limit)) or int(significant) > limit:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Request body too large",
                )

        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(chunk) > limit - len(body):
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Request body too large",
                )
            body.extend(chunk)
            more_body = message.get("more_body", False)

        buffered: Message | None = {
            "type": "http.request",
            "body": bytes(body),
            "more_body": False,
        }

        async def replay() -> Message:
            nonlocal buffered
            if buffered is not None:
                message, buffered = buffered, None
                return message
            return await receive()

        await super().handle(scope, replay, send)
