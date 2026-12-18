"""Offline existing-container bridge checks; no Core setup, Redis or SDK call."""

import asyncio
import importlib.util
import json
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

spec = importlib.util.spec_from_file_location(
    "tested_scribe_bundle", Path(__file__).parents[2] / "app/scribe_bundle.py"
)
assert spec and spec.loader
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


def environment():
    return {
        bundle.API_CONFIGURATION: "{}",
        bundle.PROVIDER_CONFIGURATION: "{}",
        bundle.PROVIDER_CONTRACT: "a" * 64,
        "DATABASE_URL": "must-never-cross",
        "CLERK_SECRET_KEY": "must-never-cross",
        "AZURE_CLIENT_SECRET": "must-never-cross",
        "IDENTITY_ENDPOINT": "container-managed-identity",
        "IDENTITY_HEADER": "container-header",
        bundle.WORKER_CONFIGURATIONS["speech"]: "speech-config",
        bundle.WORKER_CONFIGURATIONS["translation"]: "translation-config",
    }


CLERK_ISSUER = "https://clerk.synthetic.invalid"
TENANT = str(uuid4())
AUDIENCE = str(uuid4())
PLATFORM = str(uuid4())


@pytest.fixture
def signer():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    published = [
        json.loads(RSAAlgorithm.to_jwk(key.public_key()))
        | {"kid": "synthetic-key", "use": "sig", "alg": "RS256"}
    ]
    state = SimpleNamespace(fetches=[], status=200)

    def keys(request):
        state.fetches.append(str(request.url))
        return httpx.Response(state.status, json={"keys": published})

    credentials = bundle.CaptureCredentials(
        clerk_issuer=CLERK_ISSUER,
        entra_tenant_id=TENANT,
        workflow_audience=AUDIENCE,
        platform_client_id=PLATFORM,
        transport=httpx.MockTransport(keys),
    )

    def sign(claims, changes, kid, signing_key):
        claims = {**claims, **changes}
        return jwt.encode(
            {k: v for k, v in claims.items() if v is not None},
            signing_key or key,
            algorithm="RS256",
            headers={"kid": kid},
        )

    def clerk(kid="synthetic-key", signing_key=None, **changes):
        now = int(time.time())
        claims = {
            "iss": CLERK_ISSUER,
            "sub": "user_synthetic",
            "sid": "sess_synthetic",
            "iat": now,
            "nbf": now,
            "exp": now + 60,
        }
        return sign(claims, changes, kid, signing_key)

    def entra(kid="synthetic-key", signing_key=None, **changes):
        now = int(time.time())
        claims = {
            "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
            "aud": AUDIENCE,
            "tid": TENANT,
            "azp": PLATFORM,
            "idtyp": "app",
            "ver": "2.0",
            "roles": ["Scribe.Workflow.Access"],
            "sub": "synthetic-platform",
            "iat": now,
            "nbf": now,
            "exp": now + 300,
        }
        return sign(claims, changes, kid, signing_key)

    state.credentials = credentials
    state.clerk = clerk
    state.entra = entra
    return state


def _forwarding_gateway(credentials, calls):
    async def reply(request):
        calls.append((request.method, request.url.raw_path, await request.aread()))
        return httpx.Response(204, stream=httpx.ByteStream(b""))

    gateway = bundle.CoreBundleGateway(FastAPI(), credentials)
    gateway.process = SimpleNamespace(poll=lambda: None)
    gateway.client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    return gateway


async def _asgi(gateway, method, path, headers, chunks=(b"",), raw_path=None):
    messages = [
        {"type": "http.request", "body": chunk, "more_body": i < len(chunks) - 1}
        for i, chunk in enumerate(chunks)
    ]
    sent = []

    async def receive():
        if messages:
            return messages.pop(0)
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    await gateway(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": raw_path or path.encode(),
            "query_string": b"",
            "headers": headers,
        },
        receive,
        send,
    )
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], dict(start["headers"])


def _bearer(token):
    return [(b"authorization", b"Bearer " + token.encode())]


