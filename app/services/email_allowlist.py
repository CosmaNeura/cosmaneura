"""
One-way email allowlist helpers.

Pilot cohorts used to be committed as plaintext addresses. They are stored as
SHA-256 digests instead, so the repository does not publish pilot email
addresses. Matching is exactly what it was: the address is lowercased (no
trimming, no domain rules) and then compared against the cohort.

web/app/utils/email-allowlist.ts computes the same digest. Keep the prefix and
the input normalization identical on both sides; the tests pin them.

To add or remove a pilot, hash the address and edit the digest set:

    python app/services/email_allowlist.py person@example.com

Digests hide the address from casual search and scraping; they are not a
secret. Anyone who already has a candidate address can confirm it.
"""

import hashlib
import re
import sys
from collections.abc import Collection

DIGEST_PREFIX = "cosmaneura-allowlist-v1:"
_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")


def email_digest(email: str) -> str:
    """SHA-256 hex of the prefixed, lowercased address (no trimming)."""
    return hashlib.sha256((DIGEST_PREFIX + email.lower()).encode("utf-8")).hexdigest()


def parse_digest_list(raw: str) -> frozenset[str]:
    """Parse a comma-separated list of digests supplied through configuration.

    Empty or blank input is an empty set. Anything that is not a 64-character
    hex digest (for example a plaintext address) is rejected loudly rather than
    ignored, so a typo cannot silently drop an account.
    """
    entries = [part.strip().lower() for part in raw.split(",") if part.strip()]
    for entry in entries:
        if not _DIGEST_PATTERN.fullmatch(entry):
            raise ValueError(
                "expected comma-separated SHA-256 digests (64 hex characters each)"
            )
    return frozenset(entries)


def email_in_allowlist(email: str, digests: Collection[str]) -> bool:
    return email_digest(email) in digests


if __name__ == "__main__":
    for address in sys.argv[1:]:
        print(email_digest(address))
