"""Offline tests for the staging-only synthetic appointment seeder.

Run with --confcutdir=tests/offline. SQLite stand-in tables exercise the real
seed body; they do not prove PostgreSQL lock or column behavior.
"""

import runpy
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest

from sqlalchemy.orm import registry
from sqlmodel import Field, Session, SQLModel, create_engine, select

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = runpy.run_path(str(ROOT / "scripts/seed_staging_zoom_test_appointments.py"))

STAGING_HOST = "cosmaneura-staging-postgres.postgres.database.azure.com"
PROD_HOST = "cosmaneura-prod-postgres.postgres.database.azure.com"
NOW = datetime(2026, 12, 7, 9, 30, 15, 123)
VERIFIED_QUERY = "sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt"


def valid_env(**changes):
    env = {
        "PYTHON_ENV": "staging",
        "STAGING_SEED_SYNTHETIC_ONLY": "yes",
        "AUTO_MIGRATE_ON_STARTUP": "false",
        "DATABASE_URL": (
            f"postgresql://operator:secret@{STAGING_HOST}:5432/staging?{VERIFIED_QUERY}"
        ),
    }
    env.update(changes)
    return {key: value for key, value in env.items() if value is not None}


def check(env, host=STAGING_HOST, database="staging"):
    SCRIPT["validate_target"](env, host, database)


SYNTHETIC_HOST = "staging.example.invalid"
SYNTHETIC_USER = "synthetic-operator"
SYNTHETIC_PASSWORD = "fake-password-not-real"
SYNTHETIC_DATABASE = "synthetic_staging"
SYNTHETIC_BASE = (
    f"postgresql://{SYNTHETIC_USER}:{SYNTHETIC_PASSWORD}"
    f"@{SYNTHETIC_HOST}:5432/{SYNTHETIC_DATABASE}"
)


def synthetic_env(**changes):
    env = {
        "PYTHON_ENV": "staging",
        "STAGING_SEED_SYNTHETIC_ONLY": "yes",
        "AUTO_MIGRATE_ON_STARTUP": "false",
        "DATABASE_URL": SYNTHETIC_BASE,
    }
    env.update(changes)
    return {key: value for key, value in env.items() if value is not None}


def check_synthetic(env, host=SYNTHETIC_HOST, database=SYNTHETIC_DATABASE):
    return SCRIPT["validate_target"](env, host, database)


def test_staging_target_is_accepted():
    check(valid_env())
    check(
        valid_env(
            DATABASE_URL=(
                f"postgresql+psycopg://u:p@{STAGING_HOST.upper()}/staging"
                f"?{VERIFIED_QUERY}"
            )
        )
    )


SYNTHETIC_SSLROOTCERT = "/etc/ssl/certs/synthetic-ca-bundle.pem"


def test_verify_full_with_sslrootcert_is_accepted_in_either_order():
    for query in (
        f"sslmode=verify-full&sslrootcert={SYNTHETIC_SSLROOTCERT}",
        f"sslrootcert={SYNTHETIC_SSLROOTCERT}&sslmode=verify-full",
    ):
        check_synthetic(synthetic_env(DATABASE_URL=f"{SYNTHETIC_BASE}?{query}"))


def test_accepted_target_is_bound_as_discrete_verified_parameters():
    bound = check_synthetic(
        synthetic_env(
            DATABASE_URL=(
                f"postgresql://{SYNTHETIC_USER}:fake%40password@{SYNTHETIC_HOST}:5432"
                f"/{SYNTHETIC_DATABASE}?sslmode=verify-full"
                f"&sslrootcert={SYNTHETIC_SSLROOTCERT}"
            )
        )
    )
    assert bound.drivername == "postgresql+psycopg"
    assert bound.username == SYNTHETIC_USER
    assert bound.password == "fake@password"
    assert bound.host == SYNTHETIC_HOST
    assert bound.port == 5432
    assert bound.database == SYNTHETIC_DATABASE
    assert dict(bound.query) == {
        "sslmode": "verify-full",
        "sslrootcert": SYNTHETIC_SSLROOTCERT,
    }


