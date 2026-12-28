"""Staging manual QA seed must not disclose the database password.

The accounts and fixtures ``--apply`` paths are real ``scripts/seed_staging_manual_qa.py``
processes. A local peer speaks the PostgreSQL 17 startup exchange implemented by
the libpq bundled with psycopg 3.2.6: SSLRequest ``80877103``, optional ``N``
fallback, then ``AuthenticationCleartextPassword`` (``R`` / auth type ``3``)
and a ``p`` password message. The tests fail while that peer can obtain the
password without ``sslmode=verify-full`` against the pinned host.

Run:
  uv run pytest --confcutdir=tests/offline tests/offline/staging_manual_qa_database_tls_test.py -q
"""

from __future__ import annotations

import hashlib
import os
import socket
import ssl
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / "scripts" / "seed_staging_manual_qa.py"
# Obvious placeholder. Not a credential.
PASSWORD = "placeholder-not-a-secret"
NEGOTIATE_SSL_CODE = (1234 << 16) | 5679
NEGOTIATE_GSS_CODE = (1234 << 16) | 5680
PROTOCOL_3_0 = (3 << 16) | 0


@dataclass
class Observation:
    accepted: int = 0
    tls_attempted: bool = False
    disclosed_over_tls: bool = False
    disclosed_cleartext: bool = False
    errors: list[str] = field(default_factory=list)

    @property
    def disclosed(self) -> bool:
        return self.disclosed_over_tls or self.disclosed_cleartext


def _recvall(sock: socket.socket, size: int) -> bytes:
    buffer = b""
    while len(buffer) < size:
        chunk = sock.recv(size - len(buffer))
        if not chunk:
            raise EOFError
        buffer += chunk
    return buffer


def _openssl(args: list[str]) -> None:
    subprocess.run(
        ["openssl", *args],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _certificate(directory: Path, name: str, san: str) -> tuple[Path, Path]:
    key = directory / f"{name}.key"
    csr = directory / f"{name}.csr"
    cert = directory / f"{name}.crt"
    _openssl(
        [
            "req",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(csr),
            "-nodes",
            "-subj",
            "/CN=qa-peer.invalid",
            "-addext",
            san,
        ]
    )
    _openssl(
        [
            "x509",
            "-req",
            "-in",
            str(csr),
            "-CA",
            str(directory / "ca.crt"),
            "-CAkey",
            str(directory / "ca.key"),
            "-CAcreateserial",
            "-out",
            str(cert),
            "-days",
            "1",
            "-copy_extensions",
            "copy",
        ]
    )
    return cert, key


@pytest.fixture(scope="module")
def redis_url(tmp_path_factory: pytest.TempPathFactory) -> str:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    directory = tmp_path_factory.mktemp("redis")
    process = subprocess.Popen(
        [
            "redis-server",
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--save",
            "",
            "--appendonly",
            "no",
            "--protected-mode",
            "yes",
            "--daemonize",
            "no",
            "--dir",
            str(directory),
            "--dbfilename",
            "dump.rdb",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = threading.Event()

    def wait_ready() -> None:
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), 0.2):
                    deadline.set()
                    return
            except OSError:
                if process.poll() is not None:
                    return
                threading.Event().wait(0.05)

    waiter = threading.Thread(target=wait_ready)
    waiter.start()
    waiter.join(3)
    if not deadline.is_set():
        process.terminate()
        raise RuntimeError("redis did not accept connections")
    try:
        yield f"redis://127.0.0.1:{port}/0"
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


@pytest.fixture(scope="module")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    directory = tmp_path_factory.mktemp("ca")
    _openssl(
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(directory / "ca.key"),
            "-out",
            str(directory / "ca.crt"),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=pinned-ca",
        ]
    )
    pinned_cert, pinned_key = _certificate(
        directory, "pinned", "subjectAltName=IP:127.0.0.1"
    )
    wrong_cert, wrong_key = _certificate(
        directory, "wrong-name", "subjectAltName=DNS:wrong.invalid"
    )
    _openssl(
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(directory / "untrusted.key"),
            "-out",
            str(directory / "untrusted.crt"),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=untrusted.invalid",
        ]
    )
    return {
        "ca": directory / "ca.crt",
        "pinned_cert": pinned_cert,
        "pinned_key": pinned_key,
        "wrong_cert": wrong_cert,
        "wrong_key": wrong_key,
        "untrusted_cert": directory / "untrusted.crt",
        "untrusted_key": directory / "untrusted.key",
    }