def test_disabled_flags_and_schedule_are_unchanged():
    assert not bundle.enabled(bundle.API_FLAG, {})
    assert not bundle.enabled(bundle.WORKER_FLAG, {})
    schedule = {"existing": {"task": "unchanged", "schedule": 17}}
    before = repr(schedule)
    bundle.register_schedule(schedule)
    assert repr(schedule) == before


@pytest.mark.parametrize("value", ["", "1", "yes", "TRUE"])
def test_malformed_flags_fail(value):
    with pytest.raises(bundle.BundleUnavailable):
        bundle.enabled(bundle.API_FLAG, {bundle.API_FLAG: value})


@pytest.mark.parametrize("role", ["api", "speech", "translation"])
def test_child_environment_separates_core_secrets_and_stage_configuration(role):
    values = bundle.child_environment(role, environment())
    assert (
        not {"DATABASE_URL", "CLERK_SECRET_KEY", "AZURE_CLIENT_SECRET"} & values.keys()
    )
    assert values["AZURE_TOKEN_CREDENTIALS"] == "ManagedIdentityCredential"
    assert values["IDENTITY_HEADER"] == "container-header"
    if role != "api":
        assert values["SCRIBE_BUNDLE_WORKER_CONFIGURATION_JSON"] == role + "-config"
        assert bundle.API_CONFIGURATION not in values


def test_no_sibling_or_foreign_paths_are_claimed():
    assert bundle.scribe_path("/provider/v1/catalog")
    assert bundle.scribe_path("/v1/sessions/one/transcript")
    assert not bundle.scribe_path("/v1/sessions-other")
    assert not bundle.scribe_path("/external/v1/intake")
    assert not bundle.scribe_path("/service/v1/agent/scribe/provider-context")
    assert not bundle.scribe_path("/__core_bundle_health")


@pytest.mark.asyncio
async def test_original_core_middleware_and_routes_receive_non_scribe_requests():
    core = FastAPI()

    @core.middleware("http")
    async def marker(request, call_next):
        response = await call_next(request)
        response.headers["X-Core-Middleware"] = "original"
        return response

    @core.get("/healthcheck")
    def health():
        return {"core": True}

    gateway = bundle.CoreBundleGateway(core)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway), base_url="https://core.example"
    ) as client:
        response = await client.get("/healthcheck")
    assert (
        response.status_code == 200
        and response.headers["x-core-middleware"] == "original"
    )


@pytest.mark.asyncio
async def test_tokens_origin_path_stream_and_core_denial_remain_separate(signer):
    token = signer.clerk()
    calls = []
    core_calls = []
    core = FastAPI()

    @core.post("/provider/v1/catalog")
    def fallback():
        core_calls.append(True)

    async def reply(request):
        calls.append((str(request.url), request.headers, await request.aread()))

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"denied"

        return httpx.Response(
            403, stream=Stream(), headers={"Cache-Control": "no-store"}
        )

    gateway = bundle.CoreBundleGateway(core, signer.credentials)
    gateway.process = SimpleNamespace(poll=lambda: None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as child:
        gateway.client = child
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway), base_url="https://core.example"
        ) as client:
            response = await client.post(
                "/provider/v1/catalog?nonce=one",
                content=b"closed-body",
                headers={
                    "Authorization": "Bearer " + token,
                    "X-Cosmaneura-Workload-Authorization": "Bearer workload",
                    "Origin": "cosmaneura-scribe://native",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "core.example",
                },
            )
    assert (
        response.status_code == 403 and response.content == b"denied" and not core_calls
    )
    url, headers, body = calls[0]
    assert (
        url == bundle.ORIGIN + "/provider/v1/catalog?nonce=one"
        and body == b"closed-body"
    )
    assert (
        headers["authorization"] == "Bearer " + token
        and headers["x-cosmaneura-workload-authorization"] == "Bearer workload"
    )
    assert headers["host"] == "core.example" and headers["x-forwarded-proto"] == "https"


