"""Default-off Scribe bridge inside the existing Core containers."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from typing import Any
from uuid import UUID

import httpx
import structlog
from fastapi import FastAPI
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

log = structlog.get_logger(__name__)

API_FLAG = "SCRIBE_BUNDLE_API_ENABLED"
WORKER_FLAG = "SCRIBE_BUNDLE_CAPTURED_WORKER_ENABLED"
PYTHON = "/opt/scribe/runtime/bin/python"
CHILD_SCRIPT = "/app/provider/core_bundle_child.py"
ORIGIN = "http://127.0.0.1:8021"
API_CONFIGURATION = "SCRIBE_BUNDLE_API_CONFIGURATION_JSON"
PROVIDER_CONFIGURATION = "COSMANEURA_SCRIBE_PROVIDER_CONFIGURATION_JSON"
PROVIDER_CONTRACT = "COSMANEURA_SCRIBE_PROVIDER_IMAGE_CONTRACT_SHA256"
WORKER_CONFIGURATIONS = {
    "speech": "SCRIBE_BUNDLE_SPEECH_CONFIGURATION_JSON",
    "translation": "SCRIBE_BUNDLE_TRANSLATION_CONFIGURATION_JSON",
}
_AZURE_ENV = {
    "IDENTITY_ENDPOINT",
    "IDENTITY_HEADER",
    "IDENTITY_SERVER_THUMBPRINT",
    "IMDS_ENDPOINT",
}
_HOP_HEADERS = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"trailer",
    b"transfer-encoding",
    b"upgrade",
}
_SCRIBE_PREFIXES = (
    "/provider/v1/",
    "/v1/sessions",
    "/v1/captured-sessions",
    "/v1/consents",
    "/v1/external-transcript-sessions",
    "/v1/audio-encryption-key",
    "/v1/diagnostics/token",
)
_PROVIDER_PREFIX = "/provider/v1/"
_PRODUCTION_PROFILES = {
    "core-production-organization-v1",
    "core-production-personal-v1",
}
_WORKFLOW_ROLE = "Scribe.Workflow.Access"
# The receiver's largest action limit (capture-operations) and Core's largest
# Scribe workflow contract, each with envelope slack. Bodies are read in full
# before a child connection is taken, so these also bound gateway memory.
_PROVIDER_BODY_LIMIT = 4_194_304 + 65_536
_WORKFLOW_BODY_LIMIT = 32 * 1024 * 1024 + 65_536
_BEARER = re.compile(rb"Bearer ([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")
_SESSION_ID = re.compile(r"sess_[A-Za-z0-9_]{1,250}")
_TRUE = {"1", "on", "t", "true", "y", "yes"}
_KEY_REFRESH_SECONDS = 30.0
_KEY_MAX_AGE_SECONDS = 600.0
_KEY_SET_LIMIT = 65_536


class BundleUnavailable(RuntimeError):
    """Content-free bridge failure; provider/configuration errors never escape."""


class _KeysUnavailable(Exception):
    pass


class _SigningKeys:
    """Published RS256 keys with at most one fetch per refresh interval.

    A token naming an unknown key id can trigger a refresh, but never more than
    one per interval regardless of request volume, so anonymous callers cannot
    turn verification into outbound fetches.
    """

    def __init__(self, url: str):
        self.url = url
        self.keys: dict[str, Any] = {}
        self.loaded = False
        self.fetched_at = float("-inf")
        self.attempted_at = float("-inf")
        self.lock = asyncio.Lock()

    def _wanted(self, kid: str) -> bool:
        fresh = time.monotonic() - self.fetched_at < _KEY_MAX_AGE_SECONDS
        return (kid not in self.keys or not fresh) and (
            time.monotonic() - self.attempted_at >= _KEY_REFRESH_SECONDS
        )

    async def get(self, kid: str, client: httpx.AsyncClient) -> Any | None:
        if self._wanted(kid):
            async with self.lock:
                if self._wanted(kid):
                    self.attempted_at = time.monotonic()
                    with suppress(Exception):
                        self.keys = await self._fetch(client)
                        self.loaded = True
                        self.fetched_at = time.monotonic()
        if not self.loaded:
            raise _KeysUnavailable
        return self.keys.get(kid)

    async def _fetch(self, client: httpx.AsyncClient) -> dict[str, Any]:
        import jwt

        async with client.stream("GET", self.url) as response:
            if response.status_code != 200:
                raise ValueError
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > _KEY_SET_LIMIT:
                    raise ValueError
        keys: dict[str, Any] = {}
        for value in json.loads(bytes(raw))["keys"]:
            if (
                isinstance(value, dict)
                and value.get("kty") == "RSA"
                and value.get("use", "sig") == "sig"
                and isinstance(value.get("kid"), str)
            ):
                keys[value["kid"]] = jwt.PyJWK(value, algorithm="RS256").key
        return keys


class CaptureCredentials:
    """Verify, from headers alone, the one credential the child accepts per path.

    ``/provider/v1/`` takes the configured Clerk session token; ``/v1/`` takes
    the Entra app token of the trusted platform client with the workflow role.
    Both policies come from the configuration handed to the child, and the
    child still enforces its own complete authorization. Missing or invalid
    configuration accepts nothing.
    """

    def __init__(
        self,
        *,
        clerk_issuer: str | None = None,
        clerk_audience: str | None = None,
        entra_tenant_id: str | None = None,
        workflow_audience: str | None = None,
        platform_client_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.clerk_issuer = clerk_issuer
        self.clerk_audience = clerk_audience
        self.entra_tenant_id = entra_tenant_id
        self.workflow_audience = workflow_audience
        self.platform_client_id = platform_client_id
        self.transport = transport
        self.client: httpx.AsyncClient | None = None
        self.clerk_keys = (
            _SigningKeys(clerk_issuer + "/.well-known/jwks.json")
            if clerk_issuer
            else None
        )
        self.entra_keys = (
            _SigningKeys(
                f"https://login.microsoftonline.com/{entra_tenant_id}/discovery/v2.0/keys"
            )
            if entra_tenant_id and workflow_audience and platform_client_id
            else None
        )

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, str] | None = None
    ) -> CaptureCredentials:
        source = os.environ if environment is None else environment
        values: dict[str, Any] = {}
        with suppress(Exception):
            receiver = json.loads(source.get(PROVIDER_CONFIGURATION, ""))
            production = receiver["production"]
            issuer = production["issuer"]
            audience = production.get("audience")
            if (
                receiver.get("enabled") is True
                and receiver.get("profile") in _PRODUCTION_PROFILES
                and isinstance(issuer, str)
                and re.fullmatch(r"https://[a-z0-9.-]+", issuer)
                and (audience is None or isinstance(audience, str))
            ):
                values.update(clerk_issuer=issuer, clerk_audience=audience)
        with suppress(Exception):
            api = json.loads(source.get(API_CONFIGURATION, ""))
            settings = api["environment"]
            if (
                api.get("enabled") is True
                and str(
                    settings["COSMANEURA_SCRIBE_WORKFLOW_AUTHENTICATION_ENABLED"]
                ).lower()
                in _TRUE
            ):
                audience = settings["COSMANEURA_SCRIBE_WORKFLOW_API_AUDIENCE"]
                UUID(audience)
                values.update(
                    entra_tenant_id=str(
                        UUID(settings["COSMANEURA_SCRIBE_ENTRA_TENANT_ID"])
                    ),
                    workflow_audience=audience,
                    platform_client_id=str(
                        UUID(settings["COSMANEURA_SCRIBE_TRUSTED_PLATFORM_CLIENT_ID"])
                    ),
                )
        return cls(**values)

    def _client(self) -> httpx.AsyncClient:
        if self.client is None:
            self.client = httpx.AsyncClient(
                timeout=5,
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
                transport=self.transport,
            )
        return self.client

    async def aclose(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            await client.aclose()

    async def verify(self, path: str, authorization: bytes) -> int | None:
        """Return ``None`` for a verified credential, else the refusal status."""
        import jwt

        match = _BEARER.fullmatch(authorization) if len(authorization) <= 8200 else None
        provider = path.startswith(_PROVIDER_PREFIX)
        keys = self.clerk_keys if provider else self.entra_keys
        if match is None or keys is None:
            return 401
        token = match.group(1).decode("ascii")
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str):
                return 401
            key = await keys.get(kid, self._client())
            if key is None:
                return 401
            if provider:
                assert self.clerk_issuer is not None
                claims = jwt.decode(
                    token,
                    key,
                    algorithms=["RS256"],
                    issuer=self.clerk_issuer,
                    audience=self.clerk_audience,
                    leeway=10,
                    options={
                        "require": ["exp", "iss", "sub"],
                        "verify_aud": self.clerk_audience is not None,
                    },
                )
            else:
                claims = jwt.decode(
                    token,
                    key,
                    algorithms=["RS256"],
                    options={
                        "require": ["exp", "iat", "sub"],
                        "verify_aud": False,
                        "verify_iss": False,
                    },
                )
        except _KeysUnavailable:
            return 503
        except Exception:  # noqa: BLE001 - every malformed token is one refusal
            return 401
        if provider:
            sid = claims.get("sid")
            if (
                not isinstance(claims.get("sub"), str)
                or not claims["sub"]
                or not isinstance(sid, str)
                or _SESSION_ID.fullmatch(sid) is None
            ):
                return 401
            return None
        roles = claims.get("roles")
        if (
            claims.get("ver") != "2.0"
            or claims.get("iss")
            != f"https://login.microsoftonline.com/{self.entra_tenant_id}/v2.0"
            or claims.get("aud") != self.workflow_audience
            or claims.get("tid") != self.entra_tenant_id
        ):
            return 401
        if (
            claims.get("idtyp") != "app"
            or claims.get("azp") != self.platform_client_id
            or not isinstance(roles, list)
            or _WORKFLOW_ROLE not in roles
        ):
            return 403
        return None


def _refusal(status: int) -> Response:
    headers = {"Cache-Control": "no-store", "Connection": "close"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return Response(status_code=status, headers=headers)


def enabled(flag: str, environment: Mapping[str, str] | None = None) -> bool:
    value = (os.environ if environment is None else environment).get(flag, "false")
    if value not in {"false", "true"}:
        raise BundleUnavailable("scribe_core_bundle_flag_invalid")
    return value == "true"


def child_environment(
    role: str, environment: Mapping[str, str] | None = None
) -> dict[str, str]:
    source = os.environ if environment is None else environment
    output = {key: source[key] for key in _AZURE_ENV if key in source}
    output.update(
        PATH="/opt/scribe/runtime/bin:/usr/bin:/bin",
        PYTHONPATH="/app/provider/identity-source:/app/provider",
        PYTHONUNBUFFERED="1",
        PYTHONDONTWRITEBYTECODE="1",
        AZURE_TOKEN_CREDENTIALS="ManagedIdentityCredential",
    )
    if role == "api":
        for key in (API_CONFIGURATION, PROVIDER_CONFIGURATION, PROVIDER_CONTRACT):
            value = source.get(key, "")
            if not value or len(value.encode()) > 32_768:
                raise BundleUnavailable("scribe_core_bundle_configuration_unavailable")
            output[key] = value
    elif role in WORKER_CONFIGURATIONS:
        value = source.get(WORKER_CONFIGURATIONS[role], "")
        if not value or len(value.encode()) > 32_768:
            raise BundleUnavailable("scribe_core_bundle_configuration_unavailable")
        output["SCRIBE_BUNDLE_WORKER_CONFIGURATION_JSON"] = value
    else:
        raise BundleUnavailable("scribe_core_bundle_target_unavailable")
    return output


def scribe_path(path: str) -> bool:
    return any(
        path == prefix
        or path.startswith(prefix if prefix.endswith("/") else prefix + "/")
        for prefix in _SCRIBE_PREFIXES
    )


async def stop_child(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            await asyncio.to_thread(process.wait, timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            await asyncio.to_thread(process.wait)


class CoreBundleGateway:
    def __init__(self, core: FastAPI, credentials: CaptureCredentials | None = None):
        self.core = core
        self.credentials = credentials or CaptureCredentials.from_environment()
        self.client: httpx.AsyncClient | None = None
        self.process: subprocess.Popen[bytes] | None = None

        @asynccontextmanager
        async def lifespan(_: FastAPI):
            async with core.router.lifespan_context(core):
                # uvloop rejects asyncio's user/group subprocess options.
                # The stdlib path retains the same OS-enforced identity drop
                # used by the existing captured workers, independent of loop.
                # Capture the child before a cancellation point can orphan it;
                # all process waits remain outside the event-loop thread.
                #
                # Uvicorn runs lifespan before bind_socket. Waiting here for the
                # Scribe child therefore leaves :80 closed (started=false) while
                # Core /healthcheck could already serve. Spawn best-effort, yield
                # immediately, and attach the child client only after health;
                # scribe routes already return 503 until then.
                #
                # child_environment("api") raises BundleUnavailable on bad
                # config — catch it with OSError so lifespan still yields and
                # :80 binds; Scribe stays 503 with a type-only log line.
                process: subprocess.Popen[bytes] | None
                try:
                    process = subprocess.Popen(  # noqa: ASYNC220
                        [PYTHON, CHILD_SCRIPT, "api"],
                        env=child_environment("api"),
                        cwd="/opt/scribe",
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        user=10001,
                        group=10001,
                    )
                except (OSError, BundleUnavailable) as exc:
                    log.warning(
                        "scribe_core_bundle_spawn_failed",
                        exception_type=type(exc).__name__,
                    )
                    process = None
                self.process = process
                try:
                    async with httpx.AsyncClient(
                        base_url=ORIGIN,
                        timeout=60,
                        trust_env=False,
                        follow_redirects=False,
                        limits=httpx.Limits(
                            max_connections=4, max_keepalive_connections=2
                        ),
                    ) as client:

                        async def bring_up() -> None:
                            if process is None:
                                return
                            try:
                                while True:
                                    exit_code = process.poll()
                                    if exit_code is not None:
                                        log.warning(
                                            "scribe_core_bundle_child_exited",
                                            exit_code=exit_code,
                                        )
                                        return
                                    try:
                                        response = await client.get(
                                            "/__core_bundle_health", timeout=0.2
                                        )
                                        if response.status_code == 204:
                                            self.client = client
                                            log.info("scribe_core_bundle_child_healthy")
                                            return
                                    except httpx.HTTPError:
                                        pass
                                    await asyncio.sleep(0.1)
                            except Exception as exc:  # noqa: BLE001 - keep Core up
                                log.warning(
                                    "scribe_core_bundle_bring_up_failed",
                                    exception_type=type(exc).__name__,
                                )

                        ready = asyncio.create_task(bring_up())
                        try:
                            yield
                        finally:
                            ready.cancel()
                            with suppress(asyncio.CancelledError):
                                await ready
                finally:
                    self.client = None
                    self.process = None
                    if process is not None:
                        await stop_child(process)
                    await self.credentials.aclose()

        self.lifecycle = FastAPI(
            lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.lifecycle(scope, receive, send)
        elif not scribe_path(scope.get("path", "")):
            await self.core(scope, receive, send)
        elif scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
        elif (
            self.client is None
            or self.process is None
            or self.process.poll() is not None
        ):
            await Response(status_code=503, headers={"Cache-Control": "no-store"})(
                scope, receive, send
            )
        else:
            await self.forward(scope, receive, send)

    async def forward(self, scope: Scope, receive: Receive, send: Send) -> None:
        client = self.client
        if client is None:
            raise BundleUnavailable("scribe_core_bundle_unavailable")
        headers = list(scope.get("headers", []))
        # Preserve human/workload/origin/ACA provenance headers byte for byte.
        # HTTP hop headers and their declared connection options never cross.
        excluded = set(_HOP_HEADERS)
        for key, value in headers:
            if key.lower() == b"connection":
                excluded.update(token.strip().lower() for token in value.split(b","))
        if excluded & {
            b"authorization",
            b"origin",
            b"host",
            b"x-cosmaneura-workload-authorization",
            b"x-forwarded-host",
            b"x-forwarded-proto",
            b"x-forwarded-for",
        }:
            await _refusal(400)(scope, receive, send)
            return
        headers = [
            (key, value) for key, value in headers if key.lower() not in excluded
        ]

        # Absolute origin is fixed. Raw path/query supply no scheme, host or
        # port; never use URL joining with a caller-selected relative URL. A
        # target httpx would rewrite (dot segments) is refused so the path whose
        # credential is checked below is exactly the path the child routes.
        path = scope["path"]
        raw_path = scope.get("raw_path", path.encode())
        query = scope.get("query_string", b"")
        target = raw_path + (b"?" + query if query else b"")
        try:
            url = httpx.URL(ORIGIN).copy_with(raw_path=target)
        except Exception:  # noqa: BLE001 - malformed targets are one refusal
            url = None
        if url is None or url.raw_path != target:
            await _refusal(400)(scope, receive, send)
            return

        # Verified before the body is read or a child connection is taken; the
        # exact header bytes checked here are the ones forwarded.
        authorization = [
            value for key, value in headers if key.lower() == b"authorization"
        ]
        refused = (
            await self.credentials.verify(path, authorization[0])
            if len(authorization) == 1
            else 401
        )
        if refused is None and path.startswith(_PROVIDER_PREFIX):
            refused = None if scope["method"] == "POST" else 405
        if refused is not None:
            await _refusal(refused)(scope, receive, send)
            return

        limit = (
            _PROVIDER_BODY_LIMIT
            if path.startswith(_PROVIDER_PREFIX)
            else _WORKFLOW_BODY_LIMIT
        )
        lengths = [value for key, value in headers if key.lower() == b"content-length"]
        if len(lengths) > 1 or (
            lengths and (not lengths[0].isdigit() or len(lengths[0]) > 12)
        ):
            await _refusal(400)(scope, receive, send)
            return
        if lengths and int(lengths[0]) > limit:
            await _refusal(413)(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            body.extend(message.get("body", b""))
            if len(body) > limit:
                await _refusal(413)(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        headers = [
            (key, value) for key, value in headers if key.lower() != b"content-length"
        ]

        started = False
        try:
            async with client.stream(
                scope["method"],
                url,
                headers=headers,
                content=bytes(body),
                timeout=100
                if path
                in {"/provider/v1/capture-admissions", "/provider/v1/capture-notes"}
                else 60,
            ) as response:
                await send(
                    {
                        "type": "http.response.start",
                        "status": response.status_code,
                        "headers": [
                            (key, value)
                            for key, value in response.headers.raw
                            if key.lower() not in _HOP_HEADERS
                        ],
                    }
                )
                started = True
                async for chunk in response.aiter_raw():
                    await send(
                        {"type": "http.response.body", "body": chunk, "more_body": True}
                    )
                await send(
                    {"type": "http.response.body", "body": b"", "more_body": False}
                )
        except (httpx.HTTPError, BundleUnavailable):
            if started:
                raise BundleUnavailable(
                    "scribe_core_bundle_response_unavailable"
                ) from None
            await Response(status_code=503, headers={"Cache-Control": "no-store"})(
                scope, receive, send
            )


def create_app() -> ASGIApp:
    from app.server import api_app

    return CoreBundleGateway(api_app) if enabled(API_FLAG) else api_app


def perform_captured_pickup() -> str:
    if not enabled(WORKER_FLAG):
        return "disabled"
    try:
        # One metadata-only, fixed-name lock in the existing Core Redis service.
        # Durable Scribe SQL claims still fence every selected recording.
        from app.configuration.redis import get_redis

        with get_redis().lock(
            "scribe-core-captured-pickup-v1", timeout=390, blocking=False
        ):
            for stage in ("speech", "translation"):
                process = subprocess.Popen(
                    [PYTHON, CHILD_SCRIPT, stage],
                    env=child_environment(stage),
                    cwd="/opt/scribe",
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    user=10001,
                    group=10001,
                )
                try:
                    if process.wait(timeout=180) != 0:
                        raise BundleUnavailable("scribe_core_bundle_worker_unavailable")
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
        return "completed"
    except Exception:  # noqa: BLE001 - provider/config errors contain protected values
        return "unavailable"


def register_schedule(schedule: dict[str, Any]) -> None:
    if enabled(WORKER_FLAG):
        schedule["scribe_core_captured_pickup"] = {
            "task": "app.jobs.scribe_captured.perform",
            "schedule": 60.0,
            "options": {"expires": 60},
        }