def _listen() -> socket.socket:
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.2)
    return listener


def _context(cert: Path, key: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


def _serve(
    listener: socket.socket,
    observation: Observation,
    stop: threading.Event,
    *,
    decline_tls: bool,
    cert: Path,
    key: Path,
) -> None:
    context = _context(cert, key)
    while not stop.is_set():
        try:
            connection, _address = listener.accept()
        except TimeoutError:
            continue
        except OSError:
            break
        observation.accepted += 1
        connection.settimeout(3)
        try:
            _exchange(connection, observation, context, decline_tls=decline_tls)
        except (EOFError, TimeoutError, ssl.SSLError, OSError) as error:
            observation.errors.append(type(error).__name__)
        finally:
            try:
                connection.close()
            except OSError:
                pass


def _exchange(
    connection: socket.socket,
    observation: Observation,
    context: ssl.SSLContext,
    *,
    decline_tls: bool,
) -> None:
    sock: socket.socket = connection
    while True:
        length = int.from_bytes(_recvall(sock, 4), "big")
        if length < 8 or length > 8192:
            return
        body = _recvall(sock, length - 4)
        code = int.from_bytes(body[:4], "big")
        if code == NEGOTIATE_GSS_CODE:
            sock.sendall(b"N")
            continue
        if code == NEGOTIATE_SSL_CODE:
            observation.tls_attempted = True
            if decline_tls:
                sock.sendall(b"N")
                continue
            sock.sendall(b"S")
            sock = context.wrap_socket(sock, server_side=True)
            continue
        if code != PROTOCOL_3_0:
            return
        # Auth type 3 is the cleartext password request from fe-auth.c.
        sock.sendall(b"R" + (8).to_bytes(4, "big") + (3).to_bytes(4, "big"))
        kind = _recvall(sock, 1)
        payload_length = int.from_bytes(_recvall(sock, 4), "big")
        if payload_length < 4 or payload_length > 8192:
            return
        payload = _recvall(sock, payload_length - 4)
        disclosed = (
            kind == b"p"
            and payload.endswith(b"\x00")
            and payload[:-1] == PASSWORD.encode()
        )
        if not disclosed:
            return
        if isinstance(sock, ssl.SSLSocket):
            observation.disclosed_over_tls = True
        else:
            observation.disclosed_cleartext = True
        return


def _database_url(port: int, query: str = "") -> str:
    url = f"postgresql://operator:{quote(PASSWORD, safe='')}@127.0.0.1:{port}/synthetic"
    if query:
        return url + "?" + query
    return url


def _environment(
    home: Path, database_url: str, redis_url: str, extra: dict[str, str]
) -> dict[str, str]:
    clerk_key = "sk_test_synthetic"
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "LANG": "C",
        "TZ": "UTC",
        "PYTHON_ENV": "staging",
        "QA_SYNTHETIC_ONLY": "yes",
        "AUTO_MIGRATE_ON_STARTUP": "false",
        "DATABASE_URL": database_url,
        "REDIS_URL": redis_url,
        "CLERK_PRIVATE_KEY": clerk_key,
        "QA_CLERK_KEY_SHA256": hashlib.sha256(clerk_key.encode()).hexdigest(),
        "STRIPE_LIVE_MODE": "false",
        "STRIPE_SECRET_KEY": "sk_test_synthetic",
        "QA_BILLER_PASSWORD": "placeholder-biller-pass",
        "QA_DOCTOR_PASSWORD": "placeholder-doctor-pass",
        "INTAKE_CHAT_DOMAIN": "intake.invalid",
        "ASSEMBLY_API_KEY": "placeholder",
        "AZURE_UPLOADS_ACCOUNT_NAME": "placeholder",
        "AZURE_UPLOADS_ACCOUNT_KEY": "placeholder",
        "AZURE_UPLOADS_ACCOUNT_URL": "https://placeholder.invalid",
        "AZURE_UPLOADS_CONTAINER_NAME": "placeholder",
        "AZURE_UPLOADS_EXAMPLE_NOTES_CONTAINER_NAME": "placeholder",
        "AZURE_DEID_TENANT_ID": "placeholder",
        "AZURE_DEID_CLIENT_ID": "placeholder",
        "AZURE_DEID_CLIENT_SECRET": "placeholder",
        "AZURE_DEID_ENDPOINT": "https://placeholder.invalid",
        "SMTP_URL": "smtp://placeholder.invalid:25",
        "EMAIL_FROM_ADDRESS": "qa@placeholder.invalid",
        "ENCRYPTION_KEY": "placeholder",
        "POSTHOG_SECRET_KEY": "placeholder",
        "POSTHOG_HOST": "https://placeholder.invalid",
        "RECALL_API_KEY": "placeholder",
        "SENTRY_STAGING_ENABLED": "false",
        "AZURE_OPENAI_API_KEY": "placeholder",
        "AZURE_OPENAI_ENDPOINT": "https://placeholder.invalid",
    }
    environment.update(extra)
    return environment


