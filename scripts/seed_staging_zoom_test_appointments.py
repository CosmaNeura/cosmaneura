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
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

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

# Lab top-up mode (--lab). Each staging lab is an existing synthetic Clerk test
# doctor; this script never creates one.
LAB_DOCTOR_EMAILS = {
    "A": "scribe-lab-a+clerk_test@cosmaneura.com",
    "B": "scribe-lab-b+clerk_test@cosmaneura.com",
}
TOPUP_VERSION = "zoom-lab-topup-v1"
TOPUP_CREATED_BY_SYSTEM = "zoom_lab_topup"
TOPUP_WINDOW = timedelta(days=30)
DEFAULT_FLOOR = 6
DEFAULT_MIN_NEW = 2
MAX_NEW_PER_RUN = 20
EASTERN = ZoneInfo("America/New_York")

_PROD_NAME = re.compile(r"(^|[^a-z0-9])prod(uction)?([^a-z0-9]|$)")


class SeedRefused(ValueError):
    """A safety check said no. The message never contains a URL or a secret."""


def looks_like_production(value: str) -> bool:
    return _PROD_NAME.search(value.lower()) is not None


def validate_target(env: Mapping[str, str], host: str, database: str) -> None:
    """Refuse unless the environment positively says staging."""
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
    if (
        url.scheme not in {"postgresql", "postgresql+psycopg"}
        or url.hostname != host.lower()
        or url.path != f"/{database}"
        or url.query
        or url.fragment
    ):
        raise SeedRefused(
            "DATABASE_URL does not match the verified staging host and name"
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


class LabTopUp:
    """Keep a staging lab stocked with bindable synthetic appointments.

    "Bindable" mirrors what Zoom capture authorization accepts
    (app/services/zoom_capture_authorization.py): the appointment and its
    patient belong to the lab doctor, there is no AIVisitTranscript for it, and
    no Zoom meeting is linked to it. On top of that it must be future-dated and
    inside the 30-day window. Each run tops up to `floor` and always adds at
    least `min_new` fresh rows, so a tester never finds the stock used up.
    Rows are only ever added; nothing is edited, moved or deleted.
    """

    @staticmethod
    def patient_name(lab: str) -> str:
        return f"SYNTHETIC ZOOM TEST - Lab {lab} Patient (NOT A REAL PERSON)"

    @staticmethod
    def naive_utc(now: datetime) -> datetime:
        if now.tzinfo is not None:
            now = now.astimezone(timezone.utc).replace(tzinfo=None)
        return now

    @staticmethod
    def find_doctor(session: Any, models: Any, lab: str) -> Any:
        email = LAB_DOCTOR_EMAILS.get(lab)
        if email is None:
            raise SeedRefused(f"--lab must be one of {', '.join(LAB_DOCTOR_EMAILS)}")
        doctor = session.exec(
            select(models.Doctor).where(models.Doctor.email == email)
        ).one_or_none()
        if doctor is None or getattr(doctor, "deleted_at", None) is not None:
            raise SeedRefused(f"The lab {lab} test doctor does not exist")
        return doctor

    @staticmethod
    def is_bindable(
        session: Any, models: Any, doctor: Any, appointment: Any, now: datetime
    ) -> bool:
        now = LabTopUp.naive_utc(now)
        if appointment.doctor_id != doctor.id:
            return False
        if not now < appointment.appointment_date <= now + TOPUP_WINDOW:
            return False
        patient = session.get(models.Patient, appointment.patient_id)
        if patient is None or patient.doctor_id != doctor.id:
            return False
        transcript = session.exec(
            select(models.AIVisitTranscript)
            .where(models.AIVisitTranscript.appointment_id == appointment.id)
            .limit(1)
        ).first()
        if transcript is not None:
            return False
        linked = session.exec(
            select(models.ZoomMeeting)
            .where(models.ZoomMeeting.appointment_id == appointment.id)
            .limit(1)
        ).first()
        return linked is None

    @staticmethod
    def bindable(session: Any, models: Any, doctor: Any, now: datetime) -> list[Any]:
        naive = LabTopUp.naive_utc(now)
        candidates = session.exec(
            select(models.Appointment).where(
                models.Appointment.doctor_id == doctor.id,
                models.Appointment.appointment_date > naive,
                models.Appointment.appointment_date <= naive + TOPUP_WINDOW,
            )
        ).all()
        return sorted(
            (
                a
                for a in candidates
                if LabTopUp.is_bindable(session, models, doctor, a, naive)
            ),
            key=lambda a: (a.appointment_date, str(a.id)),
        )

    @staticmethod
    def needed(before: int, floor: int, min_new: int) -> int:
        return max(min_new, floor - before)

    @staticmethod
    def planned(lab: str, now: datetime, count: int) -> list[dict[str, Any]]:
        """Fresh keys per run; dates one to `count` days ahead at 14:00 UTC.

        Days wrap inside the window so every row stays bindable on creation.
        """
        naive = LabTopUp.naive_utc(now)
        stamp = naive.strftime("%Y%m%dT%H%M%S")
        start = naive.replace(hour=14, minute=0, second=0, microsecond=0)
        max_days = TOPUP_WINDOW.days - 1
        return [
            {
                "external_id": f"{TOPUP_VERSION}:{lab}:{stamp}:{n}",
                "appointment_date": start + timedelta(days=(n - 1) % max_days + 1),
                "appointment_name": f"SYNTHETIC ZOOM TEST - Lab {lab} {stamp}-{n}",
            }
            for n in range(1, count + 1)
        ]

    @staticmethod
    def run(
        session: Any,
        models: Any,
        lab: str,
        now: datetime,
        floor: int,
        min_new: int,
    ) -> dict[str, Any]:
        """Add fresh rows; the caller commits. Returns before/new/after."""
        doctor = LabTopUp.find_doctor(session, models, lab)
        before = LabTopUp.bindable(session, models, doctor, now)
        count = LabTopUp.needed(len(before), floor, min_new)
        if count > MAX_NEW_PER_RUN:
            raise SeedRefused(f"Refusing to add more than {MAX_NEW_PER_RUN} rows")
        plans = LabTopUp.planned(lab, now, count)
        for plan in plans:
            clash = session.exec(
                select(models.Appointment).where(
                    models.Appointment.external_id == plan["external_id"]
                )
            ).first()
            if clash is not None:
                raise SeedRefused("A fresh top-up key already exists; rerun later")

        name = LabTopUp.patient_name(lab)
        patient = session.exec(
            select(models.Patient).where(
                models.Patient.doctor_id == doctor.id,
                models.Patient.name == name,
            )
        ).first()
        if patient is None:
            patient = models.Patient(doctor_id=doctor.id, name=name)
            session.add(patient)
            session.flush()
        created = []
        for plan in plans:
            row = models.Appointment(
                doctor_id=doctor.id,
                patient_id=patient.id,
                created_by_system=TOPUP_CREATED_BY_SYSTEM,
                appointment_notes_preview=APPOINTMENT_NOTES,
                **plan,
            )
            session.add(row)
            created.append(row)
        session.flush()
        after = LabTopUp.bindable(session, models, doctor, now)
        new_ids = {str(r.id) for r in created}
        if not new_ids <= {str(a.id) for a in after}:
            raise SeedRefused("A new row did not pass the bindable check")
        return {"before": len(before), "created": created, "after": len(after)}

    @staticmethod
    def eastern(value: datetime) -> str:
        aware = value.replace(tzinfo=timezone.utc).astimezone(EASTERN)
        return aware.strftime("%a %d %b %Y %I:%M %p ET")

    @staticmethod
    def report(lab: str, result: dict[str, Any]) -> str:
        lines = [f"lab {lab}: bindable before = {result['before']}"]
        for row in result["created"]:
            lines.append(
                f"new: {row.appointment_name} | {LabTopUp.eastern(row.appointment_date)}"
                f" | {row.id}"
            )
        lines.append(f"lab {lab}: bindable after = {result['after']}")
        return "\n".join(lines)


def _load_models() -> Any:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    # Importing the app runs its setup. The target checks have already passed
    # and AUTO_MIGRATE_ON_STARTUP is false, so no migration runs.
    from app.configuration.database import database_url
    from app.environments import is_staging

    from app.models.ai_visit_transcript import AIVisitTranscript
    from app.models.appointment import Appointment
    from app.models.doctor import Doctor
    from app.models.patient import Patient
    from app.models.zoom_meeting import ZoomMeeting

    if not is_staging():
        raise SeedRefused("The application does not report staging")
    resolved = urlsplit(database_url())
    return SimpleNamespace(
        Doctor=Doctor,
        Patient=Patient,
        Appointment=Appointment,
        AIVisitTranscript=AIVisitTranscript,
        ZoomMeeting=ZoomMeeting,
        resolved_host=resolved.hostname,
        resolved_path=resolved.path,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--database-host", default="")
    parser.add_argument("--database-name", default="")
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT)
    parser.add_argument(
        "--lab", default=None, help="top-up mode for a staging lab (A or B)"
    )
    parser.add_argument("--floor", type=int, default=DEFAULT_FLOOR)
    parser.add_argument("--min-new", type=int, default=DEFAULT_MIN_NEW)
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.count <= MAX_COUNT:
            raise SeedRefused(f"--count must be 1 to {MAX_COUNT}")
        if args.lab is not None:
            if args.lab not in LAB_DOCTOR_EMAILS:
                raise SeedRefused(
                    f"--lab must be one of {', '.join(LAB_DOCTOR_EMAILS)}"
                )
            if not 0 <= args.floor <= MAX_NEW_PER_RUN:
                raise SeedRefused(f"--floor must be 0 to {MAX_NEW_PER_RUN}")
            if not 1 <= args.min_new <= MAX_NEW_PER_RUN:
                raise SeedRefused(f"--min-new must be 1 to {MAX_NEW_PER_RUN}")
        validate_target(dict(os.environ), args.database_host, args.database_name)
    except SeedRefused as exc:
        print(f"Seed refused: {exc}", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc)
    if args.lab is not None:
        return _main_topup(args, now)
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
        models = _load_models()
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


def _main_topup(args: argparse.Namespace, now: datetime) -> int:
    lab = args.lab
    if not args.apply:
        print("DRY RUN: no connections, imports, or writes")
        print(f"lab {lab}: doctor {LAB_DOCTOR_EMAILS[lab]}")
        print(f"patient: {LabTopUp.patient_name(lab)}")
        print(
            f"would add max({args.min_new}, {args.floor} - bindable) fresh rows;"
            " first ones:"
        )
        for plan in LabTopUp.planned(lab, now, args.min_new):
            print(
                f"appointment: {plan['appointment_name']} at "
                f"{LabTopUp.eastern(plan['appointment_date'])}"
            )
        print("Add --apply to write; existing rows are kept, never changed.")
        return 0
    try:
        models = _load_models()
        if (
            models.resolved_host != args.database_host.lower()
            or models.resolved_path != f"/{args.database_name}"
        ):
            raise SeedRefused("The application database does not match the pins")
        from activemodel.session_manager import get_session

        with get_session() as session:
            result = LabTopUp.run(session, models, lab, now, args.floor, args.min_new)
            text = LabTopUp.report(lab, result)
            session.commit()
        print(text)
        return 0
    except SeedRefused as exc:
        print(f"Seed refused: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print(
            "Seed failed. Check target, doctor and runtime configuration.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
