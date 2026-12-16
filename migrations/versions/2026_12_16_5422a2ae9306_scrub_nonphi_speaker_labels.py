"""One-time scrub of speaker labels in ai_visit_transcript_non_phi.

Rung 3 backfill. Maps every speaker not in {Doctor, Patient, Other, Unknown}
to Unknown. Irreversible by design; downgrade is a documented no-op.

Founder instruction (John, 10:26am ET Dec 16 2026): plan and run this scrub
after the closed-set writer patch is live. Merge consent is consent to the
forward-only mapping (rollback would restore the leak via PITR only).
"""

from __future__ import annotations

import time
from typing import Any, Sequence, Union

from alembic import op
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.engine import Connection

revision: str = "5422a2ae9306"
down_revision: Union[str, None] = "8785780c7ff7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "ai_visit_transcript_non_phi"
CLOSED = ("Doctor", "Patient", "Other", "Unknown")
KEEP_SPEAKERS = ("Doctor", "Patient", "Other")
CHUNK = 500
ROW_CAP = 25_000
ELAPSED_CAP_S = 150
# Tests may flip this to force a post-update key drop that must roll back.
_TEST_CORRUPT_DROP_KEY = False

# Month-decode oracle (plan Q3/Q4 + M1). Exported for CI; id is a uuid column.
MONTH_BUCKET_EXPR = """
CASE
  WHEN get_byte(decode(replace(id::text, '-', ''), 'hex'), 6) >> 4 = 7
   AND (get_byte(decode(replace(id::text, '-', ''), 'hex'), 8) & 192) = 128
  THEN CASE
    WHEN to_timestamp(
           (('x' || substr(replace(id::text, '-', ''), 1, 12))::bit(48)::bigint) / 1000.0
         ) >= timestamptz '2026-05-29 00:00+00'
     AND to_timestamp(
           (('x' || substr(replace(id::text, '-', ''), 1, 12))::bit(48)::bigint) / 1000.0
         ) < now() + interval '1 day'
    THEN to_char(
           to_timestamp(
             (('x' || substr(replace(id::text, '-', ''), 1, 12))::bit(48)::bigint) / 1000.0
           ) AT TIME ZONE 'UTC', 'YYYY-MM')
    ELSE 'unparseable_id' END
  ELSE 'not_v7'
END
"""


def _prefix(table: str) -> str:
    return f"""
    ent AS (
      SELECT t.id, e.entry, e.ord
      FROM {table} AS t
      CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(t.data) = 'array' THEN t.data ELSE '[]'::jsonb END
      ) WITH ORDINALITY AS e(entry, ord)
    ),
    cls AS (
      SELECT id, ord, entry,
        CASE
          WHEN jsonb_typeof(entry) <> 'object' THEN 'entry_not_object'
          WHEN jsonb_typeof(entry -> 'speaker') IS DISTINCT FROM 'string'
            THEN 'speaker_missing_or_not_text'
          WHEN entry ->> 'speaker' IN ('Doctor','Patient','Other','Unknown')
            THEN 'in_closed_set'
          WHEN entry ->> 'speaker' ~ '^Unverified speaker \\([A-Z]\\)$'
            THEN 'unverified_single_letter'
          WHEN entry ->> 'speaker' LIKE 'Unverified speaker' || '%'
            THEN 'unverified_other'
          ELSE 'other_label'
        END AS category
      FROM ent
    )
    """


def _snapshot(conn: Connection, table: str) -> dict[str, Any]:
    prefix = _prefix(table)
    row = conn.execute(
        text(f"""
        WITH {prefix}
        SELECT
          (SELECT count(*) FROM {table}) AS r,
          (SELECT count(*) FROM cls) AS e,
          (SELECT count(*) FROM {table}
             WHERE jsonb_typeof(data) IS DISTINCT FROM 'array')
            + (SELECT count(*) FROM cls WHERE category = 'entry_not_object') AS a,
          (SELECT count(DISTINCT id) FROM cls WHERE category <> 'in_closed_set') AS br,
          (SELECT count(*) FROM cls WHERE category <> 'in_closed_set') AS be,
          (SELECT count(*) FROM cls WHERE entry ->> 'speaker' = 'Doctor') AS doctor_n,
          (SELECT count(*) FROM cls WHERE entry ->> 'speaker' = 'Patient') AS patient_n,
          (SELECT count(*) FROM cls WHERE entry ->> 'speaker' = 'Other') AS other_n,
          (SELECT count(*) FROM cls WHERE entry ->> 'speaker' = 'Unknown') AS unknown_n,
          (SELECT count(*) FROM cls WHERE category = 'unverified_single_letter') AS unverified_single_letter,
          (SELECT count(*) FROM cls WHERE category = 'unverified_other') AS unverified_other,
          (SELECT count(*) FROM cls WHERE category = 'other_label') AS other_label,
          (SELECT count(*) FROM cls WHERE category = 'speaker_missing_or_not_text') AS missing_or_not_text,
          (SELECT md5(coalesce(string_agg(
              id::text || '|' || ord::text || '|' ||
              coalesce(entry->>'content','') || '|' ||
              coalesce(entry->>'startTime','') || '|' ||
              coalesce(entry->>'endTime',''),
              E'\\n' ORDER BY id, ord), ''))
            FROM ent WHERE jsonb_typeof(entry) = 'object') AS content_fp,
          (SELECT md5(coalesce(string_agg(
              id::text || '|' || ord::text || '|' || (entry->>'speaker'),
              E'\\n' ORDER BY id, ord), ''))
            FROM cls WHERE entry->>'speaker' IN ('Doctor','Patient','Other')) AS keep_fp
        """)
    ).mappings().one()
    return dict(row)