def _apply(
    tmp_path: Path,
    redis_url: str,
    *,
    phase: str,
    database_url: str,
    extra: dict[str, str] | None = None,
    listeners: list[tuple[socket.socket, Observation, bool, Path, Path]],
) -> subprocess.CompletedProcess[str]:
    stop = threading.Event()
    threads = [
        threading.Thread(
            target=_serve,
            args=(listener, observation, stop),
            kwargs={"decline_tls": decline_tls, "cert": cert, "key": key},
            daemon=True,
        )
        for listener, observation, decline_tls, cert, key in listeners
    ]
    for thread in threads:
        thread.start()
    command = [
        sys.executable,
        str(SEED),
        phase,
        "--apply",
        "--database-host",
        "127.0.0.1",
        "--database-name",
        "synthetic",
    ]
    if phase == "fixtures":
        command.extend(["--practice-id", "practice_synthetic"])
    try:
        process = subprocess.run(
            command,
            cwd=tmp_path,
            env=_environment(tmp_path, database_url, redis_url, extra or {}),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    finally:
        stop.set()
        for thread in threads:
            thread.join(2)
        for listener, _observation, _decline, _cert, _key in listeners:
            listener.close()
    assert PASSWORD not in process.stdout
    assert PASSWORD not in process.stderr
    return process


@pytest.mark.parametrize("phase", ["accounts", "fixtures"])
def test_runbook_url_does_not_disclose_password_to_unverified_tls(
    tmp_path: Path,
    redis_url: str,
    certificates: dict[str, Path],
    phase: str,
) -> None:
    listener = _listen()
    observation = Observation()
    _apply(
        tmp_path,
        redis_url,
        phase=phase,
        database_url=_database_url(listener.getsockname()[1]),
        listeners=[
            (
                listener,
                observation,
                False,
                certificates["untrusted_cert"],
                certificates["untrusted_key"],
            )
        ],
    )
    assert observation.accepted == 0
    assert not observation.disclosed


def test_runbook_url_does_not_fall_back_to_cleartext(
    tmp_path: Path, redis_url: str, certificates: dict[str, Path]
) -> None:
    listener = _listen()
    observation = Observation()
    _apply(
        tmp_path,
        redis_url,
        phase="accounts",
        database_url=_database_url(listener.getsockname()[1]),
        extra={"PGSSLMODE": "disable"},
        listeners=[
            (
                listener,
                observation,
                True,
                certificates["untrusted_cert"],
                certificates["untrusted_key"],
            )
        ],
    )
    assert observation.accepted == 0
    assert not observation.disclosed_cleartext
    assert not observation.disclosed_over_tls


def test_verify_full_rejects_wrong_name_before_password(
    tmp_path: Path, redis_url: str, certificates: dict[str, Path]
) -> None:
    listener = _listen()
    observation = Observation()
    query = urlencode(
        {"sslmode": "verify-full", "sslrootcert": str(certificates["ca"])}
    )
    _apply(
        tmp_path,
        redis_url,
        phase="accounts",
        database_url=_database_url(listener.getsockname()[1], query),
        extra={
            "PGSSLMODE": "disable",
            "PGSSLROOTCERT": str(certificates["untrusted_cert"]),
        },
        listeners=[
            (
                listener,
                observation,
                False,
                certificates["wrong_cert"],
                certificates["wrong_key"],
            )
        ],
    )
    assert observation.tls_attempted
    assert not observation.disclosed


def test_verify_full_sends_password_only_to_pinned_name(
    tmp_path: Path, redis_url: str, certificates: dict[str, Path]
) -> None:
    listener = _listen()
    observation = Observation()
    query = urlencode(
        {"sslmode": "verify-full", "sslrootcert": str(certificates["ca"])}
    )
    _apply(
        tmp_path,
        redis_url,
        phase="fixtures",
        database_url=_database_url(listener.getsockname()[1], query),
        extra={
            "PGSSLMODE": "disable",
            "PGSSLROOTCERT": str(certificates["untrusted_cert"]),
        },
        listeners=[
            (
                listener,
                observation,
                False,
                certificates["pinned_cert"],
                certificates["pinned_key"],
            )
        ],
    )
    assert observation.tls_attempted
    assert observation.disclosed_over_tls
    assert not observation.disclosed_cleartext


@pytest.mark.parametrize(
    "query",
    [
        "",
        "sslmode=disable",
        "sslmode=allow",
        "sslmode=prefer",
        "sslmode=require",
        "sslmode=verify-ca",
        "sslmode=verify-full",
        "sslmode=verify-full&sslrootcert=",
        "sslmode=verify-full&sslrootcert=system",
        "sslmode=verify-full&sslmode=disable",
        "sslmode=verify-full&sslrootcert=/tmp/missing-qa-ca.pem",
        "requiressl=1",
    ],
)
def test_urls_without_pinned_verify_full_do_not_connect(
    tmp_path: Path,
    redis_url: str,
    certificates: dict[str, Path],
    query: str,
) -> None:
    if "sslrootcert=/tmp/missing-qa-ca.pem" == query.split("&")[-1]:
        query = "sslmode=verify-full&sslrootcert=" + quote(
            str(tmp_path / "missing-ca.pem"), safe=""
        )
    listener = _listen()
    observation = Observation()
    _apply(
        tmp_path,
        redis_url,
        phase="accounts",
        database_url=_database_url(listener.getsockname()[1], query),
        listeners=[
            (
                listener,
                observation,
                False,
                certificates["pinned_cert"],
                certificates["pinned_key"],
            )
        ],
    )
    assert observation.accepted == 0
    assert not observation.disclosed


def test_query_cannot_redirect_the_authorized_endpoint(
    tmp_path: Path, redis_url: str, certificates: dict[str, Path]
) -> None:
    pinned = _listen()
    override = _listen()
    pinned_observation = Observation()
    override_observation = Observation()
    query = urlencode(
        {
            "sslmode": "verify-full",
            "sslrootcert": str(certificates["ca"]),
            "port": str(override.getsockname()[1]),
        }
    )
    _apply(
        tmp_path,
        redis_url,
        phase="accounts",
        database_url=_database_url(pinned.getsockname()[1], query),
        listeners=[
            (
                pinned,
                pinned_observation,
                False,
                certificates["pinned_cert"],
                certificates["pinned_key"],
            ),
            (
                override,
                override_observation,
                False,
                certificates["pinned_cert"],
                certificates["pinned_key"],
            ),
        ],
    )
    assert override_observation.accepted == 0
    assert not override_observation.disclosed
    assert not pinned_observation.disclosed or pinned_observation.disclosed_over_tls
