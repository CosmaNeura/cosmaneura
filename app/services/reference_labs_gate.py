"""Independent release control for Core's unlaunched lab toolkit."""

from decouple import config

from app.environments import is_production, is_staging
from app.services.email_allowlist import email_in_allowlist
from app.services.reference_toolkit_gate import (
    PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS,
    STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS,
)

REFERENCE_LABS_ENABLED = config("REFERENCE_LABS_ENABLED", default=False, cast=bool)


def reference_labs_enabled_for(email: str | None) -> bool:
    """Labs open only on their own latch and cohort — never via toolkit everyone-on."""
    if not REFERENCE_LABS_ENABLED or not email:
        return False

    if is_staging():
        return email_in_allowlist(email, STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS)

    if is_production():
        # Explicit list only (empty today). Do not inherit toolkit everyone-on.
        return email_in_allowlist(email, PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS)

    # local/dev/test: latch alone, matching prior local ungating without the
    # production everyone-on shortcut.
    return True
