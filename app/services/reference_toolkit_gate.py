"""
Per-environment gate for the provider reference toolkit
(medication registry, resource panel, and downstream interaction/lab tools).

Same pattern as app/services/zoom_webhooks.py: staging keeps an explicit cohort;
production is open for every account when REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE
is on (default); off restores today's production list (empty). Dev/test are
ungated. The frontend mirrors this in
web/app/utils/reference-toolkit-feature.ts — keep them in sync.

This list is deliberately NOT the shared beta allowlist in
web/app/utils/beta-access.ts.
"""

from decouple import config

from app.environments import is_production, is_staging
from app.services.email_allowlist import email_in_allowlist

# Pilot cohort, staging first. Stored as one-way digests
# (see app/services/email_allowlist.py), not plaintext addresses.
STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS = frozenset(
    {
        "98b2d6355547e19446f010500cfb3df8ce41f89f7df64c885422a9cca7303971",
        "f33f302a32f1ab45181e26d4de1f8f3329442f8103b4b501d933c40097efb3ff",
        "7c1a5ab29792a625654ac2bae2094def383f87a41bd65a1fa4626f8bcbeb8f1a",
        "8c30a75e12fcab0ccc925975fdb8aa5b40580c8cbb245fd58a7d4f80a636f3aa",
    }
)

# Fallback when REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE is off. Empty today, so
# off means today's closed production behavior.
PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS: frozenset[str] = frozenset()

# Default ON in production so the cutover needs no Terraform Plan/Apply. Set
# false to restore today's list exactly (currently empty). Staging ignores this.
REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE = config(
    "REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE",
    default=True,
    cast=bool,
)


def reference_toolkit_enabled_for(email: str | None) -> bool:
    if not email:
        return False

    if is_staging():
        return email_in_allowlist(email, STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS)

    if is_production():
        if REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE:
            return True
        return email_in_allowlist(email, PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS)

    # dev/test: no gating
    return True