@pytest.mark.parametrize(
    "query",
    [
        "",
        "sslmode=require",
        "sslmode=verify-full",
        "sslmode=require&sslrootcert=/etc/ssl/certs/synthetic-ca-bundle.pem",
        "sslmode=verify-full&sslrootcert=/etc/ssl/certs/synthetic-ca-bundle.pem&application_name=seed",
        "sslmode=verify-full&sslmode=verify-full&sslrootcert=/etc/ssl/certs/synthetic-ca-bundle.pem",
        "host=other.example.invalid",
        "sslmode=require&application_name=seed",
        "sslmode=require&sslmode=require",
        "sslmode=disable",
        "sslmode=prefer",
        "sslmode=allow",
        "sslmode=",
        "sslrootcert=/etc/ssl/certs/synthetic-ca-bundle.pem",
        "sslmode=disable&sslrootcert=/etc/ssl/certs/synthetic-ca-bundle.pem",
        "sslmode=prefer&sslrootcert=/etc/ssl/certs/synthetic-ca-bundle.pem",
        "sslmode=allow&sslrootcert=/etc/ssl/certs/synthetic-ca-bundle.pem",
        "sslmode=require&sslrootcert=/etc/ssl/certs/synthetic-ca-bundle.pem&sslrootcert=/etc/ssl/certs/synthetic-ca-bundle.pem",
    ],
)
def test_disallowed_query_is_refused_with_named_part(query):
    with pytest.raises(
        SCRIPT["SeedRefused"],
        match=r"^query: only sslmode=verify-full with an explicit sslrootcert allowed$",
    ):
        check_synthetic(synthetic_env(DATABASE_URL=f"{SYNTHETIC_BASE}?{query}"))


@pytest.mark.parametrize(
    "sslrootcert_query",
    [
        "",
        "system",
        "relative/ca.pem",
        "/tmp/../etc/ssl/certs/synthetic-ca-bundle.pem",
        "/etc/ssl/./certs/synthetic-ca-bundle.pem",
        "/etc/ssl//certs/synthetic-ca-bundle.pem",
        # urlsplit drops a raw trailing newline; encode so parse_qsl restores it.
        "%2Fetc%2Fssl%2Fcerts%2Fsynthetic-ca-bundle.pem%0A",
        "/etc/ssl/certs/synthetic%20ca.pem",
        "/",
    ],
)
def test_bad_sslrootcert_path_shape_is_refused(sslrootcert_query):
    with pytest.raises(
        SCRIPT["SeedRefused"],
        match=(
            r"^query: sslrootcert must be a non-empty absolute path without traversal$"
        ),
    ):
        check_synthetic(
            synthetic_env(
                DATABASE_URL=(
                    f"{SYNTHETIC_BASE}?sslmode=verify-full&sslrootcert={sslrootcert_query}"
                )
            )
        )


def test_query_refusal_message_contains_no_input_values():
    url = (
        f"postgresql://{SYNTHETIC_USER}:{SYNTHETIC_PASSWORD}"
        f"@{SYNTHETIC_HOST}:5432/{SYNTHETIC_DATABASE}?sslmode=disable"
    )
    with pytest.raises(SCRIPT["SeedRefused"]) as raised:
        check_synthetic(synthetic_env(DATABASE_URL=url))
    message = str(raised.value)
    for value in (
        SYNTHETIC_HOST,
        SYNTHETIC_USER,
        SYNTHETIC_PASSWORD,
        SYNTHETIC_DATABASE,
        url,
        "disable",
    ):
        assert value not in message


def test_sslrootcert_refusal_never_leaks_value_or_url():
    leak_path = "/tmp/synthetic-secret-root-cert-cf29.pem"
    url = (
        f"postgresql://{SYNTHETIC_USER}:{SYNTHETIC_PASSWORD}"
        f"@{SYNTHETIC_HOST}:5432/{SYNTHETIC_DATABASE}"
        f"?sslmode=verify-full&sslrootcert={leak_path}/../evil.pem"
    )
    with pytest.raises(SCRIPT["SeedRefused"]) as raised:
        check_synthetic(synthetic_env(DATABASE_URL=url))
    message = str(raised.value)
    for value in (
        leak_path,
        "/../evil.pem",
        "evil.pem",
        url,
        SYNTHETIC_HOST,
        SYNTHETIC_USER,
        SYNTHETIC_PASSWORD,
        SYNTHETIC_DATABASE,
        "require",
    ):
        assert value not in message
    assert message == (
        "query: sslrootcert must be a non-empty absolute path without traversal"
    )


