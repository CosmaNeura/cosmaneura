"""Pins the temporary production Zoom allowlist cut and its restore step.

Reads the source text, so it needs no Core startup. Run with
--confcutdir=tests/offline. See docs/ZOOM_BOT_ALLOWLIST_TEST_WINDOW.md.
"""

import ast
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = "app/services/zoom_webhooks.py"
RESTORE_PATCH = ROOT / "docs/ZOOM_BOT_ALLOWLIST_RESTORE.patch"
RUNBOOK = ROOT / "docs/ZOOM_BOT_ALLOWLIST_TEST_WINDOW.md"

OWNER = "john@cosmaneura.com"
ORIGINAL_NINE = frozenset(
    {
        "dev@cosmaneura.com",
        "greg@mycatholicdoctor.com",
        "kathleen@mycatholicdoctor.com",
        "john@cosmaneura.com",
        "ortegaoscar14@gmail.com",
        "sweeman@fiathealth.org",
        "christa.thornberry@mycatholicdoctor.com",
        "maura.buete@mycatholicdoctor.com",
        "sherin.george@mycatholicdoctor.com",
    }
)


def allowlist(source: str, name: str) -> list[str]:
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and [
            t.id for t in node.targets if isinstance(t, ast.Name)
        ] == [name]:
            call = node.value
            assert isinstance(call, ast.Call)
            literal = ast.literal_eval(call.args[0])
            return list(literal)
    raise AssertionError(f"{name} not found")


def test_production_allowlist_is_cut_to_the_owner_only():
    emails = allowlist((ROOT / SOURCE).read_text(), "PROD_ZOOM_EMAILS")
    assert emails == [OWNER]


def test_staging_allowlist_is_untouched():
    assert set(allowlist((ROOT / SOURCE).read_text(), "STAGING_ZOOM_EMAILS")) == {
        "zoom-reviewer@cosmaneura.com",
        "scribe-lab-a+clerk_test@cosmaneura.com",
        "scribe-lab-b+clerk_test@cosmaneura.com",
    }


def test_restore_patch_puts_back_the_exact_original_nine(tmp_path):
    target = tmp_path / SOURCE
    target.parent.mkdir(parents=True)
    shutil.copy(ROOT / SOURCE, target)
    subprocess.run(["git", "apply", str(RESTORE_PATCH)], cwd=tmp_path, check=True)
    restored = allowlist(target.read_text(), "PROD_ZOOM_EMAILS")
    assert len(restored) == 9 and frozenset(restored) == ORIGINAL_NINE
    assert "TEMPORARY test-window cut" not in target.read_text()


def test_restore_patch_only_touches_the_allowlist_file():
    files = re.findall(r"^diff --git a/(\S+) b/", RESTORE_PATCH.read_text(), re.M)
    assert files == [SOURCE]


def test_runbook_lists_the_exact_original_nine():
    text = RUNBOOK.read_text()
    block = text.split("<!-- original-9:start -->")[1].split("<!-- original-9:end -->")[
        0
    ]
    listed = re.findall(r"^- `([^`]+)`$", block, re.M)
    assert len(listed) == 9 and frozenset(listed) == ORIGINAL_NINE
