"""
Per-environment email allowlist for the provider reference toolkit
(medication registry, resource panel, and downstream interaction/lab tools).

Same pattern as app/services/zoom_webhooks.py: staging and production each have
an explicit cohort, dev/test are ungated. The frontend mirrors this list in
web/app/utils/reference-toolkit-feature.ts — keep them in sync.

This list is deliberately NOT the shared beta allowlist in
web/app/utils/beta-access.ts. That one already carries a production cohort for
Zoom and the engagement badge; borrowing it here would show the toolkit UI to
production users while this module still refuses every request.
"""

from app.environments import is_production, is_staging
from app.services.email_allowlist import email_in_allowlist

# Pilot cohort, staging first. John is the staging tester for now; the
# nutritionist pilot user is deliberately NOT here yet and is added only once
# the feature has been validated in staging.
# Stored as one-way digests (see app/services/email_allowlist.py), not plaintext
# addresses.
STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS = frozenset(
    {
        "98b2d6355547e19446f010500cfb3df8ce41f89f7df64c885422a9cca7303971",
        "f33f302a32f1ab45181e26d4de1f8f3329442f8103b4b501d933c40097efb3ff",
        "7c1a5ab29792a625654ac2bae2094def383f87a41bd65a1fa4626f8bcbeb8f1a",
        "8c30a75e12fcab0ccc925975fdb8aa5b40580c8cbb245fd58a7d4f80a636f3aa",
    }
)

# Empty until the staging pilot validates the feature.
PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS: frozenset[str] = frozenset()


def reference_toolkit_enabled_for(email: str | None) -> bool:
    if not email:
        return False

    if is_staging():
        return email_in_allowlist(email, STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS)

    if is_production():
        return email_in_allowlist(email, PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS)

    # dev/test: no gating
    return True
