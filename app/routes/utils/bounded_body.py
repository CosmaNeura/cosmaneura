from collections.abc import Callable, Coroutine
from typing import Any, ClassVar

from fastapi import HTTPException, Request, Response, status
from fastapi.routing import APIRoute
from starlette.requests import ClientDisconnect
from starlette.types import Message


def _payload_too_large() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail="The request body is too large.",
    )


async def read_bounded_body(request: Request, max_body_bytes: int) -> bytes:
    lengths = request.headers.getlist("content-length")
    if len(lengths) > 1:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    if lengths:
        declared = lengths[0].strip()
        if not declared.isascii() or not declared.isdigit():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
        if int(declared) > max_body_bytes:
            raise _payload_too_large()

    body = bytearray()
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            raise ClientDisconnect()
        body.extend(message.get("body", b""))
        more_body = message.get("more_body", False)
        # Content-Length can be absent or understated, so count what arrives.
        # A body that has filled the limit and still has more pending cannot
        # fit, so stop before receiving another chunk.
        if len(body) > max_body_bytes or (more_body and len(body) >= max_body_bytes):
            raise _payload_too_large()
        if not more_body:
            return bytes(body)


class BoundedBodyRoute(APIRoute):
    """Read at most ``max_body_bytes`` before FastAPI parses the request.

    FastAPI buffers the whole body ahead of validation and dependencies, so
    field-level limits alone do not bound the memory a request can hold.
    """

    max_body_bytes: ClassVar[int]

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        max_body_bytes = self.max_body_bytes

        async def bounded_handler(request: Request) -> Response:
            body = await read_bounded_body(request, max_body_bytes)
            replayed = False

            async def replay() -> Message:
                nonlocal replayed
                if replayed:
                    return await request.receive()
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}

            return await handler(Request(request.scope, replay))

        return bounded_handler