def _outside_ids(conn: Connection, table: str) -> list[Any]:
    prefix = _prefix(table)
    return list(
        conn.execute(
            text(f"WITH {prefix} SELECT DISTINCT id FROM cls WHERE category <> 'in_closed_set'")
        ).scalars()
    )


def _marker(result: str, snap: dict[str, Any], updated_rows: int = 0) -> str:
    return (
        f"NONPHI_SCRUB result={result}"
        f" rows_before={int(snap['r'])} rows_after={int(snap['r'])}"
        f" entries={int(snap['e'])}"
        f" outside_rows_before={int(snap['br'])}"
        f" outside_entries_before={int(snap['be'])}"
        f" unverified_single_letter={int(snap['unverified_single_letter'])}"
        f" unverified_other={int(snap['unverified_other'])}"
        f" other_label={int(snap['other_label'])}"
        f" missing_or_not_text={int(snap['missing_or_not_text'])}"
        f" updated_rows={updated_rows} outside_after=0"
    )


class _ScrubError(RuntimeError):
    """A scrub failure whose message contains only fixed codes and counts."""


def _check_elapsed(started: float) -> None:
    if time.monotonic() - started > ELAPSED_CAP_S:
        print("NONPHI_SCRUB result=error code=elapsed_cap")
        raise _ScrubError("nonphi_scrub_failed: code=elapsed_cap")


