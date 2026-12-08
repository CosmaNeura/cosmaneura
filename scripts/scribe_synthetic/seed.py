"""Provision the dedicated Scribe automation fixtures in the synthetic database."""

import argparse
import os
import sys
from uuid import NAMESPACE_URL, uuid5

from scripts.seed_staging_manual_qa import validate_target

DATABASE = "cosmaneura_scribe_synthetic"
MARKER = "cosmaneura-scribe-synthetic-v1"
EMAIL = "scribe-automation+clerk_test@example.com"
PATIENTS = ("Alex Sample", "Robin Sample")


def clinician(users, password):
    # An email collision with a different external ID is rejected by Clerk on
    # creation. Never look up the occupant of the conflicting email address.
    matches = users.list(request={"external_id": [MARKER], "limit": 2})
    if not matches:
        return users.create(
            external_id=MARKER,
            email_address=[EMAIL],
            password=password,
            first_name="Synthetic",
            last_name="Scribe Automation",
            private_metadata={"synthetic_seed": MARKER},
        ).id
    if len(matches) != 1:
        raise ValueError("Ambiguous synthetic identity")
    user = matches[0]
    if (
        user.external_id != MARKER
        or (user.private_metadata or {}).get("synthetic_seed") != MARKER
        or user.banned is not False
        or user.locked is not False
        or not any(
            address.id == user.primary_email_address_id
            and address.email_address == EMAIL
            and address.verification
            and address.verification.status == "verified"
            for address in user.email_addresses
        )
    ):
        raise ValueError("Synthetic identity ownership mismatch")
    return user.id


def seed_rows(session, clerk_id):
    from datetime import UTC, datetime

    from sqlalchemy import and_
    from sqlalchemy.dialects.postgresql import insert
    from typeid import TypeID

    from app.models.appointment import Appointment
    from app.models.doctor import Doctor
    from app.models.patient import Patient

    def record_id(kind, name):
        return str(
            TypeID.from_uuid(uuid5(NAMESPACE_URL, f"{MARKER}/{kind}/{name}"), kind)
        )

    def insert_owned(model, values, owner):
        # On a colliding primary key inspect only the ownership predicates.
        # PostgreSQL returns no row if any of them fails. The caller rolls back
        # the whole fixture transaction and never hydrates the other record.
        statement = insert(model).values(**values)
        result = session.execute(
            statement.on_conflict_do_update(
                index_elements=[model.id],
                set_=owner,
                where=and_(
                    *(getattr(model, key) == value for key, value in owner.items())
                ),
            ).returning(model.id)
        ).scalar_one_or_none()
        if result is None:
            raise ValueError("Synthetic record ownership mismatch")

    doctor_id = record_id("doctor", "clinician")
    doctor_scope = {"email": EMAIL, "clerk_id": clerk_id}
    insert_owned(Doctor, {"id": doctor_id, **doctor_scope}, doctor_scope)
    for name in PATIENTS:
        patient_id = record_id("patient", name)
        scope = {"doctor_id": doctor_id, "name": f"SYNTHETIC SCRIBE - {name}"}
        insert_owned(Patient, {"id": patient_id, **scope}, scope)
        visit_scope = {
            "doctor_id": doctor_id,
            "patient_id": patient_id,
            "created_by_system": MARKER,
            "external_id": f"{MARKER}/{name}",
        }
        insert_owned(
            Appointment,
            {
                "id": record_id("appointment", name),
                "appointment_name": f"SYNTHETIC SCRIBE - {name}",
                "appointment_date": datetime.now(UTC).replace(tzinfo=None),
                **visit_scope,
            },
            visit_scope,
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--database-host", default="")
    args = parser.parse_args(argv)
    if not args.apply:
        print("Refused: explicit --apply required.", file=sys.stderr)
        return 1
    try:
        validate_target(dict(os.environ), args.database_host, DATABASE)
        password = os.environ.get("QA_SCRIBE_PASSWORD", "")
        if len(password) < 16:
            raise ValueError("Missing test-account password")
        from activemodel.session_manager import get_session
        from sqlalchemy import text

        from app.configuration.clerk import clerk

        with get_session() as session:
            if (
                session.execute(text("select current_database()")).scalar_one()
                != DATABASE
            ):
                raise ValueError("Wrong database")
            session.execute(
                text("select pg_advisory_xact_lock(hashtext(:marker))"),
                {"marker": MARKER},
            )
            seed_rows(session, clinician(clerk.users, password))
            session.commit()
    except Exception:
        print(
            "Seed refused or failed. Verify the synthetic target and fixture ownership.",
            file=sys.stderr,
        )
        return 1
    print("Synthetic Scribe clinician and visits ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