@pytest.mark.parametrize(
    "env_change",
    [
        {"PYTHON_ENV": "production"},
        {"PYTHON_ENV": "development"},
        {"PYTHON_ENV": "test"},
        {"PYTHON_ENV": "Staging"},
        {"PYTHON_ENV": " staging"},
        {"PYTHON_ENV": ""},
        {"PYTHON_ENV": None},
        {"STAGING_SEED_SYNTHETIC_ONLY": None},
        {"STAGING_SEED_SYNTHETIC_ONLY": "true"},
        {"AUTO_MIGRATE_ON_STARTUP": None},
        {"AUTO_MIGRATE_ON_STARTUP": ""},
        {"AUTO_MIGRATE_ON_STARTUP": "true"},
        {"DATABASE_URL": None},
        {"DATABASE_URL": ""},
        {"DATABASE_URL": f"mysql://u:p@{STAGING_HOST}/staging"},
        {"DATABASE_URL": f"postgresql://u:p@{PROD_HOST}/staging"},
        {"DATABASE_URL": f"postgresql://u:p@{STAGING_HOST}/production"},
        {"DATABASE_URL": f"postgresql://u:p@{STAGING_HOST}/staging?host={PROD_HOST}"},
        {"DATABASE_URL": f"postgresql://u:p@{STAGING_HOST}/staging#x"},
    ],
)
def test_unknown_or_wrong_environment_is_refused(env_change):
    with pytest.raises(SCRIPT["SeedRefused"]):
        check(valid_env(**env_change))


@pytest.mark.parametrize(
    "host,database",
    [
        (PROD_HOST, "staging"),
        (STAGING_HOST, "production"),
        (STAGING_HOST, "cosmaneura_prod"),
        ("cosmaneura-staging-prod-postgres.example.test", "staging"),
        ("staging.example.test", "Production"),
        ("db.internal.example.test", "staging"),
        ("", "staging"),
        (STAGING_HOST, ""),
    ],
)
def test_production_looking_or_unpinned_database_is_refused_even_if_url_matches(
    host, database
):
    env = valid_env(DATABASE_URL=f"postgresql://u:p@{host}/{database}?{VERIFIED_QUERY}")
    with pytest.raises(SCRIPT["SeedRefused"]):
        check(env, host, database)


def test_dry_run_is_the_default_and_never_imports_the_app(monkeypatch, capsys):
    for key, value in valid_env().items():
        monkeypatch.setenv(key, value)
    before = set(sys.modules)
    status = SCRIPT["main"](
        ["--database-host", STAGING_HOST, "--database-name", "staging"]
    )
    out = capsys.readouterr().out
    assert status == 0
    assert "DRY RUN" in out and "SYNTHETIC ZOOM TEST" in out
    assert "secret" not in out
    assert not any(
        name == "app" or name.startswith("app.") for name in set(sys.modules) - before
    )


