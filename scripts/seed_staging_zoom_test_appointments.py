"""Staging-only synthetic appointments for the Zoom meeting-bot test window.

Creates one obviously fake patient and a few fake upcoming appointments for the
existing staging test doctor, so a tester can bind a Zoom meeting to an
appointment. Nothing here creates or changes a doctor, an account, billing, a
note or a transcript.

Safety, in order:
- Dry run by default. It prints the plan and never imports the app, connects to
  a database, or writes. Nothing is written without --apply.
- Fails closed. Every check must positively say staging; a missing or unknown
  value is a refusal. The checks run before the app is imported, because
  importing the app configures the database (and could run migrations).
- Refuses a production-looking database host or name, even if the pins match.
- Connects only with sslmode=verify-full and an explicit sslrootcert, so the
  password is never sent to a server whose certificate and hostname are unchecked.
- Idempotent. Rows are keyed by a fixed external id, so a rerun adds nothing
  and never moves, edits or deletes an existing row.

Operator inputs follow docs/testing/STAGING_MANUAL_QA.md: the database host and
name pins come from the verified staging inventory, never from the URL being
checked.
"""

import argparse
import os
import re
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qsl, unquote, urlsplit

from sqlalchemy.engine import URL
from sqlmodel import select

# The staging application's dedicated Zoom test doctor (see
# docs/flight-plans/2026-09-02-zoom-recall-operational-stabilization.md). The
# doctor must already exist; this script never creates one.
STAGING_TEST_DOCTOR_EMAIL = "zoom-reviewer@cosmaneura.com"

SEED_VERSION = "zoom-limit-seed-v1"
CREATED_BY_SYSTEM = "zoom_limit_seed"
PATIENT_NAME = "SYNTHETIC ZOOM TEST - Pat Example (NOT A REAL PERSON)"
APPOINTMENT_NOTES = "Fictional test visit. No real patient information."
DEFAULT_COUNT = 3
MAX_COUNT = 10

_PROD_NAME = re.compile(r"(^|[^a-z0-9])prod(uction)?([^a-z0-9]|$)")
# Shape-only: absolute path of ordinary path characters. Never opened or logged.
_SSLROOTCERT_PATH = re.compile(r"^/[A-Za-z0-9._/-]+$")
_REQUIRED_SSLMODE = "verify-full"
_REQUIRED_QUERY_KEYS = frozenset({"sslmode", "sslrootcert"})


class SeedRefused(ValueError):
    """A safety check said no. The message never contains a URL or a secret."""


def looks_like_production(value: str) -> bool:
    return _PROD_NAME.search(value.lower()) is not None


def _sslrootcert_path_shape_ok(value: str) -> bool:
    """True when sslrootcert is a non-empty absolute path with no traversal."""
    if not value or any(
        ord(character) < 32 or ord(character) == 127 for character in value
    ):
        return False
    if _SSLROOTCERT_PATH.fullmatch(value) is None:
        return False
    parts = value.split("/")
    # Absolute paths split to an empty leading component; reject empty, `.`, `..`.
    return parts[0] == "" and not any(part in {"", ".", ".."} for part in parts[1:])


def validate_target(env: Mapping[str, str], host: str, database: str) -> URL:
    """Refuse unless the environment positively says staging.

    Returns the connection as discrete parameters with hostname-verifying TLS.
    Only this object is handed to the driver; DATABASE_URL is not parsed again.
    """
    if env.get("PYTHON_ENV") != "staging":
        raise SeedRefused("PYTHON_ENV must be exactly staging")
    if env.get("STAGING_SEED_SYNTHETIC_ONLY") != "yes":
        raise SeedRefused(
            "Confirm the target is synthetic-only with STAGING_SEED_SYNTHETIC_ONLY=yes"
        )
    if env.get("AUTO_MIGRATE_ON_STARTUP", "").lower() != "false":
        raise SeedRefused("AUTO_MIGRATE_ON_STARTUP must be false")
    if not host or not database:
        raise SeedRefused("--database-host and --database-name are required")
    if looks_like_production(host) or looks_like_production(database):
        raise SeedRefused("Database host or name looks like production")
    if "staging" not in host.lower():
        raise SeedRefused("Database host must be a staging host")
    url = urlsplit(env.get("DATABASE_URL", ""))
    try:
        port = url.port
    except ValueError:
        raise SeedRefused(
            "DATABASE_URL does not match the verified staging host and name"
        ) from None
    if (
        url.scheme not in {"postgresql", "postgresql+psycopg"}
        or url.hostname != host.lower()
        or url.path != f"/{database}"
        or url.fragment
    ):
        raise SeedRefused(
            "DATABASE_URL does not match the verified staging host and name"
        )
    pairs = parse_qsl(url.query, keep_blank_values=True)
    keys = [key for key, _value in pairs]
    query = dict(pairs)
    if (
        len(pairs) != len(set(keys))
        or set(keys) != _REQUIRED_QUERY_KEYS
        or query["sslmode"] != _REQUIRED_SSLMODE
    ):
        raise SeedRefused(
            "query: only sslmode=verify-full with an explicit sslrootcert allowed"
        )
    if not _sslrootcert_path_shape_ok(query["sslrootcert"]):
        raise SeedRefused(
            "query: sslrootcert must be a non-empty absolute path without traversal"
        )
    return URL.create(
        "postgresql+psycopg",
        username=None if url.username is None else unquote(url.username),
        password=None if url.password is None else unquote(url.password),
        host=url.hostname,
        port=port,
        database=database,
        query={"sslmode": _REQUIRED_SSLMODE, "sslrootcert": query["sslrootcert"]},
    )