@pytest.mark.asyncio
async def test_connection_cannot_remove_authority_headers():
    gateway = bundle.CoreBundleGateway(FastAPI())
    gateway.process = SimpleNamespace(poll=lambda: None)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("no child call"))
    ) as child:
        gateway.client = child
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway), base_url="https://core.example"
        ) as client:
            response = await client.post(
                "/provider/v1/catalog", headers={"Connection": "Authorization"}
            )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_each_path_family_accepts_only_its_own_verified_credential(signer):
    calls = []
    gateway = _forwarding_gateway(signer.credentials, calls)
    clerk, entra = _bearer(signer.clerk()), _bearer(signer.entra())
    assert (await _asgi(gateway, "POST", "/v1/sessions", entra))[0] == 204
    assert (await _asgi(gateway, "POST", "/provider/v1/catalog", clerk))[0] == 204
    assert (await _asgi(gateway, "POST", "/v1/sessions", clerk))[0] == 401
    assert (await _asgi(gateway, "POST", "/provider/v1/catalog", entra))[0] == 401
    assert (await _asgi(gateway, "GET", "/provider/v1/catalog", clerk))[0] == 405
    assert (await _asgi(gateway, "POST", "/v1/sessions", clerk + entra))[0] == 401
    assert [call[:2] for call in calls] == [
        ("POST", b"/v1/sessions"),
        ("POST", b"/provider/v1/catalog"),
    ]
    assert len(signer.fetches) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "family,changes,status",
    [
        ("clerk", {"iss": "https://clerk.other.invalid"}, 401),
        ("clerk", {"sid": None}, 401),
        ("clerk", {"sid": "not-a-session"}, 401),
        ("clerk", {"exp": int(time.time()) - 60}, 401),
        ("clerk", {"kid": "unpublished-key"}, 401),
        ("entra", {"aud": str(uuid4())}, 401),
        ("entra", {"tid": str(uuid4())}, 401),
        ("entra", {"ver": "1.0"}, 401),
        ("entra", {"iss": f"https://sts.windows.net/{TENANT}/"}, 401),
        ("entra", {"exp": int(time.time()) - 60}, 401),
        ("entra", {"azp": str(uuid4())}, 403),
        ("entra", {"idtyp": None}, 403),
        ("entra", {"roles": ["AgentApi.Access"]}, 403),
    ],
)
async def test_every_claim_and_signature_check_refuses_before_the_child(
    signer, family, changes, status
):
    calls = []
    gateway = _forwarding_gateway(signer.credentials, calls)
    path = "/provider/v1/catalog" if family == "clerk" else "/v1/sessions"
    token = getattr(signer, family)(**changes)
    response_status, headers = await _asgi(gateway, "POST", path, _bearer(token))
    assert response_status == status and headers[b"connection"] == b"close"
    assert calls == []


@pytest.mark.asyncio
async def test_token_signed_by_an_unpublished_key_is_refused(signer):
    calls = []
    gateway = _forwarding_gateway(signer.credentials, calls)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for path, token in (
        ("/provider/v1/catalog", signer.clerk(signing_key=other)),
        ("/v1/sessions", signer.entra(signing_key=other)),
    ):
        assert (await _asgi(gateway, "POST", path, _bearer(token)))[0] == 401
    assert calls == []


@pytest.mark.asyncio
async def test_unknown_key_ids_refresh_published_keys_at_most_once(signer):
    gateway = _forwarding_gateway(signer.credentials, [])
    tokens = [signer.clerk(kid=f"attacker-{index}") for index in range(25)]
    results = await asyncio.gather(
        *(
            _asgi(gateway, "POST", "/provider/v1/catalog", _bearer(token))
            for token in tokens
        )
    )
    assert {status for status, _ in results} == {401}
    assert signer.fetches == [CLERK_ISSUER + "/.well-known/jwks.json"]


@pytest.mark.asyncio
async def test_unavailable_published_keys_fail_closed(signer):
    signer.status = 500
    calls = []
    gateway = _forwarding_gateway(signer.credentials, calls)
    token = signer.clerk()
    assert (await _asgi(gateway, "POST", "/provider/v1/catalog", _bearer(token)))[
        0
    ] == 503
    assert calls == []