@pytest.mark.parametrize("flags", [[], ["--apply"]])
@pytest.mark.parametrize(
    "env_change",
    [
        {"PYTHON_ENV": "production"},
        {"PYTHON_ENV": None},
        {
            "DATABASE_URL": (
                f"postgresql://operator:secret@{PROD_HOST}:5432/production"
                f"?{VERIFIED_QUERY}"
            )
        },
    ],
)
def test_production_refuses_before_app_import_and_leaks_nothing(
    monkeypatch, capsys, flags, env_change
):
    env = valid_env(**env_change)
    for key in ("PYTHON_ENV", "DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    host = PROD_HOST if "production" in env["DATABASE_URL"] else STAGING_HOST
    database = "production" if "production" in env["DATABASE_URL"] else "staging"
    before = set(sys.modules)
    status = SCRIPT["main"](
        [*flags, "--database-host", host, "--database-name", database]
    )
    captured = capsys.readouterr()
    assert status == 1
    assert "Seed refused" in captured.err
    assert "secret" not in captured.err + captured.out
    assert not any(
        name == "app" or name.startswith("app.") for name in set(sys.modules) - before
    )


def test_count_is_bounded(monkeypatch, capsys):
    for key, value in valid_env().items():
        monkeypatch.setenv(key, value)
    for count in ("0", "11"):
        assert SCRIPT["main"](["--count", count]) == 1
    assert "--count must be" in capsys.readouterr().err


class SeedModel(SQLModel, registry=registry()):
    pass


class SeedDoctor(SeedModel, table=True):
    id: str = Field(primary_key=True)
    email: str
    deleted_at: datetime | None = None


class SeedPatient(SeedModel, table=True):
    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True)
    doctor_id: str
    name: str


class SeedAppointment(SeedModel, table=True):
    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True)
    doctor_id: str
    patient_id: str
    external_id: str | None = None
    created_by_system: str | None = None
    appointment_date: datetime
    appointment_name: str | None = None
    appointment_notes_preview: str | None = None


MODELS = SimpleNamespace(
    Doctor=SeedDoctor, Patient=SeedPatient, Appointment=SeedAppointment
)
DOCTOR_EMAIL = SCRIPT["STAGING_TEST_DOCTOR_EMAIL"]


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://")
    SeedModel.metadata.create_all(engine)

    @contextmanager
    def get_session():
        with Session(engine) as session:
            yield session

    with get_session() as session:
        session.add(SeedDoctor(id="doctor_test", email=DOCTOR_EMAIL))
        session.add(SeedDoctor(id="doctor_other", email="other@example.test"))
        session.commit()
    yield get_session
    engine.dispose()


def run_seed(sessions, count=3):
    with sessions() as session:
        counts = SCRIPT["seed_appointments"](session, MODELS, NOW, count)
        session.commit()
    return counts


def rows(sessions):
    with sessions() as session:
        patients = session.exec(select(SeedPatient)).all()
        visits = session.exec(select(SeedAppointment).order_by("external_id")).all()
    return patients, visits


def test_staging_creates_the_expected_synthetic_rows(sessions):
    counts = run_seed(sessions)
    patients, visits = rows(sessions)
    assert counts == {
        "patients_created": 1,
        "appointments_created": 3,
        "appointments_kept": 0,
    }
    assert [p.name for p in patients] == [SCRIPT["PATIENT_NAME"]]
    assert "SYNTHETIC" in patients[0].name and "NOT A REAL PERSON" in patients[0].name
    assert patients[0].doctor_id == "doctor_test"
    assert [v.external_id for v in visits] == [
        "zoom-limit-seed-v1:1",
        "zoom-limit-seed-v1:2",
        "zoom-limit-seed-v1:3",
    ]
    for day, visit in enumerate(visits, start=1):
        assert visit.doctor_id == "doctor_test"
        assert visit.patient_id == patients[0].id
        assert visit.created_by_system == "zoom_limit_seed"
        assert visit.appointment_name == f"SYNTHETIC ZOOM TEST - Visit {day}"
        assert visit.appointment_date == datetime(2026, 12, 7 + day, 14, 0)
        assert "No real patient information" in (visit.appointment_notes_preview or "")


def test_rerun_is_idempotent_and_never_changes_existing_rows(sessions):
    run_seed(sessions)
    patients, visits = rows(sessions)
    before = (
        [(p.id, p.name) for p in patients],
        [(v.id, v.appointment_date, v.appointment_name) for v in visits],
    )
    later = datetime(2026, 12, 20, 8, 0)
    with sessions() as session:
        counts = SCRIPT["seed_appointments"](session, MODELS, later, 3)
        session.commit()
    patients, visits = rows(sessions)
    assert counts == {
        "patients_created": 0,
        "appointments_created": 0,
        "appointments_kept": 3,
    }
    assert (
        [(p.id, p.name) for p in patients],
        [(v.id, v.appointment_date, v.appointment_name) for v in visits],
    ) == before