def _scrub_nonphi_speakers(conn: Connection, table: str) -> str:
    started = time.monotonic()
    previous_statement_timeout, previous_lock_timeout = conn.execute(
        text(
            "SELECT current_setting('statement_timeout'), current_setting('lock_timeout')"
        )
    ).one()

    def restore_timeouts() -> None:
        # Later Alembic revisions can run in this same transaction.
        conn.execute(
            text(
                "SELECT set_config('statement_timeout', :statement_timeout, true), "
                "set_config('lock_timeout', :lock_timeout, true)"
            ),
            {
                "statement_timeout": previous_statement_timeout,
                "lock_timeout": previous_lock_timeout,
            },
        )

    conn.execute(text("SET LOCAL lock_timeout = '4s'"))
    conn.execute(text("SET LOCAL statement_timeout = '120s'"))
    conn.execute(text(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE"))
    snap0 = _snapshot(conn, table)
    if int(snap0["a"]) != 0 or int(snap0["br"]) > ROW_CAP:
        print(
            f"NONPHI_SCRUB result=error code=precheck_abort"
            f" anomalies={int(snap0['a'])} outside_rows={int(snap0['br'])}"
        )
        raise _ScrubError(
            f"nonphi_scrub_failed: code=precheck_abort"
            f" anomalies={int(snap0['a'])} outside_rows={int(snap0['br'])}"
        )
    _check_elapsed(started)
    if int(snap0["br"]) == 0:
        line = _marker("noop", snap0, 0)
        restore_timeouts()
        print(line)
        return line

    ids = _outside_ids(conn, table)
    _check_elapsed(started)
    # Expected normalized JSON per row (H8); ON COMMIT DROP keeps it txn-local.
    conn.execute(text("DROP TABLE IF EXISTS pg_temp.nonphi_scrub_expected"))
    conn.execute(
        text(
            f"""
            CREATE TEMP TABLE nonphi_scrub_expected ON COMMIT DROP AS
            SELECT t.id,
                   jsonb_agg(
                     CASE WHEN e.entry ->> 'speaker' IN
                            ('Doctor','Patient','Other','Unknown')
                          THEN e.entry
                          ELSE jsonb_set(e.entry, '{{speaker}}', '"Unknown"'::jsonb, true)
                     END
                     ORDER BY e.ord
                   ) AS expected_data,
                   count(*)::int AS expected_count
            FROM {table} t
            CROSS JOIN LATERAL jsonb_array_elements(t.data)
              WITH ORDINALITY AS e(entry, ord)
            WHERE t.id = ANY(:ids)
            GROUP BY t.id
            """
        ).bindparams(bindparam("ids", type_=ARRAY(UUID()))),
        {"ids": ids},
    )

    updated = 0
    update_sql = text(
        f"""
        UPDATE {table} AS t
        SET data = s.new_data
        FROM (
          SELECT t2.id,
                 jsonb_agg(
                   CASE WHEN e.entry ->> 'speaker' IN
                          ('Doctor','Patient','Other','Unknown')
                        THEN e.entry
                        ELSE jsonb_set(e.entry, '{{speaker}}', '"Unknown"'::jsonb, true)
                   END
                   ORDER BY e.ord
                 ) AS new_data
          FROM {table} t2
          CROSS JOIN LATERAL jsonb_array_elements(t2.data)
            WITH ORDINALITY AS e(entry, ord)
          WHERE t2.id = ANY(:ids)
          GROUP BY t2.id
        ) AS s
        WHERE t.id = s.id
        """
    ).bindparams(bindparam("ids", type_=ARRAY(UUID())))

    for i in range(0, len(ids), CHUNK):
        _check_elapsed(started)
        chunk = ids[i : i + CHUNK]
        result = conn.execute(update_sql, {"ids": chunk})
        updated += result.rowcount or 0

    if _TEST_CORRUPT_DROP_KEY and ids:
        conn.execute(
            text(
                f"""
                UPDATE {table}
                SET data = (
                  SELECT jsonb_agg(e.entry - 'note' ORDER BY e.ord)
                  FROM jsonb_array_elements(data) WITH ORDINALITY AS e(entry, ord)
                )
                WHERE id = :id
                """
            ),
            {"id": ids[0]},
        )

    _check_elapsed(started)
    snap1 = _snapshot(conn, table)
    _check_elapsed(started)
    mismatch = int(
        conn.execute(
            text(
                f"""
                SELECT count(*) FROM {table} t
                JOIN pg_temp.nonphi_scrub_expected e ON e.id = t.id
                WHERE t.data IS DISTINCT FROM e.expected_data
                   OR CASE WHEN jsonb_typeof(t.data) = 'array'
                           THEN jsonb_array_length(t.data) END
                      IS DISTINCT FROM e.expected_count
                """
            )
        ).scalar_one()
    )

    def fail(code: str) -> None:
        print(
            f"NONPHI_SCRUB result=error code={code}"
            f" rows_before={int(snap0['r'])} rows_after={int(snap1['r'])}"
            f" outside_before={int(snap0['be'])} outside_after={int(snap1['be'])}"
            f" updated_rows={updated} jsonb_mismatch={mismatch}"
        )
        raise _ScrubError(
            f"nonphi_scrub_failed: code={code}"
            f" rows_before={int(snap0['r'])} rows_after={int(snap1['r'])}"
            f" outside_before={int(snap0['be'])} outside_after={int(snap1['be'])}"
            f" updated_rows={updated} jsonb_mismatch={mismatch}"
        )

    if (
        int(snap1["r"]) != int(snap0["r"])
        or int(snap1["e"]) != int(snap0["e"])
        or int(snap1["a"]) != 0
        or int(snap1["br"]) != 0
        or int(snap1["be"]) != 0
        or updated != int(snap0["br"])
        or int(snap1["doctor_n"]) != int(snap0["doctor_n"])
        or int(snap1["patient_n"]) != int(snap0["patient_n"])
        or int(snap1["other_n"]) != int(snap0["other_n"])
        or int(snap1["unknown_n"]) != int(snap0["unknown_n"]) + int(snap0["be"])
        or snap1["content_fp"] != snap0["content_fp"]
        or snap1["keep_fp"] != snap0["keep_fp"]
        or mismatch != 0
    ):
        fail("assert_mismatch")

    _check_elapsed(started)
    line = _marker("ok", snap0, updated)
    restore_timeouts()
    # Marker before commit (H9); proof is job success + post count, not the print alone.
    print(line)
    return line


def scrub_nonphi_speakers(conn: Connection, table: str = TABLE) -> str:
    """Run the scrub and return the integer-only marker line."""
    # SQLAlchemy caches echo on the connection. Disable it here to cover
    # both bound parameters and result rows without muting other connections.
    echo = conn._echo
    conn._echo = False
    try:
        return _scrub_nonphi_speakers(conn, table)
    except _ScrubError:
        raise
    except Exception:
        print("NONPHI_SCRUB result=error code=unexpected")
    finally:
        conn._echo = echo
    raise RuntimeError("nonphi_scrub_failed: code=unexpected")


def upgrade() -> None:
    scrub_nonphi_speakers(op.get_bind(), TABLE)


def downgrade() -> None:
    """Documented no-op: the speaker mapping is irreversible."""
    return
