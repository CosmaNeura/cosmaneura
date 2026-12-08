"""SQL helpers for the production REPL in ``console.py``."""

from app.configuration.console import CONSOLE_EXCLUDED_DOCTOR_EMAIL

_MISSING_EXCLUSION = (
    "CONSOLE_EXCLUDED_DOCTOR_EMAIL must be set to build the "
    "appointments-without-notes query; refusing unfiltered results"
)


def _resolved_excluded_doctor_email(
    excluded_doctor_email: str | None = None,
) -> str:
    if excluded_doctor_email is None:
        email = CONSOLE_EXCLUDED_DOCTOR_EMAIL
    else:
        email = excluded_doctor_email
    email = (email or "").strip()
    if not email:
        raise RuntimeError(_MISSING_EXCLUSION)
    return email


def appointments_without_notes_email_filters(
    excluded_doctor_email: str | None = None,
) -> list[str]:
    """Return WHERE fragments that constrain doctor emails for the REPL query.

    When ``excluded_doctor_email`` is omitted, the configured
    ``CONSOLE_EXCLUDED_DOCTOR_EMAIL`` value is used. An empty/unset value
    raises so the query never runs without the equality exclusion. When set,
    the equality exclusion and staff-domain filters are included.
    """
    email = _resolved_excluded_doctor_email(excluded_doctor_email)
    safe = email.replace("'", "''")
    return [
        f"d.email != '{safe}'",
        "d.email NOT LIKE '%cosmaneura.com'",
        "d.email IS NOT NULL",
    ]


def appointments_without_notes_sql(
    excluded_doctor_email: str | None = None,
) -> str:
    """Build the documented appointments-without-notes SELECT used in the REPL.

    Refuses when ``CONSOLE_EXCLUDED_DOCTOR_EMAIL`` is unset/empty so unfiltered
    results are never returned.
    """
    email_filters = "\n    AND ".join(
        appointments_without_notes_email_filters(excluded_doctor_email)
    )
    return f"""SELECT
        a.id AS appointment_id,
        a.appointment_date,
        a.appointment_name,
        avt.id AS transcript_id,
        JSON_AGG(DISTINCT dns.id)::TEXT AS note_schemas,  -- Cast JSON to TEXT for proper escaping
        JSON_AGG(DISTINCT d.email)::TEXT AS doctors      -- Cast JSON to TEXT for proper escaping
    FROM appointment a
    JOIN visit_audio_file vaf ON a.id = vaf.appointment_id
    LEFT JOIN ai_visit_note avn
      ON a.id = avn.appointment_id
     AND avn.superseded_at IS NULL
    LEFT JOIN ai_visit_transcript avt ON a.id = avt.appointment_id
    LEFT JOIN doctor_note_schema dns ON dns.doctor_id = a.doctor_id
    JOIN doctor d ON a.doctor_id = d.id
    WHERE vaf.azure_file_name IS NOT NULL
    AND avn.id IS NULL
    AND {email_filters}
    GROUP BY a.id, a.appointment_date, a.appointment_name, avt.id;"""
