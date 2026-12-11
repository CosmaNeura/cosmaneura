"""Synthetic classification of production tofu plan failure categories.

Extracts the inline shell from the production Plan workflow step and drives it
with a fake ``tofu`` that emits only synthetic failure text. Asserts exactly
one fixed category line, no capture leakage, exit-code preservation, untouched
0|2 handling, and temp-file cleanup via the EXIT trap.
"""

from __future__ import annotations

import os
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/infra_production_plan_local.yml"
STEP_NAME = "tofu plan against protected production state"

CATEGORIES = (
    "1Password field/item resolution",
    "Stripe configuration check (stripe_configuration_valid precondition)",
    "state lock",
    "Azure auth",
    "other",
)

# Unique synthetic fragments that must never appear in classifier output.
LEAK = "SYNTHETIC_PLAN_LEAK_TOKEN_NEVER_ECHO_me_xyzzy_9f3a"

SYNTHETIC_FAILURES: dict[str, tuple[str, int]] = {
    "1Password field/item resolution": (
        "Error: Invalid value for variable\n"
        f"could not resolve op://Production/synthetic-item/password ({LEAK})\n"
        "item not found in vault\n",
        1,
    ),
    "Stripe configuration check (stripe_configuration_valid precondition)": (
        "Error: Resource precondition failed\n"
        "local.stripe_configuration_valid was false\n"
        "Stripe integration/acquisition flags and required configuration "
        f"are inconsistent marker={LEAK}\n",
        1,
    ),
    "state lock": (
        "Error acquiring the state lock\n"
        "Lock Info:\n"
        f"  ID:        synthetic-lock-{LEAK}\n"
        "  Path:      /synthetic/state/path\n"
        "  Operation: OperationTypePlan\n",
        1,
    ),
    "Azure auth": (
        "Error: building account: could not acquire access token\n"
        f"AADSTS700016: Application not found in directory. path=/subscriptions/{LEAK}\n"
        "AuthorizationFailed: The client does not have authorization\n",
        1,
    ),
    "other": (
        "Error: Unsupported attribute\n"
        f"resource address azurerm_container_app.api[{LEAK}]\n"
        "This failure has no matching closed category.\n",
        3,
    ),
}


