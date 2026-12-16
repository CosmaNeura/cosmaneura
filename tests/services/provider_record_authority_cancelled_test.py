from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

import app.configuration.scribe_cancellation as cancellation_configuration
from app.services import provider_record_authority, scribe_catalog_rows
from app.services.scribe_cancellation_contract import CancellationSettings

from activemodel.session_manager import get_session
from app.models.appointment import Appointment
from app.models.authority import AuthorityPersonBinding
from app.models.patient import Patient
from app.models.practice import Practice, PracticeMember

from tests.services.doctor_access_test import (
    _cancelled_entitled_doctor,
    _doctor,
    _entitled_practice,
    _record_cancellation,
)


def test_current_practice_denies_cancelled_doctor_during_export_window(monkeypatch):
    now = datetime.now(UTC)
    doctor = _cancelled_entitled_doctor(
        monkeypatch,
        label="cancel-current-practice",
        accepted_at=now - timedelta(days=1),
        export_until=now + timedelta(days=29),
    )
    member = PracticeMember.get(doctor_id=doctor.id)
    assert member is not None
    practice = Practice.get(id=member.practice_id)
    assert practice is not None
    practice.billing_exempt = False
    practice.save()
    assert practice.entitled(at=now) is False

    with (
        get_session() as session,
        pytest.raises(provider_record_authority.ProviderRecordScopeDenied),
    ):
        provider_record_authority._current_practice(session, doctor)


def test_catalog_record_denies_cancelled_doctor_during_export_window(monkeypatch):
    doctor = _doctor("cancel-catalog-record")
    practice, _ = _entitled_practice(doctor)
    patient = Patient(doctor_id=doctor.id, name="Synthetic patient").save()
    appointment = Appointment(
        doctor_id=doctor.id,
        patient_id=patient.id,
        appointment_date=datetime.now(UTC),
        external_id=None,
    ).save()

    def validate_record(session, binding):
        return scribe_catalog_rows.validate_unmapped_record(
            session,
            appointment=appointment,
            patient=patient,
            binding=binding,
            doctor_id=doctor.id,
            subject=doctor.clerk_id,
            link=SimpleNamespace(
                actor_id=binding.actor_id,
                tenant_id=binding.tenant_id,
                practice_id=practice.id,
            ),
        )

    with get_session() as session:
        scope = provider_record_authority.ensure_provider_record_scope(
            session=session,
            clerk_issuer="https://clerk.example.com",
            clerk_subject=doctor.clerk_id,
            record_ref=str(appointment.id),
        )
        binding_id = scope.binding_id
        session.commit()

    with get_session() as session:
        binding = session.get(AuthorityPersonBinding, binding_id)
        assert binding is not None and binding.actor_id is not None
        validate_record(session, binding)

    now = datetime.now(UTC)
    _record_cancellation(
        monkeypatch,
        doctor,
        accepted_at=now - timedelta(days=1),
        export_until=now + timedelta(days=29),
    )
    practice.billing_exempt = False
    practice.save()
    assert practice.entitled(at=now) is False

    with get_session() as session:
        binding = session.get(AuthorityPersonBinding, binding_id)
        assert binding is not None
        with pytest.raises(provider_record_authority.ProviderRecordScopeDenied):
            validate_record(session, binding)


def test_current_practice_keeps_entitlement_gate_without_cancellation(monkeypatch):
    monkeypatch.setattr(
        cancellation_configuration,
        "SCRIBE_CANCELLATION_SETTINGS",
        CancellationSettings(ledger_ready=True),
    )
    doctor = _doctor("live-current-practice")
    practice, _ = _entitled_practice(doctor)
    with get_session() as session:
        assert (
            provider_record_authority._current_practice(session, doctor).id
            == practice.id
        )

    practice.billing_exempt = False
    practice.save()
    with (
        get_session() as session,
        pytest.raises(provider_record_authority.ProviderRecordScopeDenied),
    ):
        provider_record_authority._current_practice(session, doctor)
