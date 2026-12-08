"""Offline tests for the seeder's lab top-up mode (--lab).

Run with --confcutdir=tests/offline. SQLite stand-in tables exercise the real
count and top-up body with synthetic rows only.
"""

import runpy
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest

from sqlalchemy.orm import registry
from sqlmodel import Field, Session, SQLModel, create_engine, select

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = runpy.run_path(str(ROOT / "scripts/seed_staging_zoom_test_appointments.py"))
LabTopUp = SCRIPT["LabTopUp"]

STAGING_HOST = "cosmaneura-staging-postgres.postgres.database.azure.com"
PROD_HOST = "cosmaneura-prod-postgres.postgres.database.azure.com"
NOW = datetime(2026, 12, 8, 14, 30, 0)
LAB_A = SCRIPT["LAB_DOCTOR_EMAILS"]["A"]


class TopModel(SQLModel, registry=registry()):
    pass


class TopDoctor(TopModel, table=True):
    id: str = Field(primary_key=True)
    email: str
    deleted_at: datetime | None = None


class TopPatient(TopModel, table=True):
    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True)
    doctor_id: str
    name: str


class TopAppointment(TopModel, table=True):
    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True)
    doctor_id: str
    patient_id: str
    external_id: str | None = None
    created_by_system: str | None = None
    appointment_date: datetime
    appointment_name: str | None = None
    appointment_notes_preview: str | None = None


class TopTranscript(TopModel, table=True):
    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True)
    appointment_id: str


class TopMeeting(TopModel, table=True):
    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True)
    doctor_id: str
    appointment_id: str | None = None


MODELS = SimpleNamespace(
    Doctor=TopDoctor,
    Patient=TopPatient,
    Appointment=TopAppointment,
    AIVisitTranscript=TopTranscript,
    ZoomMeeting=TopMeeting,
)


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://")
    TopModel.metadata.create_all(engine)

    @contextmanager
    def get_session():
        with Session(engine) as session:
            yield session

    with get_session() as session:
        session.add(TopDoctor(id="doc_a", email=LAB_A))
        session.add(TopDoctor(id="doc_other", email="other@example.test"))
        session.add(TopPatient(id="pat_a", doctor_id="doc_a", name="Synthetic Old"))
        session.add(TopPatient(id="pat_other", doctor_id="doc_other", name="Synth"))
        session.commit()
    yield get_session
    engine.dispose()


def add_appt(session, days=2.0, doctor="doc_a", patient="pat_a"):
    row = TopAppointment(
        doctor_id=doctor,
        patient_id=patient,
        appointment_date=NOW + timedelta(days=days),
    )
    session.add(row)
    session.flush()
    return row


def run(sessions, floor=6, min_new=2, now=NOW, lab="A"):
    with sessions() as session:
        result = LabTopUp.run(session, MODELS, lab, now, floor, min_new)
        ids = [str(r.id) for r in result["created"]]
        session.commit()
    return result, ids


def bindable_count(sessions, now=NOW):
    with sessions() as session:
        doctor = session.get(TopDoctor, "doc_a")
        return len(LabTopUp.bindable(session, MODELS, doctor, now))


def test_bindable_counts_only_rows_capture_would_accept(sessions):
    with sessions() as session:
        add_appt(session, 2)  # good
        add_appt(session, 29)  # good, inside the window
        add_appt(session, -1)  # past
        add_appt(session, 31)  # beyond 30 days
        add_appt(session, 3, doctor="doc_other", patient="pat_other")  # other lab
        add_appt(session, 3, patient="pat_other")  # patient of another doctor
        session.add(TopTranscript(appointment_id=add_appt(session, 4).id))
        session.add(
            TopMeeting(doctor_id="doc_a", appointment_id=add_appt(session, 5).id)
        )
        session.commit()
    assert bindable_count(sessions) == 2