@pytest.mark.asyncio
async def test_unconfigured_credentials_accept_nothing(signer):
    calls = []
    gateway = _forwarding_gateway(bundle.CaptureCredentials(), calls)
    assert (
        await _asgi(gateway, "POST", "/provider/v1/catalog", _bearer(signer.clerk()))
    )[0] == 401
    assert (await _asgi(gateway, "POST", "/v1/sessions", _bearer(signer.entra())))[
        0
    ] == 401
    assert calls == [] and signer.fetches == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_path",
    [
        b"/provider/v1/../../v1/sessions",
        b"/provider/v1/./catalog",
        b"/v1/sessions/../../provider/v1/catalog",
    ],
)
async def test_rewritten_targets_cannot_change_the_checked_path(signer, raw_path):
    calls = []
    gateway = _forwarding_gateway(signer.credentials, calls)
    path = raw_path.decode()
    token = signer.clerk() if path.startswith("/provider/v1/") else signer.entra()
    status, _ = await _asgi(gateway, "POST", path, _bearer(token), raw_path=raw_path)
    assert status == 400 and calls == []


@pytest.mark.asyncio
async def test_verified_body_is_capped_and_read_before_a_child_connection(
    signer, monkeypatch
):
    monkeypatch.setattr(bundle, "_PROVIDER_BODY_LIMIT", 16)
    calls = []
    gateway = _forwarding_gateway(signer.credentials, calls)
    clerk = _bearer(signer.clerk())
    declared = clerk + [(b"content-length", b"17")]
    assert (await _asgi(gateway, "POST", "/provider/v1/catalog", declared))[0] == 413
    streamed = await _asgi(
        gateway, "POST", "/provider/v1/catalog", clerk, chunks=(b"A" * 10, b"A" * 10)
    )
    assert streamed[0] == 413
    malformed = clerk + [(b"content-length", b"1"), (b"content-length", b"1")]
    assert (await _asgi(gateway, "POST", "/provider/v1/catalog", malformed))[0] == 400
    assert calls == []

    assert (
        await _asgi(
            gateway,
            "POST",
            "/provider/v1/catalog",
            clerk + [(b"content-length", b"16")],
            chunks=(b"A" * 8, b"B" * 8),
        )
    )[0] == 204
    assert calls == [("POST", b"/provider/v1/catalog", b"A" * 8 + b"B" * 8)]


@pytest.mark.asyncio
async def test_slow_verified_body_does_not_hold_a_child_connection(signer):
    calls = []
    gateway = _forwarding_gateway(signer.credentials, calls)
    release = asyncio.Event()
    messages = [{"type": "http.request", "body": b"first", "more_body": True}]
    sent = []

    async def receive():
        if messages:
            return messages.pop(0)
        await release.wait()
        return {"type": "http.request", "body": b"-last", "more_body": False}

    async def send(message):
        sent.append(message)

    task = asyncio.create_task(
        gateway(
            {
                "type": "http",
                "method": "POST",
                "path": "/provider/v1/catalog",
                "raw_path": b"/provider/v1/catalog",
                "query_string": b"",
                "headers": _bearer(signer.clerk()),
            },
            receive,
            send,
        )
    )
    await asyncio.sleep(0.2)
    assert calls == [] and sent == []
    release.set()
    await asyncio.wait_for(task, 2)
    assert calls == [("POST", b"/provider/v1/catalog", b"first-last")]
    assert sent[0]["status"] == 204


