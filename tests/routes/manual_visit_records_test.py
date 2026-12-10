"""CTO-53: signed-in doctor creates self-owned patients and appointments."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

from fastapi import status
from fastapi.testclient import TestClient

from app.jobs import start_zoom_capture as start_zoom_capture_job
from app.server import api_app
from app.services import recall, zoom_capture_authorization

from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.patient import Patient

from tests.factories import DoctorFactory, PatientFactory
from tests.routes.utils import get_clerk_dev_user


def _session_doctor() -> Doctor:
    _, _, clerk_user = get_clerk_dev_user()
    doctor = Doctor.find_or_create_by(clerk_id=clerk_user.id)
    if not doctor.email and clerk_user.email_addresses:
        doctor.email = clerk_user.email_addresses[0].email_address
        doctor.save()
    return doctor


def test_patient_create_for_signed_in_doctor(authenticated_client: TestClient):
    doctor = _session_doctor()
    response = authenticated_client.post(
        api_app.url_path_for("patient_create"),
        json={
            "name": "Synthetic Patient Example",
            "date_of_birth": "1990-05-06T00:00:00",
        },
    )
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["name"] == "Synthetic Patient Example"
    assert body["doctor_id"] == str(doctor.id)
    saved_patient = Patient.get(id=body["id"])
    assert saved_patient is not None
    assert saved_patient.doctor_id == doctor.id


def test_patient_create_rejects_client_doctor_id(authenticated_client: TestClient):
    other = DoctorFactory.build(email="other-doctor@example.test").save()
    response = authenticated_client.post(
        api_app.url_path_for("patient_create"),
        json={"name": "Synthetic Spoof Attempt", "doctor_id": str(other.id)},
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert Patient.where(Patient.name == "Synthetic Spoof Attempt").count() == 0


def test_appointment_create_for_signed_in_doctor(authenticated_client: TestClient):
    doctor = _session_doctor()
    patient = PatientFactory.build(
        doctor_id=doctor.id, name="Synthetic Appt Patient"
    ).save()
    response = authenticated_client.post(
        api_app.url_path_for("appointment_create"),
        json={
            "patient_id": str(patient.id),
            "appointment_date": datetime(2030, 1, 15, 14, 30, tzinfo=UTC).isoformat(),
            "appointment_name": "Follow-up visit",
        },
    )
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["doctor_id"] == str(doctor.id)
    assert body["patient_id"] == str(patient.id)
    assert body["patient_name"] == "Synthetic Appt Patient"
    assert body["created_by_system"] == "gui"
    assert body["external_id"] is None
    saved_appointment = Appointment.get(id=body["id"])
    assert saved_appointment is not None
    assert saved_appointment.doctor_id == doctor.id


def test_appointment_create_rejects_other_doctor_patient(
    authenticated_client: TestClient,
):
    _session_doctor()
    other = DoctorFactory.build(email="cross-doctor@example.test").save()
    foreign = PatientFactory.build(
        doctor_id=other.id, name="Foreign Synthetic Patient"
    ).save()
    response = authenticated_client.post(
        api_app.url_path_for("appointment_create"),
        json={
            "patient_id": str(foreign.id),
            "appointment_date": "2030-02-01T10:00:00+00:00",
        },
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert Appointment.where(Appointment.patient_id == foreign.id).count() == 0


def test_appointment_create_rejects_client_doctor_id(
    authenticated_client: TestClient,
):
    doctor = _session_doctor()
    patient = PatientFactory.build(doctor_id=doctor.id, name="Owned Synthetic").save()
    other = DoctorFactory.build(email="spoof-owner@example.test").save()
    response = authenticated_client.post(
        api_app.url_path_for("appointment_create"),
        json={
            "patient_id": str(patient.id),
            "appointment_date": "2030-03-01T10:00:00+00:00",
            "doctor_id": str(other.id),
        },
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_appointment_create_triggers_no_bot_or_join(
    authenticated_client: TestClient,
    monkeypatch,
):
    doctor = _session_doctor()
    patient = PatientFactory.build(
        doctor_id=doctor.id, name="No Bot Synthetic Patient"
    ).save()
    create_bot = MagicMock(side_effect=AssertionError("create_bot must not run"))
    queue_capture = MagicMock(side_effect=AssertionError("queue must not run"))
    authorize = MagicMock(side_effect=AssertionError("authorize must not run"))
    monkeypatch.setattr(recall, "create_bot", create_bot)
    monkeypatch.setattr(start_zoom_capture_job, "queue", queue_capture)
    monkeypatch.setattr(
        zoom_capture_authorization, "authorize_capture_for_appointment", authorize
    )
    response = authenticated_client.post(
        api_app.url_path_for("appointment_create"),
        json={
            "patient_id": str(patient.id),
            "appointment_date": "2030-04-01T16:00:00+00:00",
        },
    )
    assert response.status_code == status.HTTP_200_OK
    create_bot.assert_not_called()
    queue_capture.assert_not_called()
    authorize.assert_not_called()
