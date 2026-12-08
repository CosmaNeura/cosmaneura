import pytest

from app.utils.console_sql import (
    appointments_without_notes_email_filters,
    appointments_without_notes_sql,
)


def test_exclusion_applies_when_configured() -> None:
    excluded = "clinician-excluded@example.test"
    filters = appointments_without_notes_email_filters(excluded)

    assert filters == [
        "d.email != 'clinician-excluded@example.test'",
        "d.email NOT LIKE '%cosmaneura.com'",
        "d.email IS NOT NULL",
    ]

    sql = appointments_without_notes_sql(excluded)
    assert "d.email != 'clinician-excluded@example.test'" in sql
    assert "d.email NOT LIKE '%cosmaneura.com'" in sql
    assert "d.email IS NOT NULL" in sql


def test_exclusion_refuses_when_unset(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.utils.console_sql.CONSOLE_EXCLUDED_DOCTOR_EMAIL",
        "",
    )

    with pytest.raises(
        RuntimeError, match="CONSOLE_EXCLUDED_DOCTOR_EMAIL"
    ) as filters_exc:
        appointments_without_notes_email_filters()
    assert "unfiltered" in str(filters_exc.value).lower()

    with pytest.raises(RuntimeError, match="CONSOLE_EXCLUDED_DOCTOR_EMAIL") as sql_exc:
        appointments_without_notes_sql()
    assert "unfiltered" in str(sql_exc.value).lower()


def test_exclusion_escapes_single_quotes() -> None:
    filters = appointments_without_notes_email_filters("o'brien@example.test")
    assert filters[0] == "d.email != 'o''brien@example.test'"
    assert "d.email NOT LIKE '%cosmaneura.com'" in filters
