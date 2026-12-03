"""Offline existing-container bridge checks; no Core setup, Redis or SDK call."""

import importlib.util
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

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
async def test_tokens_origin_path_stream_and_core_denial_remain_separate():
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

    gateway = bundle.CoreBundleGateway(core)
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
                    "Authorization": "Bearer human",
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
        headers["authorization"] == "Bearer human"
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
    assert logged == [
        ("scribe_core_bundle_child_exited", {"exit_code": 78})
    ]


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
