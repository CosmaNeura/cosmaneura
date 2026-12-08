"""Pilot email allowlists are stored as one-way digests, not plaintext.

Reads source text and imports two small modules, so it needs no Core startup.
Run with --confcutdir=tests/offline. Only digests and synthetic addresses
appear here; the cohorts' real addresses are intentionally not in this file.
"""

import hashlib
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Loaded by path: importing the app package would start Core's configuration.
_spec = importlib.util.spec_from_file_location(
    "email_allowlist_under_test", ROOT / "app/services/email_allowlist.py"
)
assert _spec and _spec.loader
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
DIGEST_PREFIX = _module.DIGEST_PREFIX
email_digest = _module.email_digest
email_in_allowlist = _module.email_in_allowlist

BETA_ACCESS = ROOT / "web/app/utils/beta-access.ts"
TOOLKIT_TS = ROOT / "web/app/utils/reference-toolkit-feature.ts"
TOOLKIT_PY = ROOT / "app/services/reference_toolkit_gate.py"
RUNBOOK = ROOT / "docs/ZOOM_BOT_ALLOWLIST_TEST_WINDOW.md"

DIGEST = re.compile(r"^[0-9a-f]{64}$")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
SAFE_DOMAINS = {"cosmaneura.com", "example.test"}

SYNTHETIC = "pilot-a@example.test"


def ts_set(path: Path, name: str) -> list[str]:
    match = re.search(
        rf"const {name}\b[^=]*=\s*new Set[^(]*\(\s*\[(.*?)\]", path.read_text(), re.S
    )
    assert match, name
    return re.findall(r'"([^"]*)"', match.group(1))


def py_set(path: Path, name: str) -> list[str]:
    match = re.search(
        rf"^{name}\b[^=]*=\s*frozenset\(\s*(?:\{{(.*?)\}})?\s*\)",
        path.read_text(),
        re.S | re.M,
    )
    assert match, name
    return re.findall(r'"([^"]*)"', match.group(1) or "")


def test_digest_is_prefixed_lowercased_sha256():
    expected = hashlib.sha256(
        f"{DIGEST_PREFIX}pilot-a@example.test".encode()
    ).hexdigest()
    assert email_digest("pilot-a@example.test") == expected
    assert email_digest("PILOT-A@Example.TEST") == expected
    # Matching is exactly what it was: lowercase only, no trimming.
    assert email_digest(" pilot-a@example.test ") != expected


def test_digest_prefix_is_pinned():
    assert DIGEST_PREFIX == "cosmaneura-allowlist-v1:"


@pytest.mark.parametrize(
    ("name", "expected_count"),
    [("STAGING_BETA_EMAIL_DIGESTS", 5), ("PROD_BETA_EMAIL_DIGESTS", 9)],
)
def test_web_beta_cohorts_are_well_formed_digests(name, expected_count):
    entries = ts_set(BETA_ACCESS, name)
    assert len(entries) == expected_count and len(set(entries)) == expected_count
    assert all(DIGEST.match(entry) for entry in entries)


def test_toolkit_staging_cohort_has_four_digests_and_web_agrees():
    python_entries = py_set(TOOLKIT_PY, "STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS")
    web_entries = ts_set(TOOLKIT_TS, "STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS")
    assert len(python_entries) == 4 and len(set(python_entries)) == 4
    assert all(DIGEST.match(entry) for entry in python_entries)
    assert frozenset(python_entries) == frozenset(web_entries)
    assert py_set(TOOLKIT_PY, "PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS") == []
    assert ts_set(TOOLKIT_TS, "PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS") == []


def test_toolkit_staging_cohort_is_a_subset_of_the_web_staging_beta_cohort():
    toolkit = frozenset(py_set(TOOLKIT_PY, "STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS"))
    assert toolkit <= frozenset(ts_set(BETA_ACCESS, "STAGING_BETA_EMAIL_DIGESTS"))


def test_synthetic_entry_is_allowed_and_others_are_not():
    cohort = frozenset({email_digest(SYNTHETIC), email_digest("pilot-b@example.test")})
    assert email_in_allowlist(SYNTHETIC, cohort)
    assert email_in_allowlist("Pilot-A@Example.Test", cohort)
    assert not email_in_allowlist("pilot-c@example.test", cohort)
    assert not email_in_allowlist("pilot-a@example.test.evil", cohort)
    assert not email_in_allowlist("", cohort)


def test_no_email_addresses_in_the_allowlist_sources():
    for path in (BETA_ACCESS, TOOLKIT_TS, TOOLKIT_PY):
        assert EMAIL.findall(path.read_text()) == [], path.name


def test_runbook_only_names_company_or_synthetic_addresses():
    for path in (RUNBOOK,):
        for address in EMAIL.findall(path.read_text()):
            assert address.rsplit("@", 1)[1].lower() in SAFE_DOMAINS, path.name