def test_larger_count_adds_only_the_missing_visits(sessions):
    run_seed(sessions, 2)
    counts = run_seed(sessions, 4)
    patients, visits = rows(sessions)
    assert counts == {
        "patients_created": 0,
        "appointments_created": 2,
        "appointments_kept": 2,
    }
    assert len(patients) == 1 and len(visits) == 4


def test_only_the_test_doctor_gets_rows(sessions):
    run_seed(sessions)
    patients, visits = rows(sessions)
    assert {p.doctor_id for p in patients} | {v.doctor_id for v in visits} == {
        "doctor_test"
    }


@pytest.mark.parametrize("problem", ["missing", "deleted"])
def test_missing_or_deleted_doctor_is_refused_with_no_writes(sessions, problem):
    with sessions() as session:
        doctor = session.get(SeedDoctor, "doctor_test")
        if problem == "missing":
            session.delete(doctor)
        else:
            doctor.deleted_at = NOW
            session.add(doctor)
        session.commit()
    with pytest.raises(SCRIPT["SeedRefused"]):
        run_seed(sessions)
    assert rows(sessions) == ([], [])


@pytest.mark.parametrize("problem", ["other_system", "other_patient", "no_patient"])
def test_conflicting_existing_key_is_refused_before_any_write(sessions, problem):
    with sessions() as session:
        patient_id = "someone_else"
        if problem != "no_patient":
            patient = SeedPatient(doctor_id="doctor_test", name=SCRIPT["PATIENT_NAME"])
            session.add(patient)
            session.flush()
            patient_id = patient.id
        session.add(
            SeedAppointment(
                doctor_id="doctor_test",
                patient_id="not_the_seed_patient"
                if problem == "other_patient"
                else patient_id,
                external_id="zoom-limit-seed-v1:2",
                created_by_system="gui"
                if problem == "other_system"
                else "zoom_limit_seed",
                appointment_date=NOW,
            )
        )
        session.commit()
        before = len(session.exec(select(SeedAppointment)).all())
    with pytest.raises(SCRIPT["SeedRefused"]):
        run_seed(sessions)
    _, visits = rows(sessions)
    assert len(visits) == before


@pytest.fixture
def fake_runtime(monkeypatch, sessions):
    """Stand in for the app and activemodel so main --apply runs offline."""
    state = SimpleNamespace(host=STAGING_HOST.lower(), path="/staging")

    def load_models(_bound_url):
        return SimpleNamespace(
            Doctor=SeedDoctor,
            Patient=SeedPatient,
            Appointment=SeedAppointment,
            resolved_host=state.host,
            resolved_path=state.path,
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


ARGS = ["--apply", "--database-host", STAGING_HOST, "--database-name", "staging"]


def test_apply_on_staging_writes_once(fake_runtime, sessions, capsys):
    assert SCRIPT["main"](ARGS) == 0
    assert SCRIPT["main"](ARGS) == 0
    out = capsys.readouterr().out
    assert "appointments_created=3" in out and "appointments_kept=3" in out
    _, visits = rows(sessions)
    assert len(visits) == 3


def test_apply_refuses_when_the_app_resolves_a_different_database(
    fake_runtime, sessions, capsys
):
    fake_runtime.host = PROD_HOST
    assert SCRIPT["main"](ARGS) == 1
    assert "does not match the pins" in capsys.readouterr().err
    assert rows(sessions) == ([], [])


def test_apply_failure_prints_nothing_from_the_driver(
    fake_runtime, sessions, capsys, monkeypatch
):
    def boom(*args, **kwargs):
        raise RuntimeError("postgresql://operator:secret@host/db")

    monkeypatch.setitem(SCRIPT["main"].__globals__, "seed_appointments", boom)
    assert SCRIPT["main"](ARGS) == 1
    captured = capsys.readouterr()
    assert "secret" not in captured.err + captured.out
    assert rows(sessions) == ([], [])
