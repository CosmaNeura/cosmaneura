"""Field+reason coverage for production Stripe configuration checks.

Covers lookup-failed (all six blank), missing-field, and wrong-prefix from the
infra precondition, and asserts the production Plan step prints field+reason
without value text. Duplicate-field detection was dropped with the .envrc
revert; .envrc stays byte-identical to master.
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
MAIN = ROOT / "infra/main.tf"
ENVRC = ROOT / ".envrc"
WORKFLOW = ROOT / ".github/workflows/infra_production_plan_local.yml"
STEP_NAME = "tofu plan against protected production state"

LEAK = "sk_live_SYNTHETIC_LEAK_TOKEN_xyzzy_9f3a_never_print"
LOOKUP_FAILED = "STRIPE fields: lookup failed (all six blank)"
VALUE_MARKERS = (
    LEAK,
    "sk_live_",
    "rk_live_",
    "whsec_",
    "acct_",
    "price_",
    "bpc_",
    "op://",
    "SYNTHETIC_VALUE",
)

SIX_FIELDS = (
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "STRIPE_ACCOUNT_ID",
    "STRIPE_PRICE_ID",
    "STRIPE_PORTAL_CONFIGURATION_ID",
    "STRIPE_API_VERSION",
)


def _stripe_field_reason(values: dict[str, str], *, integration_enabled: bool) -> str:
    """Mirror of infra/main.tf local.stripe_field_reason (closed reasons only)."""
    if not integration_enabled:
        return ""

    secret = values.get("STRIPE_SECRET_KEY", "").strip()
    webhook = values.get("STRIPE_WEBHOOK_SECRET", "").strip()
    account = values.get("STRIPE_ACCOUNT_ID", "").strip()
    price = values.get("STRIPE_PRICE_ID", "").strip()
    portal = values.get("STRIPE_PORTAL_CONFIGURATION_ID", "").strip()
    api_version = values.get("STRIPE_API_VERSION", "").strip()

    if (
        secret == ""
        and webhook == ""
        and account == ""
        and price == ""
        and portal == ""
        and api_version == ""
    ):
        return LOOKUP_FAILED

    if secret == "":
        return "STRIPE_SECRET_KEY: missing field"
    if not (secret.startswith("sk_live_") or secret.startswith("rk_live_")):
        return "STRIPE_SECRET_KEY: wrong prefix"

    if webhook == "":
        return "STRIPE_WEBHOOK_SECRET: missing field"
    if not webhook.startswith("whsec_"):
        return "STRIPE_WEBHOOK_SECRET: wrong prefix"

    if account == "":
        return "STRIPE_ACCOUNT_ID: missing field"
    if not account.startswith("acct_"):
        return "STRIPE_ACCOUNT_ID: wrong prefix"

    if price == "":
        return "STRIPE_PRICE_ID: missing field"
    if not price.startswith("price_"):
        return "STRIPE_PRICE_ID: wrong prefix"

    if portal == "":
        return "STRIPE_PORTAL_CONFIGURATION_ID: missing field"
    if not portal.startswith("bpc_"):
        return "STRIPE_PORTAL_CONFIGURATION_ID: wrong prefix"

    if api_version == "":
        return "STRIPE_API_VERSION: missing field"
    return ""


def _valid_integration_values() -> dict[str, str]:
    return {
        "STRIPE_SECRET_KEY": "sk_live_SYNTHETIC_VALUE_secret",
        "STRIPE_WEBHOOK_SECRET": "whsec_SYNTHETIC_VALUE_webhook",
        "STRIPE_ACCOUNT_ID": "acct_SYNTHETIC_VALUE_account",
        "STRIPE_PRICE_ID": "price_SYNTHETIC_VALUE_price",
        "STRIPE_PORTAL_CONFIGURATION_ID": "bpc_SYNTHETIC_VALUE_portal",
        "STRIPE_API_VERSION": "2025-09-30.clover",
    }


def test_lookup_failed_when_all_six_blank() -> None:
    message = _stripe_field_reason(
        {field: "" for field in SIX_FIELDS},
        integration_enabled=True,
    )
    assert message == LOOKUP_FAILED
    for field in SIX_FIELDS:
        assert field.split("_")[0] == "STRIPE"  # fields remain named in SIX_FIELDS
    assert "STRIPE fields" in message
    assert "lookup failed" in message
    for marker in VALUE_MARKERS:
        assert marker not in message


@pytest.mark.parametrize(
    ("field", "reason", "mutate"),
    [
        (
            "STRIPE_SECRET_KEY",
            "missing field",
            lambda v: v.__setitem__("STRIPE_SECRET_KEY", ""),
        ),
        (
            "STRIPE_SECRET_KEY",
            "wrong prefix",
            lambda v: v.__setitem__(
                "STRIPE_SECRET_KEY", "not_a_live_key_SYNTHETIC_VALUE"
            ),
        ),
        (
            "STRIPE_WEBHOOK_SECRET",
            "missing field",
            lambda v: v.__setitem__("STRIPE_WEBHOOK_SECRET", ""),
        ),
        (
            "STRIPE_WEBHOOK_SECRET",
            "wrong prefix",
            lambda v: v.__setitem__("STRIPE_WEBHOOK_SECRET", "bad_SYNTHETIC_VALUE"),
        ),
        (
            "STRIPE_ACCOUNT_ID",
            "missing field",
            lambda v: v.__setitem__("STRIPE_ACCOUNT_ID", ""),
        ),
        (
            "STRIPE_ACCOUNT_ID",
            "wrong prefix",
            lambda v: v.__setitem__("STRIPE_ACCOUNT_ID", "bad_SYNTHETIC_VALUE"),
        ),
        (
            "STRIPE_PRICE_ID",
            "missing field",
            lambda v: v.__setitem__("STRIPE_PRICE_ID", ""),
        ),
        (
            "STRIPE_PRICE_ID",
            "wrong prefix",
            lambda v: v.__setitem__("STRIPE_PRICE_ID", "bad_SYNTHETIC_VALUE"),
        ),
        (
            "STRIPE_PORTAL_CONFIGURATION_ID",
            "missing field",
            lambda v: v.__setitem__("STRIPE_PORTAL_CONFIGURATION_ID", ""),
        ),
        (
            "STRIPE_PORTAL_CONFIGURATION_ID",
            "wrong prefix",
            lambda v: v.__setitem__(
                "STRIPE_PORTAL_CONFIGURATION_ID", "bad_SYNTHETIC_VALUE"
            ),
        ),
        (
            "STRIPE_API_VERSION",
            "missing field",
            lambda v: v.__setitem__("STRIPE_API_VERSION", ""),
        ),
    ],
)
def test_missing_and_wrong_prefix_reasons(field: str, reason: str, mutate) -> None:
    values = _valid_integration_values()
    mutate(values)
    message = _stripe_field_reason(values, integration_enabled=True)
    assert message == f"{field}: {reason}"
    assert message != LOOKUP_FAILED
    for marker in VALUE_MARKERS:
        assert marker not in message


def test_success_path_silent_when_integration_shapes_ok() -> None:
    assert (
        _stripe_field_reason(_valid_integration_values(), integration_enabled=True)
        == ""
    )
    assert _stripe_field_reason({}, integration_enabled=False) == ""


def test_main_tf_wires_field_reason_into_precondition_error_message() -> None:
    source = MAIN.read_text(encoding="utf-8")
    assert "stripe_field_reason" in source
    assert "stripe_configuration_error_message" in source
    assert "error_message = local.stripe_configuration_error_message" in source
    assert source.count("error_message = local.stripe_configuration_error_message") == 2
    assert f'"{LOOKUP_FAILED}"' in source
    assert "stripe_all_six_blank" in source
    for field in SIX_FIELDS:
        if field == "STRIPE_API_VERSION":
            assert f'"{field}: missing field"' in source
        else:
            assert f'"{field}: missing field"' in source
            assert f'"{field}: wrong prefix"' in source
    assert LEAK not in source
    assert "missing field" in source
    assert "wrong prefix" in source
    assert "lookup failed" in source
    assert "duplicate field" not in source


def test_envrc_matches_master_byte_for_byte() -> None:
    # Staging-control audits .envrc; this PR must leave it identical to master.
    result = subprocess.run(
        ["git", "diff", "--exit-code", "origin/master", "--", ".envrc"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'chmod 0600 "$tmpfile"' in ENVRC.read_text(encoding="utf-8")


def _plan_step_run() -> str:
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in document["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == STEP_NAME:
                run = step.get("run")
                assert isinstance(run, str) and run.strip()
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
    script = bin_dir / "python3"
    script.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            set -euo pipefail
            cat >/dev/null
            printf 'rendered\\n'
            """
        ),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _run_plan_step(
    tmp_path: Path, *, plan_text: str, plan_exit: int
) -> subprocess.CompletedProcess[str]:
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
    (tmp_path / "home").mkdir()

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', os.defpath)}",
        "TMPDIR": str(tmpdir),
        "GITHUB_STEP_SUMMARY": str(summary),
        "LC_ALL": "C",
        "HOME": str(tmp_path / "home"),
    }
    return subprocess.run(
        ["bash", "-c", _plan_step_run()],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


@pytest.mark.parametrize(
    "message",
    [
        "STRIPE_SECRET_KEY: missing field",
        "STRIPE_WEBHOOK_SECRET: wrong prefix",
        LOOKUP_FAILED,
    ],
)
def test_plan_prints_field_reason_without_value_text(
    tmp_path: Path, message: str
) -> None:
    plan_text = (
        "Error: Resource precondition failed\n"
        "local.stripe_configuration_valid was false\n"
        f"{message}\n"
        f"marker={LEAK}\n"
        "op://SyntheticVault/synthetic-item/secret-key\n"
    )
    result = _run_plan_step(tmp_path, plan_text=plan_text, plan_exit=1)
    assert result.returncode == 1
    assert result.stdout == f"{message}\n"
    assert result.stderr == ""
    combined = result.stdout + result.stderr
    assert LEAK not in combined
    assert "op://" not in combined
    assert "SyntheticVault" not in combined
    assert "duplicate field" not in combined


def test_plan_success_path_remains_silent(tmp_path: Path) -> None:
    result = _run_plan_step(
        tmp_path,
        plan_text=f"Plan: 0 to add, 0 to change, 0 to destroy. {LEAK}\n",
        plan_exit=0,
    )
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""
    assert "STRIPE_" not in result.stdout
    assert LEAK not in result.stdout + result.stderr