def test_credentials_follow_the_configuration_handed_to_the_child():
    receiver = {
        "enabled": True,
        "profile": "core-production-personal-v1",
        "production": {"issuer": CLERK_ISSUER, "audience": None},
    }
    api = {
        "enabled": True,
        "schema_version": 1,
        "environment": {
            "COSMANEURA_SCRIBE_WORKFLOW_AUTHENTICATION_ENABLED": "true",
            "COSMANEURA_SCRIBE_ENTRA_TENANT_ID": TENANT.upper(),
            "COSMANEURA_SCRIBE_WORKFLOW_API_AUDIENCE": AUDIENCE,
            "COSMANEURA_SCRIBE_TRUSTED_PLATFORM_CLIENT_ID": PLATFORM,
        },
    }
    configured = bundle.CaptureCredentials.from_environment(
        {
            bundle.PROVIDER_CONFIGURATION: json.dumps(receiver),
            bundle.API_CONFIGURATION: json.dumps(api),
        }
    )
    assert configured.clerk_issuer == CLERK_ISSUER
    assert configured.clerk_keys.url == CLERK_ISSUER + "/.well-known/jwks.json"
    assert (configured.entra_tenant_id, configured.workflow_audience) == (
        TENANT,
        AUDIENCE,
    )
    assert configured.platform_client_id == PLATFORM
    assert configured.entra_keys.url == (
        f"https://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys"
    )

    api["environment"]["COSMANEURA_SCRIBE_WORKFLOW_AUTHENTICATION_ENABLED"] = "false"
    receiver["profile"] = "core-staging-personal-v1"
    disabled = bundle.CaptureCredentials.from_environment(
        {
            bundle.PROVIDER_CONFIGURATION: json.dumps(receiver),
            bundle.API_CONFIGURATION: json.dumps(api),
        }
    )
    assert disabled.clerk_keys is None and disabled.entra_keys is None
    for broken in (
        {},
        {bundle.PROVIDER_CONFIGURATION: "{", bundle.API_CONFIGURATION: "{}"},
    ):
        empty = bundle.CaptureCredentials.from_environment(broken)
        assert empty.clerk_keys is None and empty.entra_keys is None


def _capture_bundle_logs(monkeypatch):
    events = []

    class Capture:
        def warning(self, event, **kwargs):
            events.append((event, kwargs))

        def info(self, event, **kwargs):
            events.append((event, kwargs))

    monkeypatch.setattr(bundle, "log", Capture())
    return events


def test_lifespan_preserves_core_and_stops_child(monkeypatch):
    events = []
    logged = _capture_bundle_logs(monkeypatch)

    @asynccontextmanager
    async def lifespan(_):
        events.append("core-start")
        yield
        events.append("core-stop")

    core = FastAPI(lifespan=lifespan)

    class Process:
        returncode = None

        def send_signal(self, _):
            events.append("child-term")
            self.returncode = 0

        def poll(self):
            return self.returncode

        def wait(self, **kwargs):
            assert kwargs == {"timeout": 20}
            return self.returncode

    def spawn(arguments, **kwargs):
        assert arguments == [bundle.PYTHON, bundle.CHILD_SCRIPT, "api"]
        assert kwargs["user"] == 10001 and kwargs["group"] == 10001
        assert kwargs["cwd"] == "/opt/scribe"
        assert (
            kwargs["stdin"]
            == kwargs["stdout"]
            == kwargs["stderr"]
            == bundle.subprocess.DEVNULL
        )
        assert kwargs["env"] == bundle.child_environment("api", environment())
        events.append("child-start")
        return Process()

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        bundle.asyncio,
        "create_subprocess_exec",
        lambda *_args, **_kwargs: pytest.fail(
            "uvloop transport must not receive user/group"
        ),
    )
    monkeypatch.setattr(bundle.subprocess, "Popen", spawn)
    monkeypatch.setattr(
        bundle.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx.MockTransport(lambda _: httpx.Response(204)), **kwargs
        ),
    )
    for key, value in environment().items():
        monkeypatch.setenv(key, value)
    with TestClient(bundle.CoreBundleGateway(core)) as client:
        assert client.get("/healthcheck").status_code == 404
    assert events == ["core-start", "child-start", "child-term", "core-stop"]
    assert ("scribe_core_bundle_child_healthy", {}) in logged


