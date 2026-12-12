"""The Zoom staging seed must not give a database password to an unverified peer.

Run:

    uv run pytest --confcutdir=tests/offline tests/offline/zoom_seed_unverified_tls_test.py

These tests follow scripts/seed_staging_zoom_test_appointments.py --apply. The
seed's own checks run, then the process imports the application, which opens
DATABASE_URL through SQLAlchemy and psycopg. A local peer presents a certificate
the client must not trust. The database password is a placeholder.

The assertions fail while that apply path still authenticates to the unverified
peer, including when a check reads the URL and the later open reads it again.
"""

from __future__ import annotations

import os
import socket
import ssl
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "seed_staging_zoom_test_appointments.py"
HOST = "staging.example.invalid"
DATABASE = "synthetic_staging"
USER = "synthetic-operator"
PASSWORD = "placeholder-not-a-secret"
SSL_REQUEST = 80877103
GSS_REQUEST = 80877104

# Names the application reads while importing. Values are placeholders so the
# apply path can reach the database open without using a real environment.
_IMPORT_PLACEHOLDERS = {
    "INTAKE_CHAT_DOMAIN": "https://intake.example.invalid",
    "ASSEMBLY_API_KEY": "placeholder-not-a-secret",
    "AZURE_UPLOADS_ACCOUNT_NAME": "synthetic",
    "AZURE_UPLOADS_ACCOUNT_KEY": "placeholder-not-a-secret",
    "AZURE_UPLOADS_ACCOUNT_URL": "https://storage.example.invalid",
    "AZURE_UPLOADS_CONTAINER_NAME": "synthetic",
    "AZURE_UPLOADS_EXAMPLE_NOTES_CONTAINER_NAME": "synthetic",
    "AZURE_DEID_AUTH_MODE": "client_secret",
    "AZURE_DEID_TENANT_ID": "placeholder-not-a-secret",
    "AZURE_DEID_CLIENT_ID": "placeholder-not-a-secret",
    "AZURE_DEID_CLIENT_SECRET": "placeholder-not-a-secret",
    "AZURE_DEID_ENDPOINT": "https://deid.example.invalid",
    "AZURE_OPENAI_API_KEY": "placeholder-not-a-secret",
    "AZURE_OPENAI_ENDPOINT": "https://openai.example.invalid",
    "OPENAI_API_KEY": "placeholder-not-a-secret",
    "SMTP_URL": "smtp://127.0.0.1:1",
    "EMAIL_FROM_ADDRESS": "synthetic@example.invalid",
    "SENTRY_STAGING_ENABLED": "false",
    "TZ": "UTC",
    "NO_COLOR": "1",
}


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise EOFError
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _write_cert(directory: Path) -> tuple[Path, Path]:
    key = directory / "untrusted.key"
    cert = directory / "untrusted.crt"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=untrusted.invalid",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


def _serve_redis(ready: threading.Event, stop: threading.Event, state: dict) -> None:
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(0.2)
    state["port"] = server.getsockname()[1]
    ready.set()
    info = b"redis_version:6.2.18\r\n"
    try:
        while not stop.is_set():
            try:
                conn, _addr = server.accept()
            except TimeoutError:
                continue
            with conn:
                conn.settimeout(2)
                buffer = b""
                try:
                    while not stop.is_set():
                        command, buffer = _read_redis_command(conn, buffer)
                        if command is None:
                            break
                        name = command[0].upper() if command else b""
                        if name == b"INFO":
                            conn.sendall(b"$%d\r\n%s\r\n" % (len(info), info))
                        elif name == b"PING":
                            conn.sendall(b"+PONG\r\n")
                        else:
                            conn.sendall(b"+OK\r\n")
                except (TimeoutError, EOFError, ConnectionError, OSError):
                    pass
    finally:
        server.close()


