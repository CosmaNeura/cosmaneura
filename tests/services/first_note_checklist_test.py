"""Eligibility for the Get-to-your-first-note checklist (synthetic only)."""

from datetime import datetime, timedelta, timezone

from app.services.first_note_checklist import (
    FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER,
    PracticeChecklistEligibility,
    practice_eligible_for_first_note_checklist,
)


class _SyntheticPractice:
    """Minimal stand-in for Practice checklist fields (no DB / PHI)."""

    def __init__(self, *, acquisition_source: str, created_at: datetime | None):
        self.acquisition_source = acquisition_source
        self.created_at = created_at


def _practice(**overrides) -> PracticeChecklistEligibility:
    acquisition_source = overrides.get("acquisition_source", "public_self_service")
    created_at = overrides.get(
        "created_at",
        FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER + timedelta(minutes=1),
    )
    return _SyntheticPractice(
        acquisition_source=acquisition_source,
        created_at=created_at,
    )


def test_eligible_new_self_serve_practice():
    assert practice_eligible_for_first_note_checklist(_practice()) is True


def test_ineligible_managed_practice_even_after_cutoff():
    assert (
        practice_eligible_for_first_note_checklist(
            _practice(acquisition_source="managed")
        )
        is False
    )


def test_ineligible_self_serve_created_before_cutoff():
    assert (
        practice_eligible_for_first_note_checklist(
            _practice(
                created_at=FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER - timedelta(seconds=1)
            )
        )
        is False
    )


def test_eligible_at_exact_cutoff():
    assert (
        practice_eligible_for_first_note_checklist(
            _practice(created_at=FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER)
        )
        is True
    )


def test_ineligible_when_practice_missing():
    assert practice_eligible_for_first_note_checklist(None) is False


def test_ineligible_when_created_at_missing():
    assert (
        practice_eligible_for_first_note_checklist(_practice(created_at=None)) is False
    )


def test_naive_created_at_treated_as_utc():
    naive = datetime(
        FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER.year,
        FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER.month,
        FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER.day,
        FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER.hour,
        FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER.minute,
    )
    assert practice_eligible_for_first_note_checklist(_practice(created_at=naive))
    assert naive.tzinfo is None
    assert FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER.tzinfo is timezone.utc