def test_lifespan_serves_core_when_child_never_becomes_ready(monkeypatch):
    """Uvicorn binds only after lifespan yields; child health must not block Core."""

    core = FastAPI()

    @core.get("/healthcheck")
    def health():
        return {"ok": True}

    class Process:
        def poll(self):
            return None

        def send_signal(self, _):
            return None

        def wait(self, **kwargs):
            return 0

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        bundle.asyncio,
        "create_subprocess_exec",
        lambda *_args, **_kwargs: pytest.fail("uvloop transport must not spawn"),
    )
    monkeypatch.setattr(bundle.subprocess, "Popen", lambda *_a, **_k: Process())
    monkeypatch.setattr(
        bundle.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx.MockTransport(lambda _: httpx.Response(503)),
            **{key: value for key, value in kwargs.items() if key != "transport"},
        ),
    )
    for key, value in environment().items():
        monkeypatch.setenv(key, value)

    with TestClient(bundle.CoreBundleGateway(core)) as client:
        response = client.get("/healthcheck")
        scribe = client.get("/provider/v1/catalog")
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert scribe.status_code == 503


def test_lifespan_serves_core_when_child_spawn_raises(monkeypatch):
    logged = _capture_bundle_logs(monkeypatch)
    core = FastAPI()

    @core.get("/healthcheck")
    def health():
        return {"ok": True}

    def boom(*_args, **_kwargs):
        raise FileNotFoundError("synthetic-missing-scribe-runtime")

    monkeypatch.setattr(bundle.subprocess, "Popen", boom)
    for key, value in environment().items():
        monkeypatch.setenv(key, value)

    with TestClient(bundle.CoreBundleGateway(core)) as client:
        assert client.get("/healthcheck").status_code == 200
        assert client.get("/provider/v1/catalog").status_code == 503
    assert logged == [
        (
            "scribe_core_bundle_spawn_failed",
            {"exception_type": "FileNotFoundError"},
        )
    ]


def test_lifespan_serves_core_when_child_configuration_unavailable(monkeypatch):
    logged = _capture_bundle_logs(monkeypatch)
    core = FastAPI()

    @core.get("/healthcheck")
    def health():
        return {"ok": True}

    monkeypatch.setattr(
        bundle.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("config failure must not spawn"),
    )
    monkeypatch.delenv(bundle.API_CONFIGURATION, raising=False)
    monkeypatch.delenv(bundle.PROVIDER_CONFIGURATION, raising=False)
    monkeypatch.delenv(bundle.PROVIDER_CONTRACT, raising=False)

    with TestClient(bundle.CoreBundleGateway(core)) as client:
        assert client.get("/healthcheck").status_code == 200
        assert client.get("/provider/v1/catalog").status_code == 503
    assert logged == [
        (
            "scribe_core_bundle_spawn_failed",
            {"exception_type": "BundleUnavailable"},
        )
    ]


def test_lifespan_logs_when_child_exits_before_healthy(monkeypatch):
    logged = _capture_bundle_logs(monkeypatch)
    core = FastAPI()

    @core.get("/healthcheck")
    def health():
        return {"ok": True}

    class Process:
        def poll(self):
            return 78

        def send_signal(self, _):
            return None

        def wait(self, **kwargs):
            return 78

    client_type = httpx.AsyncClient
    monkeypatch.setattr(bundle.subprocess, "Popen", lambda *_a, **_k: Process())
    monkeypatch.setattr(
        bundle.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx.MockTransport(
                lambda _: pytest.fail("exited child must not be polled for health")
            ),
            **{key: value for key, value in kwargs.items() if key != "transport"},
        ),
    )
    for key, value in environment().items():
        monkeypatch.setenv(key, value)

    with TestClient(bundle.CoreBundleGateway(core)) as client:
        assert client.get("/healthcheck").status_code == 200
        assert client.get("/provider/v1/catalog").status_code == 503
    assert logged == [("scribe_core_bundle_child_exited", {"exit_code": 78})]


