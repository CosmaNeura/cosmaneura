"""Staging and production Redis clients must not authenticate to a different name.

The published cache URL is loaded as REDIS_URL. These tests point that URL at a
local impostor whose certificate chains to a trust anchor the client loads and
whose name is not the host in the URL. They fail while the client completes
that handshake and sends the access key.
"""

from __future__ import annotations

import datetime
import re
import socket
import ssl
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from celery import Celery
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from redbeat.schedulers import get_redis as redbeat_get_redis
from redis import Redis

import app.configuration.redis as redis_config
from app.celery import celery_app
from app.routes.clerk_otp_delivery import ledger

ROOT = Path(__file__).resolve().parents[2]
TERRAFORM_FILES = ("infra-staging/main.tf", "infra/main.tf")
URL_HOST = "cache.example"
CERT_NAME = "impostor.example"
ACCESS_KEY = "placeholder-redis-access-key"
_RESOURCE_START = re.compile(r'resource\s+"([^"]+)"\s+"([^"]+)"\s*\{')


@dataclass(frozen=True)
class TrustMaterial:
    ca_file: Path
    certificate: Path
    private_key: Path


@dataclass
class Impostor:
    certificate: Path
    private_key: Path
    seen: list[bytes] = field(default_factory=list)
    port: int = 0

    def __post_init__(self) -> None:
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._socket: socket.socket | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> Impostor:
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("impostor did not bind")
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        if self._socket is not None:
            self._socket.close()
        self._thread.join(5)

    def saw_access_key(self) -> bool:
        needle = ACCESS_KEY.encode()
        return any(needle in item for item in self.seen)

    def _serve(self) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificate, self.private_key)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        listener.settimeout(0.2)
        self._socket = listener
        self.port = listener.getsockname()[1]
        self._ready.set()
        try:
            while not self._stop.is_set():
                try:
                    connection, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                self._speak(context, connection)
        finally:
            listener.close()

    def _speak(self, context: ssl.SSLContext, connection: socket.socket) -> None:
        try:
            tls = context.wrap_socket(connection, server_side=True)
        except ssl.SSLError:
            connection.close()
            return
        tls.settimeout(2)
        try:
            for _ in range(8):
                parts = _read_command(tls)
                if not parts:
                    break
                self.seen.append(b" ".join(parts))
                if parts[0].upper() == b"PING":
                    tls.sendall(b"+PONG\r\n")
                    break
                tls.sendall(b"+OK\r\n")
        except (TimeoutError, OSError, ssl.SSLError):
            return
        finally:
            tls.close()


def _read_line(sock: ssl.SSLSocket) -> bytes:
    buffer = b""
    while not buffer.endswith(b"\r\n"):
        chunk = sock.recv(1)
        if not chunk:
            break
        buffer += chunk
    return buffer[:-2]


def _read_exact(sock: ssl.SSLSocket, size: int) -> bytes:
    buffer = b""
    while len(buffer) < size:
        chunk = sock.recv(size - len(buffer))
        if not chunk:
            break
        buffer += chunk
    return buffer


def _read_command(sock: ssl.SSLSocket) -> list[bytes]:
    line = _read_line(sock)
    if not line.startswith(b"*"):
        return []
    count = int(line[1:])
    parts: list[bytes] = []
    for _ in range(count):
        header = _read_line(sock)
        if not header.startswith(b"$"):
            return parts
        parts.append(_read_exact(sock, int(header[1:])))
        _read_exact(sock, 2)
    return parts


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _key_usage(*, cert_sign: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not cert_sign,
        content_commitment=False,
        key_encipherment=not cert_sign,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=cert_sign,
        crl_sign=cert_sign,
        encipher_only=False,
        decipher_only=False,
    )


def _certificate(
    subject: x509.Name,
    issuer: x509.Name,
    public_key: rsa.RSAPublicKey,
    signer: rsa.RSAPrivateKey,
    *,
    ca: bool,
    san: str | None,
    authority: x509.SubjectKeyIdentifier | None,
) -> x509.Certificate:
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(_key_usage(cert_sign=ca), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False
        )
    )
    if san is not None:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(san)]), critical=False
        )
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
    if authority is not None:
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(authority),
            critical=False,
        )
    return builder.sign(signer, hashes.SHA256())


def _pem_key(key: rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )


@pytest.fixture(scope="session")
def trust(tmp_path_factory: pytest.TempPathFactory) -> TrustMaterial:
    directory = tmp_path_factory.mktemp("redis-trust")
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = _name("redis-hostname-test-ca")
    ca_cert = _certificate(
        ca_name,
        ca_name,
        ca_key.public_key(),
        ca_key,
        ca=True,
        san=None,
        authority=None,
    )
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ski = ca_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    leaf = _certificate(
        _name(CERT_NAME),
        ca_cert.subject,
        leaf_key.public_key(),
        ca_key,
        ca=False,
        san=CERT_NAME,
        authority=ski,
    )
    names = leaf.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value.get_values_for_type(x509.DNSName)
    if names != [CERT_NAME] or URL_HOST in names:
        raise RuntimeError("impostor certificate must not match the cache host")
    ca_file = directory / "ca.pem"
    certificate = directory / "leaf.pem"
    private_key = directory / "leaf.key"
    ca_file.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    certificate.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    private_key.write_bytes(_pem_key(leaf_key))
    return TrustMaterial(ca_file, certificate, private_key)


