"""
RxNorm drug-name normalization via the NLM RxNav API (public domain, no key).

We send drug NAMES only — never patient identifiers. RxNav is not a BAA-covered
endpoint, so nothing that could identify a patient may be included in a request.

Only normalization is used here: NLM discontinued its drug-drug-interaction API
in January 2024, so interactions/depletions come from other sources (see the
provider reference toolkit plan), not from RxNav.
"""

import os

import httpx

from app import log
from app.services.drug_name import shareable_drug_name

RXNAV_BASE = "https://rxnav.nlm.nih.gov/REST"
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# Confirm runs inside the request; keep this short so a slow RxNav cannot
# stall the provider click for the full background-job budget.
_CONFIRM_TIMEOUT = httpx.Timeout(3.0, connect=2.0)

# Deterministic stand-ins for the tests, mirroring the offline fallback pattern
# in app/jobs/extract_medications.py. Without this the suite calls RxNav for
# real, so a passing test depends on a third-party service being reachable and
# on whatever canonical spelling NLM publishes that day.
_TEST_CANONICALS: dict[str, tuple[str, str]] = {
    "metformin": ("6809", "metformin"),
    "lisinopril": ("29046", "lisinopril"),
    "ibuprofen": ("5640", "ibuprofen"),
}


def should_use_test_fallback() -> bool:
    return os.environ.get("PYTHON_ENV") == "test"


def normalize_drug_name(
    name: str, *, timeout: httpx.Timeout | None = None
) -> tuple[str | None, str | None]:
    """Best-effort (rxnorm_cui, canonical_name) for a drug name.

    Returns (None, None) when RxNav has no match or is unreachable — this is an
    enrichment, never a hard dependency, so callers proceed without it.
    """

    query = shareable_drug_name(name)
    if query is None:
        return None, None

    if should_use_test_fallback():
        # Supplements are absent on purpose: RxNorm is a drug vocabulary and
        # genuinely does not carry most of them, which is the path a
        # nutrition-led practice takes most often.
        return _TEST_CANONICALS.get(query.lower(), (None, None))

    request_timeout = timeout if timeout is not None else _TIMEOUT

    try:
        response = httpx.get(
            f"{RXNAV_BASE}/rxcui.json",
            params={"name": query, "search": "2"},  # 2 = normalized/approximate
            timeout=request_timeout,
        )
        response.raise_for_status()
        cuis = (response.json().get("idGroup") or {}).get("rxnormId") or []
        if not cuis:
            return None, None
        cui = cuis[0]
    except Exception as e:
        # httpx error text embeds the request URL, query included
        log.warning("rxnorm lookup failed", error_type=type(e).__name__)
        return None, None

    canonical = None
    try:
        name_response = httpx.get(
            f"{RXNAV_BASE}/rxcui/{cui}/property.json",
            params={"propName": "RxNorm Name"},
            timeout=request_timeout,
        )
        name_response.raise_for_status()
        props = (name_response.json().get("propConceptGroup") or {}).get(
            "propConcept"
        ) or []
        if props:
            canonical = props[0].get("propValue")
    except Exception as e:
        log.warning("rxnorm name lookup failed", error_type=type(e).__name__)

    return cui, canonical


def normalize_drug_name_for_confirm(name: str) -> tuple[str | None, str | None]:
    "same enrichment as normalize_drug_name, capped for the confirm request path"
    return normalize_drug_name(name, timeout=_CONFIRM_TIMEOUT)
