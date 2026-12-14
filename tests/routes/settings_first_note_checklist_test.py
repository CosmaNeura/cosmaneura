"""Settings wire for first-note checklist eligibility (synthetic only)."""

from datetime import timedelta

from fastapi.testclient import TestClient

from app.server import api_app
from app.services.first_note_checklist import FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER

from app.models.doctor import Doctor
from app.models.practice import PracticeAcquisitionSource

from tests.routes.utils import get_clerk_dev_user, provision_practice_in_force


def _authed_doctor() -> Doctor:
    _, _, clerk_user = get_clerk_dev_user()
    return Doctor.find_or_create_by(clerk_id=clerk_user.id)


def test_managed_practice_settings_are_not_checklist_eligible(
    authenticated_client: TestClient,
):
    practice = provision_practice_in_force(_authed_doctor())
    assert practice.acquisition_source == PracticeAcquisitionSource.managed.value

    body = authenticated_client.get(api_app.url_path_for("settings_data")).json()
    assert body["first_note_checklist_eligible"] is False


def test_new_self_serve_practice_settings_are_checklist_eligible(
    authenticated_client: TestClient,
):
    practice = provision_practice_in_force(_authed_doctor())
    practice.acquisition_source = PracticeAcquisitionSource.public_self_service.value
    practice.created_at = FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER + timedelta(minutes=5)
    practice.save()

    body = authenticated_client.get(api_app.url_path_for("settings_data")).json()
    assert body["first_note_checklist_eligible"] is True


def test_self_serve_practice_before_cutoff_is_not_checklist_eligible(
    authenticated_client: TestClient,
):
    practice = provision_practice_in_force(_authed_doctor())
    practice.acquisition_source = PracticeAcquisitionSource.public_self_service.value
    practice.created_at = FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER - timedelta(days=1)
    practice.save()

    body = authenticated_client.get(api_app.url_path_for("settings_data")).json()
    assert body["first_note_checklist_eligible"] is False
