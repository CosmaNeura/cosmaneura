"""Manual patient/appointment creates for the signed-in Core doctor UI.

Ownership always comes from the session doctor. Never schedules a bot/recorder.
"""

from __future__ import annotations

from datetime import datetime

from activemodel.types import TypeIDType
from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.patient import Patient


class OwnedPatientNotFound(Exception):
    """Patient id is missing or belongs to another doctor."""


def create_patient(
    *,
    doctor: Doctor,
    name: str,
    date_of_birth: datetime | None = None,
) -> Patient:
    dob = None
    if date_of_birth is not None:
        dob = date_of_birth.replace(hour=0, minute=0, second=0, microsecond=0)
    return Patient(
        doctor_id=doctor.id,
        name=name.strip(),
        date_of_birth=dob,
    ).save()


def create_appointment(
    *,
    doctor: Doctor,
    patient_id: TypeIDType | str,
    appointment_date: datetime,
    appointment_name: str | None = None,
) -> Appointment:
    patient = Patient.get(id=patient_id, doctor_id=doctor.id)
    if patient is None:
        raise OwnedPatientNotFound

    label = appointment_name.strip() if appointment_name else None
    appointment = Appointment(
        doctor_id=doctor.id,
        patient_id=patient.id,
        appointment_date=appointment_date,
        external_id=None,
        appointment_name=label or None,
        created_by_system="gui",
    ).save()
    appointment.patient = patient
    return appointment
