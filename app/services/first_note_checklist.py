"""Eligibility for the post-onboarding "Get to your first note" checklist.

Uses practice.acquisition_source + practice.created_at. No new column and no
backfill: existing rows keep their timestamps and stay ineligible when created
before the cutoff. Managed practices are never eligible.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol

from app.models.practice import PracticeAcquisitionSource

# Practices created at or after this instant can see the checklist when they
# are also public_self_service. Chosen as a created_at cutoff (not a new marker
# column) so existing rows need no migration or backfill. Set to the ship
# window for this feature; practices created earlier — managed or not — stay
# invisible to the checklist forever.
FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)


class PracticeChecklistEligibility(Protocol):
    """Minimal practice fields the checklist eligibility check reads."""

    acquisition_source: str
    created_at: datetime | None


def practice_eligible_for_first_note_checklist(
    practice: PracticeChecklistEligibility | None,
    *,
    at: datetime | None = None,
) -> bool:
    """True only for new self-serve practices created on/after the cutoff.

    ``at`` is reserved for clock injection in tests; eligibility does not
    depend on "now" beyond comparing the practice's created_at to the cutoff.
    """

    del at  # reserved for tests / future clock injection
    if practice is None:
        return False
    if (
        practice.acquisition_source
        != PracticeAcquisitionSource.public_self_service.value
    ):
        return False
    created = practice.created_at
    if created is None:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created >= FIRST_NOTE_CHECKLIST_ELIGIBLE_AFTER