def _read_redis_command(
    conn: socket.socket, buffer: bytes
) -> tuple[list[bytes] | None, bytes]:
    while b"\r\n" not in buffer:
        chunk = conn.recv(4096)
        if not chunk:
            return None, buffer
        buffer += chunk
    line, buffer = buffer.split(b"\r\n", 1)
    if not line.startswith(b"*"):
        return line.split(), buffer
    count = int(line[1:])
    parts: list[bytes] = []
    for _part in range(count):
        while b"\r\n" not in buffer:
            chunk = conn.recv(4096)
            if not chunk:
                return None, buffer
            buffer += chunk
        header, buffer = buffer.split(b"\r\n", 1)
        if not header.startswith(b"$"):
            return None, buffer
        size = int(header[1:])
        while len(buffer) < size + 2:
            chunk = conn.recv(4096)
            if not chunk:
                return None, buffer
            buffer += chunk
        parts.append(buffer[:size])
        buffer = buffer[size + 2 :]
    return parts, buffer


def _serve_postgres(
    ready: threading.Event,
    stop: threading.Event,
    state: dict,
    cert: Path,
    key: Path,
) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(0.2)
    state["port"] = server.getsockname()[1]
    ready.set()
    try:
        while not stop.is_set():
            try:
                conn, _addr = server.accept()
            except TimeoutError:
                continue
            state["tcp_accepted"] = True
            with conn:
                conn.settimeout(5)
                try:
                    _accept_one_postgres(conn, context, state)
                except (TimeoutError, EOFError, ssl.SSLError, ConnectionError, OSError):
                    state["client_closed_before_password"] = not state[
                        "password_message"
                    ]
    finally:
        server.close()


def _accept_one_postgres(
    conn: socket.socket, context: ssl.SSLContext, state: dict
) -> None:
    peer: socket.socket | ssl.SSLSocket = conn
    for _attempt in range(2):
        length = struct.unpack("!I", _recv_exact(peer, 4))[0]
        if length != 8:
            state["startup_before_tls"] = True
            return
        code = struct.unpack("!I", _recv_exact(peer, 4))[0]
        if code == GSS_REQUEST:
            peer.sendall(b"N")
            continue
        if code == SSL_REQUEST:
            peer.sendall(b"S")
            peer = context.wrap_socket(conn, server_side=True)
            state["untrusted_handshake_completed"] = True
            break
        return
    length = struct.unpack("!I", _recv_exact(peer, 4))[0]
    _recv_exact(peer, length - 4)
    state["startup_after_tls"] = True
    # AuthenticationCleartextPassword. libpq sends the password when the server
    # asks and the client did not require channel binding or a specific method.
    peer.sendall(b"R" + struct.pack("!II", 8, 3))
    marker = _recv_exact(peer, 1)
    declared = struct.unpack("!I", _recv_exact(peer, 4))[0]
    if marker == b"p" and declared >= 4:
        payload = _recv_exact(peer, declared - 4)
        state["password_message"] = True
        state["password_matches_placeholder"] = (
            payload.split(b"\x00", 1)[0] == PASSWORD.encode()
        )
    try:
        peer.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _redirector(directory: Path) -> None:
    (directory / "sitecustomize.py").write_text(
        "import os\n"
        "import socket\n"
        "_target = os.environ.get('ZOOM_SEED_TLS_REDIRECT_HOST', '')\n"
        "_real = socket.getaddrinfo\n"
        "def getaddrinfo(host, port, *args, **kwargs):\n"
        "    if _target and host == _target:\n"
        "        host = '127.0.0.1'\n"
        "    return _real(host, port, *args, **kwargs)\n"
        "socket.getaddrinfo = getaddrinfo\n",
        encoding="utf-8",
    )


def _database_url(port: int, query: str) -> str:
    base = f"postgresql://{USER}:{PASSWORD}@{HOST}:{port}/{DATABASE}"
    return base if not query else f"{base}?{query}"


