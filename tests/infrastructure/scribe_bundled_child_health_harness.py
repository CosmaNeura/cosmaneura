"""Real-image proof: CoreBundleGateway starts child as uid 10001; :8021 healthy; route auth."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path
from uuid import UUID, uuid4

# Synthetic enabled API profile (matches Scribe standalone-provider offline fixture).
# Provider stays disabled so receiver lifespan needs no Azure MI / DB.
API_CLIENT_ID = UUID("c7bae168-fbf5-4658-b0d9-dd4b5373a1be")
_PRINCIPALS = {
    "api": (
        "cosmaneura-prod-scribe-workflow",
        UUID("8fecefc9-1577-4afa-b353-83beb5f793f7"),
    ),
    "speech": (
        "cosmaneura-prod-health-services",
        UUID("36cc13e3-293b-45a6-9819-4cee01458de6"),
    ),
    "translation": (
        "cosmaneura-scribe-production-runtime",
        UUID("3f712a80-f393-49d0-ab42-6a40bc50dfbd"),
    ),
}
KEY_ID = "https://cosmaneura-scribe-prod.vault.azure.net/keys/session-audio-wrapping"
BLOB_ORIGIN = "https://cosmaneurascribeprod.blob.core.windows.net/"
CORE_POSTGRES_HOST = "cosmaneura-prod-postgres.postgres.database.azure.com"
CONTRACT = os.environ["COSMANEURA_SCRIBE_PROVIDER_IMAGE_CONTRACT_SHA256"]
GATEWAY_PORT = int(os.environ.get("GATEWAY_PORT", "18080"))
HEALTH_TIMEOUT = float(os.environ.get("CHILD_HEALTH_TIMEOUT", "60"))
ACCEPT = {401, 403, 405, 422}


def _api_configuration() -> str:
    principal, _oid = _PRINCIPALS["api"]
    fields = {
        "repository_backend": "postgres",
        "database_host": CORE_POSTGRES_HOST,
        "database_name": "cosmaneura_scribe",
        "database_user": principal,
        "database_ssl": "true",
        "database_pool_size": "2",
        "database_max_overflow": "0",
        "audio_encryption_key_id": KEY_ID,
        "managed_identity_client_id": str(API_CLIENT_ID),
        "workflow_authentication_enabled": "true",
        "entra_tenant_id": str(uuid4()),
        "workflow_api_audience": str(uuid4()),
        "trusted_platform_client_id": str(API_CLIENT_ID),
        "storage_backend": "azure",
        "storage_account_url": BLOB_ORIGIN,
        "storage_container_name": "audio",
    }
    for name, role in (
        ("runtime", "api"),
        ("transcription", "speech"),
        ("translation", "translation"),
    ):
        fields[f"database_{name}_principal_name"] = _PRINCIPALS[role][0]
        fields[f"database_{name}_principal_object_id"] = str(_PRINCIPALS[role][1])
    return json.dumps(
        {
            "schema_version": 1,
            "enabled": True,
            "environment": {
                f"COSMANEURA_SCRIBE_{key.upper()}": value
                for key, value in fields.items()
            },
        }
    )


def _provider_configuration() -> str:
    return json.dumps(
        {
            "schema": 1,
            "enabled": False,
            "authority_backend": "core-provider-context-v1",
        }
    )


def _load_bundle():
    candidates = [
        Path(os.environ.get("SCRIBE_BUNDLE_PATH", "")),
        Path("/app/app/scribe_bundle.py"),
        Path("/app/scribe_bundle.py"),
    ]
    path = next((item for item in candidates if item.is_file()), None)
    if path is None:
        raise SystemExit("scribe_bundle_missing")
    if "structlog" not in sys.modules:
        stub = types.ModuleType("structlog")

        class _Log:
            def info(self, *args, **kwargs):
                return None

            def warning(self, *args, **kwargs):
                return None

            def error(self, *args, **kwargs):
                return None

        stub.get_logger = lambda *args, **kwargs: _Log()  # type: ignore[attr-defined]
        sys.modules["structlog"] = stub
    spec = importlib.util.spec_from_file_location("scribe_bundle_harness", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _wait_health(timeout: float) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            request = urllib.request.Request(
                "http://127.0.0.1:8021/__core_bundle_health", method="GET"
            )
            with urllib.request.urlopen(request, timeout=0.5) as response:
                if response.status == 204:
                    print("CHILD_HEALTHY_8021 status=204", flush=True)
                    return
                last = f"status={response.status}"
        except Exception as exc:  # noqa: BLE001 - poll until timeout
            last = f"{type(exc).__name__}:{exc}"
        time.sleep(0.1)
    raise SystemExit(f"child_health_timeout:{last}")


def main() -> None:
    os.environ["SCRIBE_BUNDLE_API_ENABLED"] = "true"
    os.environ["SCRIBE_BUNDLE_API_CONFIGURATION_JSON"] = _api_configuration()
    os.environ["COSMANEURA_SCRIBE_PROVIDER_CONFIGURATION_JSON"] = (
        _provider_configuration()
    )
    os.environ["COSMANEURA_SCRIBE_PROVIDER_IMAGE_CONTRACT_SHA256"] = CONTRACT

    import uvicorn
    from fastapi import FastAPI

    bundle = _load_bundle()
    core = FastAPI()

    @core.get("/healthcheck")
    def health():
        return {"status": "ok"}

    gateway = bundle.CoreBundleGateway(core)
    server = uvicorn.Server(
        uvicorn.Config(
            gateway,
            host="127.0.0.1",
            port=GATEWAY_PORT,
            log_config=None,
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, name="gateway", daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    if not server.started:
        raise SystemExit("gateway_listen_timeout")

    _wait_health(HEALTH_TIMEOUT)
    # The gateway attaches its child client on its own health poll; wait for it
    # so the route probe cannot race that poll and see the pre-attach 503.
    attach_deadline = time.time() + HEALTH_TIMEOUT
    while gateway.client is None and time.time() < attach_deadline:
        time.sleep(0.05)
    if gateway.client is None:
        raise SystemExit("gateway_attach_timeout")
    process = gateway.process
    if process is None or process.poll() is not None:
        raise SystemExit("child_process_missing")
    # Best-effort uid check from /proc (Linux).
    try:
        status = Path(f"/proc/{process.pid}/status").read_text()
        uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
        print(f"CHILD_PROC {uid_line}", flush=True)
        if "\t10001\t" not in uid_line and not uid_line.endswith("10001"):
            # Uid: real effective saved fs
            parts = uid_line.split()
            if parts[1] != "10001":
                raise SystemExit(f"child_uid_rejected:{uid_line}")
    except FileNotFoundError:
        print("CHILD_PROC uid_check_skipped", flush=True)

    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{GATEWAY_PORT}/v1/consents", method="GET"
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            code = response.status
            body = response.read()[:300]
    except urllib.error.HTTPError as exc:
        code = exc.code
        body = exc.read()[:300]
    print(f"GATEWAY_ROUTE /v1/consents STATUS {code}", flush=True)
    print(body.decode("utf-8", "replace"), flush=True)
    if code not in ACCEPT:
        raise SystemExit(f"gateway_route_rejected:{code}")
    print("PROOF_OK", flush=True)
    server.should_exit = True
    thread.join(timeout=20)


if __name__ == "__main__":
    main()