def _resource_block(text: str, resource_type: str, name: str) -> str:
    for match in _RESOURCE_START.finditer(text):
        if match.group(1) != resource_type or match.group(2) != name:
            continue
        depth = 0
        for index in range(match.end() - 1, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    return text[match.start() : index + 1]
    raise AssertionError(f"missing {resource_type}.{name}")


def published_query(relative_path: str) -> str:
    text = (ROOT / relative_path).read_text()
    block = _resource_block(text, "azurerm_redis_cache", "main")
    # The cache resource does not contain the URL. The connection string that
    # is written to the vault field consumed as REDIS_URL is the local below.
    match = re.search(
        r'redis_connection_string\s*=\s*"rediss://[^"]+\?([^"]+)"',
        text,
    )
    if match is None or "redis_connection_string" not in text:
        raise AssertionError(f"{relative_path} does not publish a rediss URL")
    if "public_network_access_enabled" not in block:
        raise AssertionError(f"{relative_path} cache has no public access setting")
    return match.group(1)


def published_url(relative_path: str, port: int) -> str:
    return f"rediss://:{ACCESS_KEY}@{URL_HOST}:{port}?{published_query(relative_path)}"


def _redirect_cache_host(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = socket.getaddrinfo

    def resolve_impostor(host: str, port: int, *args: object, **kwargs: object):
        if host == URL_HOST:
            return resolve("127.0.0.1", port, *args, **kwargs)
        return resolve(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve_impostor)


def _use_published_url(
    monkeypatch: pytest.MonkeyPatch, url: str, ca_file: Path
) -> None:
    monkeypatch.setenv("PYTHON_ENV", "staging")
    monkeypatch.setenv("REDIS_URL", url)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    _redirect_cache_host(monkeypatch)


def _cache_client() -> None:
    redis_config.REDIS = None
    client = redis_config.get_redis()
    try:
        client.ping()
    finally:
        client.close()
        redis_config.REDIS = None


def _broker() -> None:
    previous = celery_app.conf.broker_url
    celery_app.conf.broker_url = redis_config.redis_url()
    connection = celery_app.connection_for_write()
    try:
        connection.ensure_connection(max_retries=0)
    finally:
        connection.release()
        celery_app.conf.broker_url = previous


def _scheduler() -> None:
    app = Celery(
        "redis-hostname-probe",
        broker=redis_config.redis_url(),
        redbeat_redis_url=redis_config.redis_url(),
        set_as_current=False,
    )
    client = redbeat_get_redis(app)
    try:
        client.ping()
    finally:
        client.close()


def _otp_ledger() -> None:
    ledger.cache_clear()
    client = ledger().client
    try:
        client.ping()
    finally:
        client.close()
        ledger.cache_clear()


CLIENTS = {
    "cache": _cache_client,
    "broker": _broker,
    "scheduler": _scheduler,
    "otp_ledger": _otp_ledger,
}


def _authenticated(connect) -> bool:
    try:
        connect()
    except Exception:
        return False
    return True


@pytest.mark.parametrize("terraform_path", TERRAFORM_FILES)
def test_published_url_requires_a_certificate_and_hostname_check(
    terraform_path: str,
) -> None:
    query = dict(
        pair.split("=", 1)
        for pair in published_query(terraform_path).split("&")
        if pair
    )
    assert query.get("ssl_cert_reqs") == "required"
    assert query.get("ssl_check_hostname") == "true"


@pytest.mark.parametrize("terraform_path", TERRAFORM_FILES)
def test_cache_is_not_open_to_public_network(terraform_path: str) -> None:
    block = _resource_block(
        (ROOT / terraform_path).read_text(), "azurerm_redis_cache", "main"
    )
    assert re.search(r"public_network_access_enabled\s*=\s*false\b", block)


@pytest.mark.parametrize("terraform_path", TERRAFORM_FILES)
@pytest.mark.parametrize("client_name", sorted(CLIENTS))
def test_published_url_does_not_send_the_access_key_to_a_different_name(
    monkeypatch: pytest.MonkeyPatch,
    trust: TrustMaterial,
    terraform_path: str,
    client_name: str,
) -> None:
    with Impostor(trust.certificate, trust.private_key) as impostor:
        _use_published_url(
            monkeypatch, published_url(terraform_path, impostor.port), trust.ca_file
        )
        authenticated = _authenticated(CLIENTS[client_name])
    assert (authenticated, impostor.saw_access_key()) == (False, False)


@pytest.mark.parametrize("terraform_path", TERRAFORM_FILES)
def test_published_url_rejects_an_untrusted_certificate(
    monkeypatch: pytest.MonkeyPatch,
    trust: TrustMaterial,
    terraform_path: str,
) -> None:
    with Impostor(trust.certificate, trust.private_key) as impostor:
        monkeypatch.setenv("PYTHON_ENV", "staging")
        monkeypatch.setenv("REDIS_URL", published_url(terraform_path, impostor.port))
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        _redirect_cache_host(monkeypatch)
        authenticated = _authenticated(_cache_client)
    assert authenticated is False
    assert impostor.saw_access_key() is False


@pytest.mark.parametrize("terraform_path", TERRAFORM_FILES)
def test_inventory_client_refuses_a_different_name(
    monkeypatch: pytest.MonkeyPatch,
    trust: TrustMaterial,
    terraform_path: str,
) -> None:
    """The inventory provider passes hostname checking itself.

    redis-py keeps that keyword when the URL omits it. This client must keep
    refusing a trusted certificate for another name.
    """

    with Impostor(trust.certificate, trust.private_key) as impostor:
        monkeypatch.setenv("SSL_CERT_FILE", str(trust.ca_file))
        _redirect_cache_host(monkeypatch)
        url = published_url(terraform_path, impostor.port)

        def connect() -> None:
            client = Redis.from_url(
                url,
                ssl_check_hostname=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            try:
                client.ping()
            finally:
                client.close()

        authenticated = _authenticated(connect)
    assert authenticated is False
    assert impostor.saw_access_key() is False
