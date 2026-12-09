"""Pins the production Zoom allowlist fallback and everyone-on latch.

Reads source text and loads one stdlib-only module, so it needs no Core
startup. Run with --confcutdir=tests/offline. See
docs/ZOOM_BOT_ALLOWLIST_TEST_WINDOW.md. Only digests and synthetic addresses
appear here.
"""

import ast
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "app/services/zoom_webhooks.py"
CONFIGURATION = ROOT / "app/configuration/zoom.py"
RUNBOOK = ROOT / "docs/ZOOM_BOT_ALLOWLIST_TEST_WINDOW.md"
BETA_ACCESS = ROOT / "web/app/utils/beta-access.ts"
EXTRA_SETTING = "ZOOM_PROD_EXTRA_EMAIL_DIGESTS"
EVERYONE_SETTING = "ZOOM_PROD_OPEN_FOR_EVERYONE"

# Digest of the owner's built-in entry. Checked against the pre-change plaintext
# in a local, uncommitted run; the address itself is not in this file.
OWNER_DIGEST = "98b2d6355547e19446f010500cfb3df8ce41f89f7df64c885422a9cca7303971"
PLACEHOLDER = re.compile(r"^(pilot-owner|pilot-[a-h])@example\.test$")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

_spec = importlib.util.spec_from_file_location(
    "email_allowlist_for_zoom_cut", ROOT / "app/services/email_allowlist.py"
)
assert _spec and _spec.loader
email_allowlist = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(email_allowlist)


def frozenset_literal(source: str, name: str) -> list[str]:
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and [
            t.id for t in node.targets if isinstance(t, ast.Name)
        ] == [name]:
            call = node.value
            assert isinstance(call, ast.Call)
            return list(ast.literal_eval(call.args[0]))
    raise AssertionError(f"{name} not found")


def web_prod_digests() -> list[str]:
    body = re.search(
        r"const PROD_BETA_EMAIL_DIGESTS[^=]*=\s*new Set\(\[(.*?)\]\)",
        BETA_ACCESS.read_text(),
        re.S,
    )
    assert body
    return re.findall(r'"([0-9a-f]{64})"', body.group(1))


def test_built_in_production_allowlist_is_exactly_the_owner_digest():
    built_in = frozenset_literal(SOURCE.read_text(), "PROD_ZOOM_EMAIL_DIGESTS")
    assert built_in == [OWNER_DIGEST]


def test_old_plaintext_production_allowlist_is_gone():
    names = {
        t.id
        for node in ast.parse(SOURCE.read_text()).body
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name)
    }
    assert "PROD_ZOOM_EMAILS" not in names


def test_only_staging_synthetic_addresses_remain_in_zoom_webhooks():
    assert set(EMAIL.findall(SOURCE.read_text())) == {
        "zoom-reviewer@cosmaneura.com",
        "scribe-lab-a+clerk_test@cosmaneura.com",
        "scribe-lab-b+clerk_test@cosmaneura.com",
    }


def test_staging_allowlist_is_untouched():
    assert set(frozenset_literal(SOURCE.read_text(), "STAGING_ZOOM_EMAILS")) == {
        "zoom-reviewer@cosmaneura.com",
        "scribe-lab-a+clerk_test@cosmaneura.com",
        "scribe-lab-b+clerk_test@cosmaneura.com",
    }


def test_everyone_on_defaults_true_without_terraform_wiring():
    text = CONFIGURATION.read_text()
    assert re.search(
        rf'config\(\s*"{EVERYONE_SETTING}",\s*default=True,\s*cast=bool',
        text,
    )
    # Prefer a code default so production cutover needs no Plan/Apply.
    assert "ZOOM_PROD_OPEN_FOR_EVERYONE" in SOURCE.read_text()


def test_extras_setting_defaults_to_empty_for_allowlist_fallback():
    text = CONFIGURATION.read_text()
    assert re.search(
        rf'config\(\s*"{EXTRA_SETTING}",\s*default="",\s*cast=str', text
    )
    assert email_allowlist.parse_digest_list("") == frozenset()
    assert email_allowlist.parse_digest_list("  ,  ") == frozenset()


def test_setting_accepts_digests_with_whitespace_and_case():
    one, two = "a" * 64, "b" * 64
    assert email_allowlist.parse_digest_list(f" {one.upper()} , {two},") == {one, two}


@pytest.mark.parametrize(
    "bad",
    ["pilot-a@example.test", "abc", "g" * 64, "a" * 63, "a" * 65, f"{'a' * 64};x"],
)
def test_setting_rejects_anything_that_is_not_a_digest(bad):
    with pytest.raises(ValueError):
        email_allowlist.parse_digest_list(bad)


def test_runbook_lists_nine_synthetic_placeholders():
    text = RUNBOOK.read_text()
    block = text.split("<!-- original-9:start -->")[1].split("<!-- original-9:end -->")[
        0
    ]
    listed = re.findall(r"^- `([^`]+)`$", block, re.M)
    assert len(listed) == 9 and len(set(listed)) == 9
    assert all(PLACEHOLDER.match(entry) for entry in listed)


def test_runbook_restore_value_is_the_other_eight_web_prod_digests():
    text = RUNBOOK.read_text()
    block = text.split("<!-- restore-value:start -->")[1].split(
        "<!-- restore-value:end -->"
    )[0]
    match = re.search(rf"^export {EXTRA_SETTING}=(\S+)$", block, re.M)
    assert match
    value = email_allowlist.parse_digest_list(match.group(1))
    web = web_prod_digests()
    assert len(web) == 9 and OWNER_DIGEST in web
    assert len(value) == 8 and value == frozenset(web) - {OWNER_DIGEST}
    assert value.isdisjoint(
        frozenset_literal(SOURCE.read_text(), "PROD_ZOOM_EMAIL_DIGESTS")
    )


def test_runbook_and_code_only_name_known_synthetic_addresses():
    known = {
        "zoom-reviewer@cosmaneura.com",
        "scribe-lab-a+clerk_test@cosmaneura.com",
        "scribe-lab-b+clerk_test@cosmaneura.com",
    }
    for path in (RUNBOOK, SOURCE):
        for address in EMAIL.findall(path.read_text()):
            assert address in known or address.endswith("@example.test"), path.name


def test_restore_patch_is_gone_because_fallback_is_config_and_lists():
    assert not (ROOT / "docs/ZOOM_BOT_ALLOWLIST_RESTORE.patch").exists()


def test_shared_check_is_the_only_production_gate_named_in_callers():
    auth = (ROOT / "app/services/zoom_capture_authorization.py").read_text()
    assert "zoom_bot_email_allowed" in auth
    assert "ZOOM_PROD_OPEN_FOR_EVERYONE" not in auth