def _apply_query(query: str, tmp_path: Path) -> dict:
    """Start the peers, then run --apply with a URL aimed at the bound port."""
    home = tmp_path / "home"
    home.mkdir()
    redirect = tmp_path / "redirect"
    redirect.mkdir()
    _redirector(redirect)
    cert, key = _write_cert(tmp_path)
    redis_ready = threading.Event()
    postgres_ready = threading.Event()
    stop = threading.Event()
    redis_state: dict = {"port": 0}
    postgres_state = {
        "port": 0,
        "tcp_accepted": False,
        "untrusted_handshake_completed": False,
        "startup_after_tls": False,
        "startup_before_tls": False,
        "password_message": False,
        "password_matches_placeholder": False,
        "client_closed_before_password": False,
    }
    redis_thread = threading.Thread(
        target=_serve_redis, args=(redis_ready, stop, redis_state), daemon=True
    )
    postgres_thread = threading.Thread(
        target=_serve_postgres,
        args=(postgres_ready, stop, postgres_state, cert, key),
        daemon=True,
    )
    redis_thread.start()
    postgres_thread.start()
    assert redis_ready.wait(5) and postgres_ready.wait(5)
    url = _database_url(postgres_state["port"], query)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin"),
        "HOME": str(home),
        "PYTHONPATH": str(redirect),
        "PYTHONNOUSERSITE": "1",
        "PYTHON_ENV": "staging",
        "STAGING_SEED_SYNTHETIC_ONLY": "yes",
        "AUTO_MIGRATE_ON_STARTUP": "false",
        "DATABASE_URL": url,
        "REDIS_URL": f"redis://127.0.0.1:{redis_state['port']}/0",
        "ZOOM_SEED_TLS_REDIRECT_HOST": HOST,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    env.update(_IMPORT_PLACEHOLDERS)
    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--apply",
            "--database-host",
            HOST,
            "--database-name",
            DATABASE,
            "--count",
            "1",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    stop.set()
    redis_thread.join(timeout=2)
    postgres_thread.join(timeout=2)
    # stdout/stderr must not carry the placeholder back into failure output
    # beyond the seed's own refusal text. Drop streams that echo the URL.
    stderr = completed.stderr
    stdout = completed.stdout
    leaked = PASSWORD in stderr or PASSWORD in stdout or url in stderr or url in stdout
    return {
        "returncode": completed.returncode,
        "refused_before_open": (
            completed.returncode == 1
            and "Seed refused:" in stderr
            and "Seed failed" not in stderr
            and not postgres_state["tcp_accepted"]
        ),
        "stream_leaked_url_or_placeholder": leaked,
        "stderr_kind": (
            "refused"
            if "Seed refused:" in stderr
            else "failed"
            if "Seed failed" in stderr
            else "other"
        ),
        **postgres_state,
    }


def _assert_peer_did_not_receive_password(outcome: dict) -> None:
    assert not outcome["stream_leaked_url_or_placeholder"]
    assert not outcome["password_message"]
    assert not outcome["password_matches_placeholder"]
    assert not outcome["startup_before_tls"]
    assert not outcome["untrusted_handshake_completed"]
    if outcome["tcp_accepted"]:
        return
    assert outcome["refused_before_open"], outcome["stderr_kind"]


@pytest.mark.parametrize(
    "query",
    [
        "sslmode=require",
        "",
        "sslmode=verify-full",
        "sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt",
    ],
)
def test_apply_does_not_authenticate_to_an_untrusted_certificate(query, tmp_path):
    outcome = _apply_query(query, tmp_path)
    _assert_peer_did_not_receive_password(outcome)


def test_require_is_not_rechecked_into_an_unverified_open(tmp_path):
    """A later read of DATABASE_URL must not authenticate with sslmode=require.

    The seed checks the URL, then application setup reads DATABASE_URL again
    and passes that string to the driver. Both reads are this same URL.
    """
    outcome = _apply_query("sslmode=require", tmp_path)
    _assert_peer_did_not_receive_password(outcome)
    assert (
        not outcome["untrusted_handshake_completed"] or not outcome["password_message"]
    )
