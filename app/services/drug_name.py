"""
Gate for drug names that leave the platform.

RxNav, openFDA and the reference sites we deep-link to are not BAA-covered, so
a name may only be sent to them when it looks like a short drug or supplement
name. Anything longer, sentence-like, or carrying dates / record numbers is
treated as possible PHI and never leaves.
"""

import re

_MAX_LENGTH = 60
_MAX_WORDS = 4
_MAX_DIGITS = 3
_WORD = re.compile(r"[a-z][a-z0-9'.+/-]*", re.IGNORECASE)
_DIGIT_RUN = re.compile(r"\d{3,}")


def shareable_drug_name(name: str | None) -> str | None:
    "the stripped name when it is safe to send to an outside service, else None"

    query = " ".join((name or "").split())
    if not query or len(query) > _MAX_LENGTH:
        return None

    words = query.split(" ")
    if len(words) > _MAX_WORDS:
        return None
    if not all(_WORD.fullmatch(word) for word in words):
        return None
    if _DIGIT_RUN.search(query) or sum(c.isdigit() for c in query) > _MAX_DIGITS:
        return None

    return query