def _plan_step_run() -> str:
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in document["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == STEP_NAME:
                run = step.get("run")
                assert isinstance(run, str) and run.strip(), (
                    "plan step run block missing"
                )
                return run
    raise AssertionError(f"step not found: {STEP_NAME}")


def _write_fake_tofu(bin_dir: Path, *, plan_output: Path, plan_exit: int) -> None:
    script = bin_dir / "tofu"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            if [[ "${{1-}}" == "plan" ]]; then
              cat {plan_output.as_posix()!r}
              exit {plan_exit}
            fi
            if [[ "${{1-}}" == "show" ]]; then
              printf '%s\\n' '{{"format_version":"1.0","resource_changes":[]}}'
              exit 0
            fi
            printf 'unexpected tofu invocation: %s\\n' "$*" >&2
            exit 99
            """
        ),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _write_fake_python(bin_dir: Path) -> None:
    """Stub ``python3`` so success-path render does not need the real module."""
    script = bin_dir / "python3"
    script.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            set -euo pipefail
            # Consume stdin from tofu show and append a fixed marker.
            cat >/dev/null
            printf 'rendered\\n'
            """
        ),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _run_plan_step(
    tmp_path: Path,
    *,
    plan_text: str,
    plan_exit: int,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    plan_output = tmp_path / "fake-plan-output.txt"
    plan_output.write_text(plan_text, encoding="utf-8")
    _write_fake_tofu(bin_dir, plan_output=plan_output, plan_exit=plan_exit)
    _write_fake_python(bin_dir)

    work = tmp_path / "infra"
    work.mkdir()
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")

    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', os.defpath)}",
        "TMPDIR": str(tmpdir),
        "GITHUB_STEP_SUMMARY": str(summary),
        "LC_ALL": "C",
        "HOME": str(tmp_path / "home"),
    }
    (tmp_path / "home").mkdir()

    program = _plan_step_run()
    result = subprocess.run(
        ["bash", "-c", program],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    return result, tmpdir


@pytest.mark.parametrize("category", CATEGORIES)
def test_failure_emits_exactly_one_category_line(tmp_path, category):
    plan_text, plan_exit = SYNTHETIC_FAILURES[category]
    result, tmpdir = _run_plan_step(tmp_path, plan_text=plan_text, plan_exit=plan_exit)

    assert result.returncode == plan_exit
    assert result.stdout == f"{category}\n"
    assert result.stderr == ""
    assert LEAK not in result.stdout
    assert LEAK not in result.stderr
    assert "op://" not in result.stdout
    assert "AADSTS" not in result.stdout
    assert "Lock Info" not in result.stdout
    assert "azurerm_container_app" not in result.stdout
    assert "/synthetic/" not in result.stdout
    assert "opaque synthetic failure" not in result.stdout
    assert list(tmpdir.iterdir()) == []


def test_priority_prefers_onepassword_over_later_categories(tmp_path):
    mixed = (
        f"AADSTS700016 and Error acquiring the state lock and {LEAK}\n"
        "local.stripe_configuration_valid was false\n"
        "could not resolve op://Production/synthetic-item/password\n"
    )
    result, tmpdir = _run_plan_step(tmp_path, plan_text=mixed, plan_exit=1)
    assert result.returncode == 1
    assert result.stdout == "1Password field/item resolution\n"
    assert LEAK not in result.stdout
    assert list(tmpdir.iterdir()) == []


def test_priority_prefers_stripe_field_reason_over_generic_categories(tmp_path):
    mixed = (
        f"AADSTS700016 and Error acquiring the state lock and {LEAK}\n"
        "local.stripe_configuration_valid was false\n"
        "STRIPE_SECRET_KEY: wrong prefix\n"
        "could not resolve op://Production/synthetic-item/password\n"
        f"value={LEAK}\n"
    )
    result, tmpdir = _run_plan_step(tmp_path, plan_text=mixed, plan_exit=1)
    assert result.returncode == 1
    assert result.stdout == "STRIPE_SECRET_KEY: wrong prefix\n"
    assert LEAK not in result.stdout
    assert "op://" not in result.stdout
    assert list(tmpdir.iterdir()) == []


def test_priority_prefers_stripe_lookup_failed_over_generic_categories(tmp_path):
    mixed = (
        f"AADSTS700016 and Error acquiring the state lock and {LEAK}\n"
        "local.stripe_configuration_valid was false\n"
        "STRIPE fields: lookup failed (all six blank)\n"
        "could not resolve op://Production/synthetic-item/password\n"
        f"value={LEAK}\n"
    )
    result, tmpdir = _run_plan_step(tmp_path, plan_text=mixed, plan_exit=1)
    assert result.returncode == 1
    assert result.stdout == "STRIPE fields: lookup failed (all six blank)\n"
    assert LEAK not in result.stdout
    assert "op://" not in result.stdout
    assert "duplicate field" not in result.stdout
    assert list(tmpdir.iterdir()) == []


@pytest.mark.parametrize("plan_exit", [0, 2])
def test_exit_zero_and_two_print_no_category_and_continue(tmp_path, plan_exit):
    # Success path must not print a category line. Fake tofu show + python3
    # stubs let the step finish the same way the real step would after plan.
    result, tmpdir = _run_plan_step(
        tmp_path,
        plan_text=f"Plan: 0 to add, 0 to change, 0 to destroy. {LEAK}\n",
        plan_exit=plan_exit,
    )
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""
    for category in CATEGORIES:
        assert category not in result.stdout
        assert category not in result.stderr
    assert LEAK not in result.stdout
    assert LEAK not in result.stderr
    assert list(tmpdir.iterdir()) == []


def test_trap_removes_temp_file_on_failure(tmp_path):
    result, tmpdir = _run_plan_step(
        tmp_path,
        plan_text=f"opaque synthetic failure {LEAK}\n",
        plan_exit=7,
    )
    assert result.returncode == 7
    assert result.stdout == "other\n"
    assert LEAK not in result.stdout
    assert list(tmpdir.iterdir()) == []


def test_workflow_keeps_inline_closed_categories_and_shred_trap():
    run = _plan_step_run()
    assert "mktemp" in run
    assert "shred" in run
    assert "EXIT INT TERM" in run
    assert 'exit "$plan_exit"' in run
    assert "OpenTofu plan returned an unexpected exit status." not in run
    assert "set -x" not in run
    for category in CATEGORIES:
        assert f'echo "{category}"' in run
    # Capture stays private: never echo the log path contents / captured lines.
    assert 'cat "$plan_log"' not in run
    assert "cat $plan_log" not in run
