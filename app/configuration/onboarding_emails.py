"""Fail-closed rollout control for the three self-serve onboarding emails.

Off by default in code. Do not flip production env or Terraform from this
module; John turns the flag on deliberately after the emails are reviewed.
"""

from __future__ import annotations

from datetime import datetime, timezone

from decouple import config

# Practices created at or after this instant may receive onboarding emails.
# Existing rows stay ineligible forever without a backfill or row rewrite.
ONBOARDING_EMAILS_ELIGIBLE_AFTER = datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc)

ONBOARDING_EMAILS_ENABLED = config(
    "ONBOARDING_EMAILS_ENABLED", default=False, cast=bool
)

NUDGE_DELAY_SECONDS = 24 * 60 * 60


def emails_enabled() -> bool:
    return bool(ONBOARDING_EMAILS_ENABLED)