@pytest.mark.parametrize(
    "before,floor,min_new,expected",
    [
        (0, 6, 2, 6),
        (4, 6, 2, 2),
        (5, 6, 2, 2),
        (6, 6, 2, 2),
        (9, 6, 2, 2),
        (0, 0, 1, 1),
    ],
)
def test_needed_tops_up_to_floor_and_always_adds_min_new(
    before, floor, min_new, expected
):
    assert LabTopUp.needed(before, floor, min_new) == expected


def test_empty_lab_is_topped_up_to_floor(sessions):
    result, ids = run(sessions)
    assert (result["before"], len(ids), result["after"]) == (0, 6, 6)
    assert bindable_count(sessions) == 6


def test_full_lab_still_gets_min_new_and_nothing_is_changed(sessions):
    run(sessions)
    with sessions() as session:
        before = sorted(
            (a.id, a.appointment_date, a.appointment_name)
            for a in session.exec(select(TopAppointment)).all()
        )
    result, ids = run(sessions, now=NOW + timedelta(minutes=1))
    assert (result["before"], len(ids), result["after"]) == (6, 2, 8)
    with sessions() as session:
        after = sorted(
            (a.id, a.appointment_date, a.appointment_name)
            for a in session.exec(select(TopAppointment)).all()
        )
    assert set(before) <= set(after) and len(after) == len(before) + 2


def test_spent_rows_are_replaced(sessions):
    _, ids = run(sessions)
    with sessions() as session:
        session.add(TopMeeting(doctor_id="doc_a", appointment_id=ids[0]))
        session.add(TopTranscript(appointment_id=ids[1]))
        session.add(TopTranscript(appointment_id=ids[2]))
        session.commit()
    result, new = run(sessions, now=NOW + timedelta(minutes=1))
    assert (result["before"], len(new), result["after"]) == (3, 3, 6)


def test_new_rows_are_synthetic_future_and_inside_window(sessions):
    _, ids = run(sessions, floor=20, min_new=2)
    with sessions() as session:
        rows = [session.get(TopAppointment, i) for i in ids]
        patients = session.exec(
            select(TopPatient).where(TopPatient.doctor_id == "doc_a")
        ).all()
    assert len(rows) == 20
    for row in rows:
        assert row.doctor_id == "doc_a"
        assert NOW < row.appointment_date <= NOW + timedelta(days=30)
        assert row.created_by_system == "zoom_lab_topup"
        assert row.appointment_name.startswith("SYNTHETIC ZOOM TEST - Lab A")
        assert "No real patient information" in row.appointment_notes_preview
    names = {p.name for p in patients}
    assert LabTopUp.patient_name("A") in names
    assert "NOT A REAL PERSON" in LabTopUp.patient_name("A")
    assert len({r.external_id for r in rows}) == len(rows)


def test_more_than_the_per_run_cap_is_refused_with_no_writes(sessions):
    with pytest.raises(SCRIPT["SeedRefused"]):
        run(sessions, floor=25, min_new=21)
    assert bindable_count(sessions) == 0


def test_reuses_one_patient_per_lab(sessions):
    run(sessions)
    run(sessions, now=NOW + timedelta(minutes=1))
    with sessions() as session:
        seeded = session.exec(
            select(TopPatient).where(TopPatient.name == LabTopUp.patient_name("A"))
        ).all()
    assert len(seeded) == 1


def test_same_second_rerun_is_refused_not_duplicated(sessions):
    run(sessions)
    with pytest.raises(SCRIPT["SeedRefused"]):
        run(sessions)
    assert bindable_count(sessions) == 6


@pytest.mark.parametrize("problem", ["missing", "deleted"])
def test_missing_or_deleted_lab_doctor_is_refused(sessions, problem):
    with sessions() as session:
        doctor = session.get(TopDoctor, "doc_a")
        if problem == "missing":
            session.delete(doctor)
        else:
            doctor.deleted_at = NOW
            session.add(doctor)
        session.commit()
    with pytest.raises(SCRIPT["SeedRefused"]):
        run(sessions)


