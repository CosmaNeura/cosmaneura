"""Production web start must bind :80 even when the Scribe child never becomes ready.

Uvicorn runs lifespan before bind_socket. A blocking Scribe child wait therefore
leaves ingress target_port 80 closed (ACA started=false, no listener line) while
worker/scheduler on the same image keep running. This exercises the production
factory path from main.py with PORT=80.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]


def _free_host_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http(url: str, timeout: float = 30.0) -> httpx.Response:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    last_status: int | None = None
    while time.time() < deadline:
        try:
            response = httpx.get(url, timeout=0.5)
            last_status = response.status_code
            if response.status_code == 200:
                return response
        except httpx.HTTPError as exc:
            last_error = exc
        time.sleep(0.05)
    raise AssertionError(
        f"server never became ready at {url}: status={last_status} error={last_error}"
    )


def _wait_container_healthcheck(name: str, timeout: float = 30.0) -> dict[str, str]:
    """Read /healthcheck through the container's own :80 listener.

    Host Docker port-publish can fail closed on CI runners even after the
    process has bound :80. The production contract is the in-container bind
    and response, not the runner's userland proxy.
    """
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        probe = subprocess.run(
            [
                "docker",
                "exec",
                name,
                "python",
                "-c",
                "import json,sys,urllib.request;"
                "r=urllib.request.urlopen('http://127.0.0.1/healthcheck',timeout=1);"
                "body=r.read();"
                "sys.stdout.buffer.write(body);"
                "sys.exit(0 if r.status==200 else 1)",
            ],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            try:
                payload = json.loads(probe.stdout)
            except json.JSONDecodeError:
                last = f"body={probe.stdout!r}"
            else:
                if payload == {"status": "ok"}:
                    return payload
                last = f"body={probe.stdout!r}"
        else:
            last = (probe.stderr or probe.stdout or f"exit={probe.returncode}")[-500:]
        time.sleep(0.05)
    logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
    raise AssertionError(
        "production web start bound :80 but /healthcheck never returned "
        f'{{"status":"ok"}} inside the container: {last}\ndocker logs:\n'
        + logs.stdout
        + logs.stderr
    )


def test_production_web_start_binds_port_80_and_serves_healthcheck(tmp_path):
    """Run the production uvicorn factory command with PORT=80 inside Docker."""

    harness = tmp_path / "port80_harness.py"
    harness.write_text(
        """
import importlib.util
import os
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI

os.environ["SCRIBE_BUNDLE_API_ENABLED"] = "true"
os.environ["PORT"] = "80"
os.environ.setdefault("SCRIBE_BUNDLE_API_CONFIGURATION_JSON", "{}")
os.environ.setdefault("COSMANEURA_SCRIBE_PROVIDER_CONFIGURATION_JSON", "{}")
os.environ.setdefault("COSMANEURA_SCRIBE_PROVIDER_IMAGE_CONTRACT_SHA256", "a" * 64)

spec = importlib.util.spec_from_file_location(
    "scribe_bundle", Path("/app/app/scribe_bundle.py")
)
assert spec and spec.loader
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


class NeverReady:
    def poll(self):
        return None

    def send_signal(self, _):
        return None

    def wait(self, **kwargs):
        return 0


client_type = httpx.AsyncClient
bundle.subprocess.Popen = lambda *a, **k: NeverReady()
bundle.httpx.AsyncClient = lambda **kw: client_type(
    transport=httpx.MockTransport(lambda _: httpx.Response(503)),
    **{key: value for key, value in kw.items() if key != "transport"},
)

core = FastAPI()


@core.get("/healthcheck")
def health():
    return {"status": "ok"}


def create_app():
    assert bundle.enabled(bundle.API_FLAG)
    return bundle.CoreBundleGateway(core)


if __name__ == "__main__":
    uvicorn.run(
        create_app,
        factory=True,
        host="0.0.0.0",
        port=int(os.environ["PORT"]),
        log_config=None,
        access_log=False,
    )
""".lstrip(),
        encoding="utf-8",
    )

    host_port = _free_host_port()
    image = "python:3.13-slim"
    name = f"cosmaneura-web80-{os.getpid()}-{host_port}"
    try:
        subprocess.run(
            ["docker", "image", "inspect", image], check=True, capture_output=True
        )
    except subprocess.CalledProcessError:
        subprocess.run(["docker", "pull", image], check=True)

    start = subprocess.run(
        [
            "docker",
            "run",
            "--name",
            name,
            "-d",
            "-p",
            f"127.0.0.1:{host_port}:80",
            "-v",
            f"{ROOT}:/app:ro",
            "-v",
            f"{harness}:/port80_harness.py:ro",
            "-e",
            "PORT=80",
            "-e",
            "SCRIBE_BUNDLE_API_ENABLED=true",
            "-w",
            "/app",
            image,
            "bash",
            "-lc",
            # Pin to Core's lock-compatible releases. Unpinned FastAPI pulls a
            # telemetry logger API that crashes under structlog.get_logger and
            # leaves /healthcheck returning non-200 after :80 is already open.
            "pip install --quiet"
            " 'uvicorn==0.34.2' 'fastapi==0.141.1'"
            " 'httpx==0.28.1' 'structlog==25.2.0'"
            " && python /port80_harness.py",
        ],
        capture_output=True,
        text=True,
    )
    assert start.returncode == 0, start.stderr
    try:
        deadline = time.time() + 60
        listening = False
        while time.time() < deadline:
            probe = subprocess.run(
                [
                    "docker",
                    "exec",
                    name,
                    "python",
                    "-c",
                    "import socket;s=socket.socket();s.settimeout(0.2);"
                    "r=s.connect_ex(('127.0.0.1',80));s.close();"
                    "raise SystemExit(0 if r==0 else 1)",
                ],
                capture_output=True,
                text=True,
            )
            if probe.returncode == 0:
                listening = True
                break
            # Container may still be installing packages.
            time.sleep(0.2)
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
        assert listening, (
            "production web start never opened :80; docker logs:\n"
            + logs.stdout
            + logs.stderr
        )
        assert _wait_container_healthcheck(name) == {"status": "ok"}
        response = _wait_http(f"http://127.0.0.1:{host_port}/healthcheck")
        assert response.status_code == 200 and response.json() == {"status": "ok"}
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def test_main_py_uses_factory_and_port_env_for_bundled_api():
    """Guard the production entrypoint shape that ACA args invoke."""

    source = (ROOT / "main.py").read_text(encoding="utf-8")
    assert (
        'app="app.scribe_bundle:create_app" if bundled else "app.server:api_app"'
        in source
    )
    assert 'additional_args["factory"] = True' in source
    assert 'host="0.0.0.0"' in source
    assert 'PORT = config("PORT", cast=int)' in source
    assert "port=PORT" in source