def planned_appointments(now: datetime, count: int) -> list[dict[str, Any]]:
    """Fixed names and keys; dates are one to `count` days ahead at 14:00."""
    start = now.replace(hour=14, minute=0, second=0, microsecond=0, tzinfo=None)
    return [
        {
            "external_id": f"{SEED_VERSION}:{n}",
            "appointment_date": start + timedelta(days=n),
            "appointment_name": f"SYNTHETIC ZOOM TEST - Visit {n}",
        }
        for n in range(1, count + 1)
    ]


def seed_appointments(
    session: Any, models: Any, now: datetime, count: int
) -> dict[str, int]:
    """Add the missing synthetic rows for the staging test doctor, nothing else.

    `models` supplies Doctor, Patient and Appointment so tests can use stand-ins.
    The caller commits; any error leaves nothing half-written.
    """
    doctor = session.exec(
        select(models.Doctor).where(models.Doctor.email == STAGING_TEST_DOCTOR_EMAIL)
    ).one_or_none()
    if doctor is None or getattr(doctor, "deleted_at", None) is not None:
        raise SeedRefused("The staging test doctor does not exist")

    patient = session.exec(
        select(models.Patient).where(
            models.Patient.doctor_id == doctor.id,
            models.Patient.name == PATIENT_NAME,
        )
    ).one_or_none()

    # Check every existing row before adding anything.
    existing: dict[str, Any] = {}
    for plan in planned_appointments(now, count):
        found = session.exec(
            select(models.Appointment).where(
                models.Appointment.doctor_id == doctor.id,
                models.Appointment.external_id == plan["external_id"],
            )
        ).one_or_none()
        if found is not None:
            if (
                patient is None
                or found.patient_id != patient.id
                or found.created_by_system != CREATED_BY_SYSTEM
            ):
                raise SeedRefused("An existing seed key belongs to something else")
            existing[plan["external_id"]] = found

    counts = {"patients_created": 0, "appointments_created": 0, "appointments_kept": 0}
    if patient is None:
        patient = models.Patient(doctor_id=doctor.id, name=PATIENT_NAME)
        session.add(patient)
        # Ids are assigned at INSERT time, so flush before using patient.id.
        session.flush()
        counts["patients_created"] = 1
    for plan in planned_appointments(now, count):
        if plan["external_id"] in existing:
            counts["appointments_kept"] += 1
            continue
        session.add(
            models.Appointment(
                doctor_id=doctor.id,
                patient_id=patient.id,
                created_by_system=CREATED_BY_SYSTEM,
                appointment_notes_preview=APPOINTMENT_NOTES,
                **plan,
            )
        )
        counts["appointments_created"] += 1
    return counts


def _load_models(bound_url: URL) -> Any:
    import activemodel
    from activemodel.session_manager import SessionManager

    if SessionManager._instance is not None:
        raise SeedRefused("The database was configured before the target checks")
    # The first init wins; the application's later init(DATABASE_URL) is ignored,
    # so the engine connects with this verified URL object. create_engine accepts
    # a URL in place of a string.
    activemodel.init(cast(str, bound_url))
    os.environ["DATABASE_URL"] = bound_url.render_as_string(hide_password=False)

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    # Importing the app runs its setup. The target checks have already passed
    # and AUTO_MIGRATE_ON_STARTUP is false, so no migration runs.
    from app.configuration.database import database_url
    from app.environments import is_staging

    from app.models.appointment import Appointment
    from app.models.doctor import Doctor
    from app.models.patient import Patient

    if SessionManager.get_instance()._database_url is not bound_url:
        raise SeedRefused("The application database is not the verified target")
    if not is_staging():
        raise SeedRefused("The application does not report staging")
    resolved = urlsplit(database_url())
    return SimpleNamespace(
        Doctor=Doctor,
        Patient=Patient,
        Appointment=Appointment,
        resolved_host=resolved.hostname,
        resolved_path=resolved.path,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--database-host", default="")
    parser.add_argument("--database-name", default="")
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT)
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.count <= MAX_COUNT:
            raise SeedRefused(f"--count must be 1 to {MAX_COUNT}")
        bound_url = validate_target(
            dict(os.environ), args.database_host, args.database_name
        )
    except SeedRefused as exc:
        print(f"Seed refused: {exc}", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc)
    if not args.apply:
        print("DRY RUN: no connections, imports, or writes")
        print(f"doctor: the existing staging test doctor ({STAGING_TEST_DOCTOR_EMAIL})")
        print(f"patient: {PATIENT_NAME}")
        for plan in planned_appointments(now, args.count):
            print(
                f"appointment: {plan['appointment_name']} at {plan['appointment_date']}"
            )
        print("Add --apply to write; existing rows are kept, never changed.")
        return 0

    try:
        models = _load_models(bound_url)
        if (
            models.resolved_host != args.database_host.lower()
            or models.resolved_path != f"/{args.database_name}"
        ):
            raise SeedRefused("The application database does not match the pins")
        from activemodel.session_manager import get_session

        with get_session() as session:
            counts = seed_appointments(session, models, now, args.count)
            session.commit()
        print(
            "Synthetic appointments ready: "
            + ", ".join(f"{key}={value}" for key, value in counts.items())
        )
        return 0
    except SeedRefused as exc:
        print(f"Seed refused: {exc}", file=sys.stderr)
        return 1
    except Exception:
        # Driver errors can carry connection strings; print nothing from them.
        print(
            "Seed failed. Check target, doctor and runtime configuration.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