def test_unknown_lab_is_refused(sessions):
    with pytest.raises(SCRIPT["SeedRefused"]):
        run(sessions, lab="Z")


def test_aware_now_is_handled_as_utc(sessions):
    aware = NOW.replace(tzinfo=timezone.utc)
    result, _ = run(sessions, now=aware)
    assert result["after"] == 6


def test_eastern_time_label():
    assert (
        LabTopUp.eastern(datetime(2026, 12, 9, 14, 0)) == "Wed 09 Dec 2026 09:00 AM ET"
    )


def valid_env():
    return {
        "PYTHON_ENV": "staging",
        "STAGING_SEED_SYNTHETIC_ONLY": "yes",
        "AUTO_MIGRATE_ON_STARTUP": "false",
        "DATABASE_URL": f"postgresql://operator:secret@{STAGING_HOST}:5432/staging",
    }


@pytest.fixture
def fake_runtime(monkeypatch, sessions):
    state = SimpleNamespace(host=STAGING_HOST.lower(), path="/staging")

    def load_models():
        return SimpleNamespace(
            **vars(MODELS), resolved_host=state.host, resolved_path=state.path
        )

    monkeypatch.setitem(SCRIPT["main"].__globals__, "_load_models", load_models)
    package = ModuleType("activemodel")
    manager = ModuleType("activemodel.session_manager")
    setattr(manager, "get_session", sessions)
    setattr(package, "session_manager", manager)
    monkeypatch.setitem(sys.modules, "activemodel", package)
    monkeypatch.setitem(sys.modules, "activemodel.session_manager", manager)
    for key, value in valid_env().items():
        monkeypatch.setenv(key, value)
    return state


ARGS = [
    "--lab",
    "A",
    "--floor",
    "6",
    "--min-new",
    "2",
    "--database-host",
    STAGING_HOST,
    "--database-name",
    "staging",
]


def test_dry_run_writes_nothing_and_never_imports_the_app(
    monkeypatch, capsys, sessions
):
    for key, value in valid_env().items():
        monkeypatch.setenv(key, value)
    before = set(sys.modules)
    assert SCRIPT["main"](ARGS) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "Lab A" in out and "secret" not in out
    assert not any(
        n == "app" or n.startswith("app.") for n in set(sys.modules) - before
    )
    assert bindable_count(sessions) == 0


def test_apply_prints_before_new_rows_and_after(fake_runtime, sessions, capsys):
    assert SCRIPT["main"](["--apply", *ARGS]) == 0
    out = capsys.readouterr().out
    assert "lab A: bindable before = 0" in out
    assert "lab A: bindable after = 6" in out
    assert out.count("new: SYNTHETIC ZOOM TEST - Lab A") == 6
    assert " ET | " in out and "secret" not in out


def test_apply_refuses_production_and_mismatched_pins(fake_runtime, sessions, capsys):
    fake_runtime.host = PROD_HOST
    assert SCRIPT["main"](["--apply", *ARGS]) == 1
    assert "does not match the pins" in capsys.readouterr().err
    assert bindable_count(sessions) == 0


@pytest.mark.parametrize(
    "flags",
    [["--lab", "Z"], ["--floor", "21"], ["--min-new", "0"], ["--min-new", "21"]],
)
def test_bad_flags_are_refused(monkeypatch, capsys, flags):
    for key, value in valid_env().items():
        monkeypatch.setenv(key, value)
    argv = [*ARGS, *flags]
    assert SCRIPT["main"](argv) == 1
    assert "Seed refused" in capsys.readouterr().err


def test_apply_failure_prints_nothing_from_the_driver(
    fake_runtime, sessions, capsys, monkeypatch
):
    def boom(*args, **kwargs):
        raise RuntimeError("postgresql://operator:secret@host/db")

    monkeypatch.setattr(LabTopUp, "run", staticmethod(boom))
    assert SCRIPT["main"](["--apply", *ARGS]) == 1
    captured = capsys.readouterr()
    assert "secret" not in captured.err + captured.out
