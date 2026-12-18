"""CI coverage for the one-time non-PHI speaker scrub (CTO-69).

Synthetic labels only (e.g. Jane Testperson). Asserts integer-only markers,
closed-set retention, content preservation, anomaly abort, v7 month decode,
and assert-mismatch rollback. Never prints ids, names, or content.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
import uuid6
from alembic.config import Config
from alembic.script import ScriptDirectory

from activemodel.session_manager import get_engine
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

MIGRATION_PATH = (
    Path(__file__).parents[1]
    / "migrations/versions/2026_12_16_5422a2ae9306_scrub_nonphi_speaker_labels.py"
)
REVISION = "5422a2ae9306"
PARENT = "8785780c7ff7"
# Known UUIDv7 (version nibble 7, RFC variant).
V7_ID = "0198c002-0000-7000-8000-0000000000aa"
# Same leading hex as V7_ID but version nibble forced to 4 → not_v7.
NOT_V7_ID = "0198c002-0000-4000-8000-0000000000bb"


def _module():
    spec = importlib.util.spec_from_file_location("nonphi_scrub_mig", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_scrub_migration_revises_current_head():
    module = _module()
    assert module.revision == REVISION
    assert module.down_revision == PARENT
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    heads = script.get_heads()
    assert len(heads) == 1
    assert any(
        migration.revision == REVISION
        for migration in script.iterate_revisions(heads[0], "base")
    )


def _entry(speaker: str, content: str = "synthetic content", **extra):
    base = {
        "speaker": speaker,
        "content": content,
        "startTime": 0,
        "endTime": 1000,
    }
    base.update(extra)
    return base


@pytest.fixture
def scrub_schema():
    """Isolated schema with a nullable-data copy of the non-PHI table."""
    module = _module()
    engine = create_engine(get_engine().url, poolclass=NullPool)
    schema = "nonphi_scrub_" + uuid.uuid4().hex
    table = f'"{schema}".ai_visit_transcript_non_phi'
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.execute(
            text(
                f"""
                CREATE TABLE {table} (
                  id uuid PRIMARY KEY,
                  data jsonb
                )
                """
            )
        )
    try:
        yield module, engine, table, schema
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


def _insert(conn, table: str, row_id, data):
    conn.execute(
        text(f"INSERT INTO {table} (id, data) VALUES (:id, CAST(:data AS jsonb))"),
        {"id": row_id, "data": json.dumps(data) if data is not None else None},
    )


def _speakers(conn, table: str) -> list[str]:
    rows = conn.execute(text(f"SELECT data FROM {table} ORDER BY id")).scalars().all()
    out: list[str] = []
    for data in rows:
        if not isinstance(data, list):
            continue
        for entry in data:
            if not isinstance(entry, dict):
                continue
            speaker = entry.get("speaker")
            if isinstance(speaker, str):
                out.append(speaker)
    return out


def _all_content(conn, table: str) -> list[str]:
    rows = conn.execute(text(f"SELECT data FROM {table} ORDER BY id")).scalars().all()
    out: list[str] = []
    for data in rows:
        if not isinstance(data, list):
            continue
        for entry in data:
            if not isinstance(entry, dict):
                continue
            content = entry.get("content")
            if isinstance(content, str):
                out.append(content)
    return out


def _assert_integer_only(text_blob: str) -> None:
    for line in text_blob.splitlines():
        if "NONPHI_SCRUB" not in line:
            continue
        assert "Jane" not in line and "Testperson" not in line
        assert not re.search(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", line
        )
        for part in line.split()[1:]:
            key, _, value = part.partition("=")
            if key in {"result", "code"}:
                assert re.fullmatch(r"[a-z_]+", value), part
            else:
                assert re.fullmatch(r"-?\d+", value), part


def test_scrub_keeps_closed_set_maps_names_preserves_content(scrub_schema, capsys):
    module, engine, table, _ = scrub_schema
    v7 = uuid6.uuid7()
    show_statement_timeout = text("SHOW statement_timeout")
    show_lock_timeout = text("SHOW lock_timeout")
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '45s'"))
        conn.execute(text("SET LOCAL lock_timeout = '7s'"))
        previous_statement_timeout = conn.execute(show_statement_timeout).scalar_one()
        previous_lock_timeout = conn.execute(show_lock_timeout).scalar_one()
        _insert(
            conn,
            table,
            v7,
            [
                _entry("Doctor", "alpha"),
                _entry("Patient", "beta"),
                _entry("Other", "gamma"),
                _entry("Unknown", "delta"),
                _entry("Unverified speaker (Jane Testperson)", "epsilon"),
                _entry("Jane Testperson", "zeta"),
                _entry("Unverified speaker (A)", "eta", note="extra-key"),
                {"content": "missing"},
                {"speaker": None, "content": "null"},
                {"speaker": 42, "content": "number"},
            ],
        )
        marker = module.scrub_nonphi_speakers(conn, table)
        assert (
            conn.execute(show_statement_timeout).scalar_one()
            == previous_statement_timeout
        )
        assert conn.execute(show_lock_timeout).scalar_one() == previous_lock_timeout
        speakers = _speakers(conn, table)
        content = _all_content(conn, table)
        data = conn.execute(text(f"SELECT data FROM {table}")).scalar_one()
        marker2 = module.scrub_nonphi_speakers(conn, table)
        assert (
            conn.execute(show_statement_timeout).scalar_one()
            == previous_statement_timeout
        )
        assert conn.execute(show_lock_timeout).scalar_one() == previous_lock_timeout

    assert speakers == ["Doctor", "Patient", "Other"] + ["Unknown"] * 7
    assert content == [
        "alpha",
        "beta",
        "gamma",
        "delta",
        "epsilon",
        "zeta",
        "eta",
        "missing",
        "null",
        "number",
    ]
    assert data[6]["note"] == "extra-key"
    assert "result=ok" in marker and "outside_after=0" in marker
    assert "outside_entries_before=6 " in marker
    assert "result=noop" in marker2
    out = capsys.readouterr().out
    _assert_integer_only(out)
    assert str(v7) not in out


@pytest.mark.parametrize("raw_json", [None, "null", "42", "{}", "[null]", "[1]"])
def test_scrub_aborts_on_null_and_invalid_data(scrub_schema, capsys, raw_json):
    module, engine, table, _ = scrub_schema
    with engine.begin() as conn:
        conn.execute(
            text(f"INSERT INTO {table} (id, data) VALUES (:id, CAST(:data AS jsonb))"),
            {"id": uuid6.uuid7(), "data": raw_json},
        )
        with pytest.raises(RuntimeError, match=r"nonphi_scrub_failed:.*anomalies="):
            module.scrub_nonphi_speakers(conn, table)
        assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 1
    _assert_integer_only(capsys.readouterr().out)


def test_scrub_assert_mismatch_rolls_back(scrub_schema, capsys, monkeypatch):
    module, engine, table, _ = scrub_schema
    monkeypatch.setattr(module, "_TEST_CORRUPT_DROP_KEY", True)
    row_id = uuid6.uuid7()
    original = [
        _entry("Doctor", "keep-me"),
        _entry("Jane Testperson", "keep-too", note="keep-key"),
    ]
    with engine.begin() as conn:
        _insert(conn, table, row_id, original)
    with pytest.raises(RuntimeError, match=r"nonphi_scrub_failed:.*assert_mismatch"):
        with engine.begin() as conn:
            module.scrub_nonphi_speakers(conn, table)
    with engine.connect() as conn:
        data = conn.execute(
            text(f"SELECT data FROM {table} WHERE id = :id"), {"id": row_id}
        ).scalar_one()
    assert data == original
    out = capsys.readouterr().out
    _assert_integer_only(out)
    assert str(row_id) not in out


def test_scrub_does_not_drop_permanent_table(scrub_schema):
    module, engine, table, schema = scrub_schema
    permanent = f'"{schema}".nonphi_scrub_expected'
    with engine.begin() as conn:
        conn.execute(text(f"CREATE TABLE {permanent} (sentinel int)"))
        conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        _insert(conn, table, uuid6.uuid7(), [_entry("Jane Testperson")])
        _insert(conn, table, uuid6.uuid7(), [_entry("Other")])
        _insert(conn, table, uuid6.uuid7(), [])
        marker = module.scrub_nonphi_speakers(conn, table)
        assert "result=ok" in marker and "updated_rows=1 " in marker
        assert conn.execute(text(f"SELECT count(*) FROM {permanent}")).scalar_one() == 0
        assert (
            conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE data = '[]'")
            ).scalar_one()
            == 1
        )


def test_scrub_does_not_report_noop_after_elapsed_cap(scrub_schema, monkeypatch):
    module, engine, table, _ = scrub_schema
    monkeypatch.setattr(module, "ELAPSED_CAP_S", -1)
    with pytest.raises(RuntimeError, match=r"code=elapsed_cap"):
        with engine.begin() as conn:
            module.scrub_nonphi_speakers(conn, table)


def test_scrub_failure_redacts_echo_and_original_error(scrub_schema, capsys, caplog):
    module, engine, table, _ = scrub_schema
    row_id = uuid6.uuid7()
    speaker = "Jane Testperson"
    with engine.begin() as conn:
        _insert(conn, table, row_id, [_entry(speaker)])

    with caplog.at_level(logging.DEBUG, logger="sqlalchemy.engine"):
        with pytest.raises(
            RuntimeError, match=r"^nonphi_scrub_failed: code=unexpected$"
        ) as error:
            with engine.begin() as conn:

                def fail_update(
                    connection, cursor, statement, parameters, context, executemany
                ):
                    if f"UPDATE {table}" in statement:
                        raise RuntimeError(f"synthetic failure for {row_id}: {speaker}")

                event.listen(conn, "after_cursor_execute", fail_update)
                module.scrub_nonphi_speakers(conn, table)
    assert error.value.__context__ is None
    captured = capsys.readouterr()
    output = captured.out + captured.err + caplog.text
    assert "NONPHI_SCRUB result=error code=unexpected" in output
    assert str(row_id) not in output and speaker not in output


def test_scrub_lock_excludes_insert_and_overlapping_scrub(scrub_schema, monkeypatch):
    module, engine, table, _ = scrub_schema
    snapshot = module._snapshot

    def snapshot_with_timeout_checks(conn, table):
        assert conn.execute(text("SHOW lock_timeout")).scalar_one() == "4s"
        assert conn.execute(text("SHOW statement_timeout")).scalar_one() == "2min"
        return snapshot(conn, table)

    monkeypatch.setattr(module, "_snapshot", snapshot_with_timeout_checks)
    with engine.begin() as holder:
        assert "result=noop" in module.scrub_nonphi_speakers(holder, table)
        with pytest.raises(OperationalError) as insert_error:
            with engine.begin() as writer:
                writer.execute(text("SET LOCAL lock_timeout = '100ms'"))
                _insert(writer, table, uuid6.uuid7(), [_entry("Doctor")])
        assert getattr(insert_error.value.orig, "sqlstate", None) == "55P03"
        monkeypatch.setattr(
            module, "_snapshot", lambda *args: pytest.fail("overlap acquired lock")
        )
        with pytest.raises(RuntimeError, match=r"code=unexpected"):
            with engine.begin() as overlap:
                module.scrub_nonphi_speakers(overlap, table)


def test_month_decode_v7_and_not_v7(scrub_schema):
    module, engine, table, _ = scrub_schema
    in_range = uuid6.uuid7()
    in_range_v4 = uuid.UUID(int=in_range.int, version=4)
    with engine.begin() as conn:
        _insert(conn, table, V7_ID, [_entry("Doctor")])
        _insert(conn, table, NOT_V7_ID, [_entry("Patient")])
        _insert(conn, table, in_range, [_entry("Other")])
        _insert(conn, table, in_range_v4, [_entry("Other")])
        buckets = {
            str(i): b
            for i, b in conn.execute(
                text(
                    f"SELECT id::text, {module.MONTH_BUCKET_EXPR} AS bucket FROM {table}"
                )
            )
        }
    # Timestamp bits of V7_ID fall before 2026-05-29 → unparseable_id (plan M1 window).
    assert buckets[V7_ID] == "unparseable_id"
    assert buckets[NOT_V7_ID] == "not_v7"
    assert buckets[str(in_range)] == datetime.fromtimestamp(
        in_range.time / 1000, UTC
    ).strftime("%Y-%m")
    assert buckets[str(in_range_v4)] == "not_v7"
