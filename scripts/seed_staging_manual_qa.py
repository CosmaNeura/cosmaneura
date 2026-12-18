"""Dry-run-first manual QA bootstrap. No app import before target validation."""

import argparse
import contextlib
import hashlib
import hmac
import os
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

EMAILS = ("biller@cosmaneura.com", "doctor@cosmaneura.com")
DEFAULT_POSTGRES_PORT = 5432
DATABASE_TARGET_ERROR = (
    "Database does not match the independently verified staging target "
    "with sslmode=verify-full and an explicit sslrootcert CA bundle"
)


@dataclass(frozen=True)
class DatabaseTarget:
    url: str
    host: str
    port: int
    database: str
    sslrootcert: str


def _validated_ca_bundle(value: str) -> str:
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError(DATABASE_TARGET_ERROR)
    try:
        contents = path.read_bytes()
    except OSError:
        raise ValueError(DATABASE_TARGET_ERROR) from None
    if b"-----BEGIN CERTIFICATE-----" not in contents:
        raise ValueError(DATABASE_TARGET_ERROR)
    return value


def validate_database_url(value: str, host: str, database: str) -> DatabaseTarget:
    """Accept only a hostname-verifying TLS connection to the pinned target."""
    if (
        not host
        or not database
        or not value
        or len(value) > 8192
        or any(
            c.isspace() or unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value
        )
    ):
        raise ValueError(DATABASE_TARGET_ERROR)
    try:
        url = urlsplit(value)
        port = url.port or DEFAULT_POSTGRES_PORT
        pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise ValueError(DATABASE_TARGET_ERROR) from None
    query = dict(pairs)
    if (
        url.scheme not in {"postgresql", "postgresql+psycopg"}
        or url.netloc.count("@") != 1
        or "," in url.netloc
        or url.hostname != host
        or url.path != f"/{database}"
        or url.fragment
        or not url.username
        or not url.password
        or len(pairs) != len(query)
        or set(query) != {"sslmode", "sslrootcert"}
        or query["sslmode"] != "verify-full"
    ):
        raise ValueError(DATABASE_TARGET_ERROR)
    sslrootcert = _validated_ca_bundle(query["sslrootcert"])

    # The engine connects with SQLAlchemy's reading of the URL, so it must agree.
    from sqlalchemy.engine import make_url

    try:
        engine_url = make_url(value)
    except Exception:
        raise ValueError(DATABASE_TARGET_ERROR) from None
    if (
        engine_url.host != host
        or (engine_url.port or DEFAULT_POSTGRES_PORT) != port
        or engine_url.database != database
        or dict(engine_url.query) != query
    ):
        raise ValueError(DATABASE_TARGET_ERROR)
    return DatabaseTarget(
        url=value, host=host, port=port, database=database, sslrootcert=sslrootcert
    )


def validate_target(env: dict[str, str], host: str, database: str) -> DatabaseTarget:
    """Operator pins must come from independently verified staging inventory."""
    if env.get("PYTHON_ENV") != "staging":
        raise ValueError("PYTHON_ENV must be staging")
    if env.get("QA_SYNTHETIC_ONLY") != "yes":
        raise ValueError(
            "Confirm the target is synthetic-only with QA_SYNTHETIC_ONLY=yes"
        )
    if env.get("AUTO_MIGRATE_ON_STARTUP", "").lower() != "false":
        raise ValueError("AUTO_MIGRATE_ON_STARTUP must be false")
    target = validate_database_url(env.get("DATABASE_URL", ""), host, database)
    key = env.get("CLERK_PRIVATE_KEY", "")
    pin = env.get("QA_CLERK_KEY_SHA256", "")
    if (
        not key.startswith("sk_test_")
        or len(pin) != 64
        or not hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(), pin)
    ):
        raise ValueError("Clerk test key does not match the staging key fingerprint")
    if env.get("STRIPE_LIVE_MODE", "").lower() != "false":
        raise ValueError("STRIPE_LIVE_MODE must explicitly be false")
    if not env.get("STRIPE_SECRET_KEY", "").startswith(("sk_test_", "rk_test_")):
        raise ValueError("A Stripe test-mode key is required; live keys are refused")
    return target


def bind_database_target(target: DatabaseTarget) -> None:
    """Connect only with the validated URL and refuse any unverified session.

    libpq reads PG* variables (for example PGSSLMODE, PGSSLROOTCERT, PGHOSTADDR,
    PGSERVICE) for anything the URL leaves unset, so none may leak in.
    """
    for name in [name for name in os.environ if name.startswith("PG")]:
        del os.environ[name]
    os.environ["PGGSSENCMODE"] = "disable"
    os.environ["DATABASE_URL"] = target.url

    from sqlalchemy import event
    from sqlalchemy.pool import Pool

    def require_verified_session(dbapi_connection: Any, _record: Any) -> None:
        try:
            pgconn = dbapi_connection.pgconn
            info = dbapi_connection.info
            options = {option.keyword: option.val for option in pgconn.info}
            verified = (
                pgconn.ssl_in_use is True
                and options.get(b"sslmode") == b"verify-full"
                and options.get(b"sslrootcert") == os.fsencode(target.sslrootcert)
                and info.host == target.host
                and info.port == target.port
                and info.dbname == target.database
            )
        except Exception:
            verified = False
        if not verified:
            with contextlib.suppress(Exception):
                dbapi_connection.close()
            raise ConnectionRefusedError("unverified staging database session")

    event.listen(Pool, "connect", require_verified_session)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("accounts", "fixtures"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--database-host", default="")
    parser.add_argument("--database-name", default="")
    parser.add_argument("--practice-id", default="")
    args = parser.parse_args(argv)
    if not args.apply:
        print("DRY RUN: no connections, imports, or writes")
        print("accounts: create seed-owned identities; preserve existing passwords")
        print("biller@cosmaneura.com: owner (billing and clinical)")
        print("doctor@cosmaneura.com: workforce (clinical, no owner billing controls)")
        print(
            "fixtures: synthetic patients and visits after real onboarding and test Checkout"
        )
        return 0
    try:
        target = validate_target(
            dict(os.environ), args.database_host, args.database_name
        )
        if args.phase == "fixtures" and not args.practice_id.startswith("practice_"):
            raise ValueError("fixtures requires the exact QA --practice-id")
        passwords = {
            email: os.environ.get(variable, "")
            for email, variable in zip(
                EMAILS, ("QA_BILLER_PASSWORD", "QA_DOCTOR_PASSWORD"), strict=True
            )
        }
        if args.phase == "accounts" and any(len(p) < 16 for p in passwords.values()):
            raise ValueError("Set both QA password variables (16 characters minimum)")
        bind_database_target(target)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        # Import-time application setup is preserved, but migration is disabled
        # and every explicit target/secret guard has already passed.
        if args.phase == "accounts":
            from app.configuration.clerk import provision_manual_qa_users

            provision_manual_qa_users(passwords)
            print(
                "QA identities ready; complete the one-time onboarding in the runbook"
            )
        else:
            from app.services.manual_qa_seed import seed_manual_qa_fixtures

            seed_manual_qa_fixtures(args.practice_id)
            print("Synthetic QA patients and visits ready; existing data unchanged")
        return 0
    except Exception:
        # Vendor/driver exceptions can contain credentials or response bodies.
        # Do not print them, even in verbose mode. Detailed troubleshooting is
        # via the operator runbook, not a secret-bearing traceback.
        print(
            "Seed refused or failed. Check target, account ownership, onboarding, and runtime configuration.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
