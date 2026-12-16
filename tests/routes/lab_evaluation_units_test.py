import pytest
from fastapi import status
from fastapi.testclient import TestClient

import app.services.reference_labs_gate as lab_gate
from app.server import api_app

from app.models.doctor import Doctor

from tests.factories import PatientFactory
from tests.routes.utils import get_clerk_dev_user


def test_evaluation_returns_bounds_only_in_comparable_units(
    authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(lab_gate, "REFERENCE_LABS_ENABLED", True)
    _, _, clerk_user = get_clerk_dev_user()
    doctor = Doctor.find_or_create_by(clerk_id=clerk_user.id)
    patient = PatientFactory.build(doctor_id=doctor.id, name="Jane Testperson").save()

    response = authenticated_client.post(
        api_app.url_path_for("lab_panel_create", patient_id=str(patient.id)),
        json={
            "results": [
                {"name": "LDL", "value": 3.0, "unit": "mmol/L"},
                {"name": "Vitamin D", "value": 50, "unit": "IU"},
            ]
        },
    )
    assert response.status_code == status.HTTP_200_OK

    response = authenticated_client.get(
        api_app.url_path_for("lab_evaluations", patient_id=str(patient.id))
    )
    assert response.status_code == status.HTTP_200_OK
    entries = {entry["biomarker"]: entry for entry in response.json()["entries"]}
    ldl = entries["ldl_c"]
    assert (ldl["value"], ldl["unit"], ldl["classification"]) == (
        3.0,
        "mmol/L",
        "within_standard",
    )
    assert ldl["standard_high"] == pytest.approx(130 / 38.67)
    assert ldl["optimal_high"] == pytest.approx(100 / 38.67)
    assert ldl["standard_low"] is None
    assert ldl["optimal_low"] is None

    vitamin_d = entries["vitamin_d_25oh"]
    assert vitamin_d["classification"] == "no_range"
    for bound in ("standard_low", "standard_high", "optimal_low", "optimal_high"):
        assert vitamin_d[bound] is None
