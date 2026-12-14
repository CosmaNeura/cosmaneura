"""Fail-closed rollout control for the three self-serve onboarding emails.

Off by default in code. Do not flip production env or Terraform from this
module; John turns the flag on deliberately after the emails are reviewed.
"""

from __future__ import annotations

from datetime import datetime, timezone

from decouple import config

ONBOARDING_EMAILS_ENABLED = config(
    "ONBOARDING_EMAILS_ENABLED", default=False, cast=bool
)

NUDGE_DELAY_SECONDS = 24 * 60 * 60


def parse_eligible_after(raw: object) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp. Missing/empty/invalid → nobody eligible."""

    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def load_eligible_after() -> datetime | None:
    """Read ONBOARDING_EMAILS_ELIGIBLE_AFTER with no baked-in timestamp default."""

    # Empty default only so a missing env var fails closed (nobody eligible),
    # never so a ship-time instant is assumed.
    return parse_eligible_after(config("ONBOARDING_EMAILS_ELIGIBLE_AFTER", default=""))


ONBOARDING_EMAILS_ELIGIBLE_AFTER = load_eligible_after()


def eligible_after() -> datetime | None:
    return ONBOARDING_EMAILS_ELIGIBLE_AFTER


def emails_enabled() -> bool:
    return bool(ONBOARDING_EMAILS_ENABLED)
