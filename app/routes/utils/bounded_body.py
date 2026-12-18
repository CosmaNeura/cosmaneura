"""
Route class that refuses a request body over a fixed size while it is received.

FastAPI reads the whole body before dependencies or validators run, and
Starlette joins every received chunk with no ceiling. Counting bytes in
`receive` stops an oversized body, including a chunked one without a
Content-Length, before it is assembled.
"""

from collections.abc import Callable, Coroutine
from typing import Any, ClassVar

from fastapi import HTTPException, Request, Response, status
from fastapi.routing import APIRoute
from starlette.types import Message, Receive

REQUEST_BODY_TOO_LARGE = "Request body too large"


def _too_large() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail=REQUEST_BODY_TOO_LARGE,
    )


def _bounded_receive(receive: Receive, max_body_bytes: int) -> Receive:
    received = 0

    async def bounded() -> Message:
        nonlocal received
        message = await receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > max_body_bytes:
                raise _too_large()
        return message

    return bounded


class BoundedBodyRoute(APIRoute):
    max_body_bytes: ClassVar[int]

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        max_body_bytes = self.max_body_bytes

        async def bounded_handler(request: Request) -> Response:
            for declared in request.headers.getlist("content-length"):
                if declared.strip().isdigit() and int(declared) > max_body_bytes:
                    raise _too_large()
            bounded = Request(
                request.scope, _bounded_receive(request.receive, max_body_bytes)
            )
            return await handler(bounded)

        return bounded_handler


def bounded_body_route(max_body_bytes: int) -> type[APIRoute]:
    return type(
        f"BoundedBodyRoute{max_body_bytes}",
        (BoundedBodyRoute,),
        {"max_body_bytes": max_body_bytes},
    )
