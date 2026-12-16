"""CI coverage for the one-time non-PHI speaker scrub (CTO-69).

Synthetic labels only (e.g. Jane Testperson). Asserts integer-only markers,
closed-set retention, content preservation, anomaly abort, v7 month decode,
and assert-mismatch rollback. Never prints ids, names, or content.
"""

from __future__ import annotations

import importlib.util
import json
import re
import uuid
from pathlib import Path

import pytest
import uuid6
from alembic.config import Config
from alembic.script import ScriptDirectory

from activemodel.session_manager import get_engine
from sqlalchemy import create_engine, text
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
    head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    assert head == REVISION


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
    with engine.begin() as conn:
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
            ],
        )
        marker = module.scrub_nonphi_speakers(conn, table)
        speakers = _speakers(conn, table)
        content = _all_content(conn, table)
        data = conn.execute(text(f"SELECT data FROM {table}")).scalar_one()
        marker2 = module.scrub_nonphi_speakers(conn, table)

    assert speakers == [
        "Doctor",
        "Patient",
        "Other",
        "Unknown",
        "Unknown",
        "Unknown",
        "Unknown",
    ]
    assert content == ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta"]
    assert data[6]["note"] == "extra-key"
    assert "result=ok" in marker and "outside_after=0" in marker
    assert "result=noop" in marker2
    out = capsys.readouterr().out
    _assert_integer_only(out)
    assert str(v7) not in out


def test_scrub_aborts_on_null_and_non_array_data(scrub_schema, capsys):
    module, engine, table, _ = scrub_schema
    with engine.begin() as conn:
        _insert(conn, table, uuid6.uuid7(), None)
        with pytest.raises(RuntimeError, match=r"nonphi_scrub_failed:.*anomalies="):
            module.scrub_nonphi_speakers(conn, table)
        assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 1
        assert conn.execute(text(f"SELECT data FROM {table}")).scalar_one() is None

    with engine.begin() as conn:
        conn.execute(text(f"DELETE FROM {table}"))
        _insert(conn, table, uuid6.uuid7(), {"not": "array"})
        with pytest.raises(RuntimeError, match=r"nonphi_scrub_failed:.*anomalies="):
            module.scrub_nonphi_speakers(conn, table)
        raw = conn.execute(text(f"SELECT data FROM {table}")).scalar_one()
        assert raw == {"not": "array"}
    _assert_integer_only(capsys.readouterr().out)


def test_scrub_assert_mismatch_rolls_back(scrub_schema, capsys, monkeypatch):
    module, engine, table, _ = scrub_schema
    monkeypatch.setattr(module, "_TEST_CORRUPT_DROP_KEY", True)
    row_id = uuid6.uuid7()
    original = [_entry("Doctor", "keep-me"), _entry("Jane Testperson", "keep-too")]
    with engine.begin() as conn:
        _insert(conn, table, row_id, original)
    with pytest.raises(RuntimeError, match=r"nonphi_scrub_failed:.*assert_mismatch"):
        with engine.begin() as conn:
            module.scrub_nonphi_speakers(conn, table)
    with engine.connect() as conn:
        data = conn.execute(
            text(f"SELECT data FROM {table} WHERE id = :id"), {"id": row_id}
        ).scalar_one()
        assert data[0]["speaker"] == "Doctor"
        assert data[1]["speaker"] == "Jane Testperson"
        assert data[0]["content"] == "keep-me"
        assert "startTime" in data[0]
    out = capsys.readouterr().out
    _assert_integer_only(out)
    assert str(row_id) not in out


def test_month_decode_v7_and_not_v7(scrub_schema):
    module, engine, table, _ = scrub_schema
    in_range = uuid6.uuid7()
    with engine.begin() as conn:
        _insert(conn, table, V7_ID, [_entry("Doctor")])
        _insert(conn, table, NOT_V7_ID, [_entry("Patient")])
        _insert(conn, table, in_range, [_entry("Other")])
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
    assert buckets[str(in_range)] == "2026-12"
