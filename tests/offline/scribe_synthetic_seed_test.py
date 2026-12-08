"""Seed guards run before opening either a database or a Clerk connection."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.scribe_synthetic import seed


def test_explicit_flag_required(monkeypatch):
    def unexpected(*args):
        pytest.fail("target validation reached before explicit opt-in")

    monkeypatch.setattr(seed, "validate_target", unexpected)
    assert seed.main([]) == 1


def test_production_refused(monkeypatch):
    monkeypatch.setenv("PYTHON_ENV", "production")
    monkeypatch.setenv("QA_SYNTHETIC_ONLY", "yes")
    assert seed.main(["--apply", "--database-host", "localhost"]) == 1


def test_existing_unowned_identity_refused():
    users = Mock()
    users.list.return_value = [
        SimpleNamespace(external_id=seed.MARKER, private_metadata={})
    ]
    with pytest.raises(ValueError, match="ownership"):
        seed.clinician(users, "fixture")
    users.list.assert_called_once_with(
        request={"external_id": [seed.MARKER], "limit": 2}
    )
    users.create.assert_not_called()
    users.update.assert_not_called()


def test_rerun_preserves_owned_clerk_identity():
    users = Mock()
    users.create.return_value.id = "user_synthetic"
    owned = SimpleNamespace(
        id="user_synthetic",
        external_id=seed.MARKER,
        private_metadata={"synthetic_seed": seed.MARKER},
        banned=False,
        locked=False,
        primary_email_address_id="primary",
        email_addresses=[
            SimpleNamespace(
                id="primary",
                email_address=seed.EMAIL,
                verification=SimpleNamespace(status="verified"),
            )
        ],
    )
    users.list.side_effect = [[], [owned]]
    assert seed.clinician(users, "fixture") == seed.clinician(users, "fixture")
    assert users.create.call_count == 1
    assert users.create.call_args.kwargs["private_metadata"] == {
        "synthetic_seed": seed.MARKER
    }


def test_database_upsert_refuses_other_owner_and_preserves_rows():
    from sqlalchemy import Column, String, create_engine, select
    from sqlalchemy.orm import DeclarativeBase, Session

    class Base(DeclarativeBase):
        pass

    class Fixture(Base):
        __tablename__ = "fixture"
        id = Column(String, primary_key=True)
        owner = Column(String, nullable=False)
        name = Column(String, nullable=False)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    owned = {"owner": seed.MARKER}
    with Session(engine) as session:
        session.add(Fixture(id="collision", owner="other", name="untouched"))
        session.commit()
        for name in ("original", "updated"):
            seed.insert_owned(
                session, Fixture, {"id": "ours", "name": name, **owned}, owned
            )
        session.commit()
        with pytest.raises(ValueError, match="ownership"):
            seed.insert_owned(
                session, Fixture, {"id": "collision", "name": "sample", **owned}, owned
            )
        session.rollback()
        rows = session.execute(
            select(Fixture.id, Fixture.owner, Fixture.name).order_by(Fixture.id)
        ).all()
        assert rows == [
            ("collision", "other", "untouched"),
            ("ours", seed.MARKER, "updated"),
        ]