def test_lifespan_logs_when_bring_up_raises_unexpectedly(monkeypatch):
    logged = _capture_bundle_logs(monkeypatch)
    core = FastAPI()

    @core.get("/healthcheck")
    def health():
        return {"ok": True}

    class Process:
        def poll(self):
            return None

        def send_signal(self, _):
            return None

        def wait(self, **kwargs):
            return 0

    class ExplodingClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args, **_kwargs):
            raise RuntimeError("synthetic-bring-up-bug")

    monkeypatch.setattr(bundle.subprocess, "Popen", lambda *_a, **_k: Process())
    monkeypatch.setattr(bundle.httpx, "AsyncClient", ExplodingClient)
    for key, value in environment().items():
        monkeypatch.setenv(key, value)

    with TestClient(bundle.CoreBundleGateway(core)) as client:
        assert client.get("/healthcheck").status_code == 200
        assert client.get("/provider/v1/catalog").status_code == 503
    assert logged == [
        (
            "scribe_core_bundle_bring_up_failed",
            {"exception_type": "RuntimeError"},
        )
    ]


@pytest.mark.asyncio
async def test_stop_api_child_kills_and_reaps_after_bounded_term_timeout():
    events = []

    class Process:
        returncode = None

        def poll(self):
            return self.returncode

        def send_signal(self, signal):
            assert signal == bundle.signal.SIGTERM
            events.append("term")

        def wait(self, **kwargs):
            if kwargs:
                assert kwargs == {"timeout": 20}
                events.append("bounded-wait")
                raise bundle.subprocess.TimeoutExpired("synthetic-process", 20)
            events.append("reaped")
            return self.returncode

        def kill(self):
            events.append("kill")
            self.returncode = -9

    await bundle.stop_child(Process())
    assert events == ["term", "bounded-wait", "kill", "reaped"]


@pytest.mark.asyncio
async def test_exited_api_child_fails_closed_before_forwarding():
    gateway = bundle.CoreBundleGateway(FastAPI())
    gateway.process = SimpleNamespace(poll=lambda: 78)
    gateway.client = SimpleNamespace()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway), base_url="https://core.example"
    ) as client:
        response = await client.get("/provider/v1/catalog")
    assert (
        response.status_code == 503 and response.headers["cache-control"] == "no-store"
    )


def test_disabled_worker_does_not_connect_or_spawn(monkeypatch):
    monkeypatch.delenv(bundle.WORKER_FLAG, raising=False)
    monkeypatch.setattr(
        bundle.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("no spawn")
    )
    assert bundle.perform_captured_pickup() == "disabled"


def test_enabled_worker_uses_existing_lock_and_exact_two_bounded_children(monkeypatch):
    events = []

    class Lock:
        def __enter__(self):
            events.append("locked")

        def __exit__(self, *_):
            events.append("released")

    class Redis:
        def lock(self, name, **kwargs):
            assert name == "scribe-core-captured-pickup-v1" and kwargs == {
                "timeout": 390,
                "blocking": False,
            }
            return Lock()

    module = ModuleType("app.configuration.redis")
    module.__dict__["get_redis"] = lambda: Redis()
    monkeypatch.setitem(sys.modules, "app.configuration.redis", module)

    class Process:
        def wait(self, **kwargs):
            assert kwargs == {"timeout": 180}
            return 0

        def poll(self):
            return 0

    def spawn(arguments, **kwargs):
        assert arguments[:2] == [bundle.PYTHON, bundle.CHILD_SCRIPT]
        assert kwargs["user"] == 10001 and kwargs["group"] == 10001
        events.append(arguments[-1])
        return Process()

    monkeypatch.setenv(bundle.WORKER_FLAG, "true")
    monkeypatch.setattr(bundle, "child_environment", lambda _: {})
    monkeypatch.setattr(bundle.subprocess, "Popen", spawn)
    assert bundle.perform_captured_pickup() == "completed"
    assert events == ["locked", "speech", "translation", "released"]


def test_enabled_schedule_has_no_actor_tenant_or_recording_arguments(monkeypatch):
    monkeypatch.setenv(bundle.WORKER_FLAG, "true")
    schedule = {"original": {"task": "existing"}}
    bundle.register_schedule(schedule)
    assert schedule["original"] == {"task": "existing"}
    new = schedule["scribe_core_captured_pickup"]
    assert new == {
        "task": "app.jobs.scribe_captured.perform",
        "schedule": 60.0,
        "options": {"expires": 60},
    }
