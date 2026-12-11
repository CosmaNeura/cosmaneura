"""
Request body ceilings for routers whose bodies come from outside callers.

FastAPI buffers and parses a route's body before it resolves dependencies, so an
authentication dependency cannot stop an oversized body. The limit has to sit in
the route's ASGI handler, ahead of `Request.body()`.
"""

from fastapi import HTTPException, status
from fastapi.routing import APIRoute
from starlette.datastructures import Headers
from starlette.types import Message, Receive, Scope, Send

BODY_TOO_LARGE_DETAIL = "Request body too large"


def _body_too_large() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail=BODY_TOO_LARGE_DETAIL,
    )


def _declared_length(scope: Scope) -> int | None:
    value = Headers(scope=scope).get("content-length")
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def bounded_body_route(max_body_bytes: int) -> type[APIRoute]:
    """Route class that refuses request bodies larger than `max_body_bytes`."""

    class BoundedBodyRoute(APIRoute):
        async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await super().handle(scope, receive, send)
                return

            declared = _declared_length(scope)
            if declared is not None and declared > max_body_bytes:
                raise _body_too_large()

            # Content-Length is advisory; count what is actually delivered.
            received = 0

            async def bounded_receive() -> Message:
                nonlocal received
                message = await receive()
                if message["type"] == "http.request":
                    received += len(message.get("body", b""))
                    if received > max_body_bytes:
                        # FastAPI re-raises HTTPException from its body reader
                        # instead of converting it into a generic 400.
                        raise _body_too_large()
                return message

            await super().handle(scope, bounded_receive, send)

    return BoundedBodyRoute
