"""Synthetic tests for op_inject_source field+reason failures.

Drives the real helper from ``.envrc`` with a mocked ``op``. Asserts named
field + closed reason on lookup/duplicate failure, silent success, and that no
value text (including synthetic placeholders) appears in output.
"""

from __future__ import annotations

import re
import stat
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENVRC = ROOT / ".envrc"

# Obviously fake synthetic value material — must never appear in helper output.
LEAK = "sk_live_SYNTHETIC_LEAK_TOKEN_xyzzy_9f3a_never_print"
REASONS = ("lookup failed", "missing field", "duplicate field", "wrong prefix")


def _extract_op_inject_source() -> str:
    source = ENVRC.read_text(encoding="utf-8")
    start = source.index("op_inject_source() {")
    # Function ends at the closing brace before the RENDER_DIRENV block.
    end = source.index(
        "\n# this is hack to allow us to render a specific .env file", start
    )
    block = source[start:end].rstrip()
    assert block.startswith("op_inject_source() {")
    assert block.endswith("}")
    return block


def _run_helper(
    tmp_path: Path,
    *,
    heredoc: str,
    op_script: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    op_bin = bin_dir / "op"
    op_bin.write_text(op_script, encoding="utf-8")
    op_bin.chmod(op_bin.stat().st_mode | stat.S_IXUSR)

    # Write an unindented driver so the heredoc terminator is column-0 and
    # export lines have no leading whitespace (case patterns require that).
    driver = tmp_path / "run_inject.sh"
    driver.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n" + _extract_op_inject_source() + "\n"
        "op_inject_source <<'EOF'\n" + heredoc.rstrip("\n") + "\nEOF\n"
        "printf 'SUCCESS\\n'\n",
        encoding="utf-8",
    )
    driver.chmod(driver.stat().st_mode | stat.S_IXUSR)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "LC_ALL": "C",
        "HOME": str(tmp_path / "home"),
        **(extra_env or {}),
    }
    (tmp_path / "home").mkdir(exist_ok=True)
    return subprocess.run(
        ["bash", str(driver)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


def _assert_no_value_leak(output: str) -> None:
    assert LEAK not in output
    assert "op://" not in output
    assert "SYNTHETIC" not in output
    for reason in REASONS:
        # Reason text may appear; value-like tokens must not.
        pass
    assert not re.search(r"sk_live_|rk_live_|whsec_|acct_|price_|bpc_", output)


def test_lookup_failed_names_field_and_omits_value(tmp_path: Path) -> None:
    # Fail whenever webhook-secret appears; succeed for other single-field lines.
    op_script = textwrap.dedent(
        """\
        #!/usr/bin/env bash
        set -euo pipefail
        input=$(cat)
        if grep -q 'webhook-secret' <<<"$input"; then
          exit 1
        fi
        while IFS= read -r line || [ -n "$line" ]; do
          case "$line" in
            export\\ *=*)
              var="${line#export }"
              var="${var%%=*}"
              printf 'export %s=%s\\n' "$var" "fixture-$var"
              ;;
            *)
              printf '%s\\n' "$line"
              ;;
          esac
        done <<<"$input"
        exit 0
        """
    )
    heredoc = "\n".join(
        [
            "export STRIPE_SECRET_KEY='op://SyntheticVault/synthetic-item/secret-key'",
            "export STRIPE_WEBHOOK_SECRET='op://SyntheticVault/synthetic-item/webhook-secret'",
            "export STRIPE_ACCOUNT_ID='op://SyntheticVault/synthetic-item/account-id'",
        ]
    )
    result = _run_helper(tmp_path, heredoc=heredoc, op_script=op_script)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == "STRIPE_WEBHOOK_SECRET: lookup failed"
    _assert_no_value_leak(result.stdout + result.stderr)
    assert LEAK not in result.stdout + result.stderr


def test_duplicate_field_names_field_and_omits_value(tmp_path: Path) -> None:
    op_script = textwrap.dedent(
        """\
        #!/usr/bin/env bash
        set -euo pipefail
        # Must not be reached for duplicate detection.
        exit 99
        """
    )
    heredoc = "\n".join(
        [
            f"export STRIPE_PRICE_ID='{LEAK}'",
            "export STRIPE_ACCOUNT_ID='op://SyntheticVault/synthetic-item/account-id'",
            f"export STRIPE_PRICE_ID='{LEAK}'",
        ]
    )
    result = _run_helper(tmp_path, heredoc=heredoc, op_script=op_script)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == "STRIPE_PRICE_ID: duplicate field"
    _assert_no_value_leak(result.stdout + result.stderr)


def test_success_path_is_silent(tmp_path: Path) -> None:
    op_script = textwrap.dedent(
        """\
        #!/usr/bin/env bash
        set -euo pipefail
        input=$(cat)
        while IFS= read -r line || [ -n "$line" ]; do
          case "$line" in
            export\\ *=*)
              var="${line#export }"
              var="${var%%=*}"
              printf 'export %s=%s\\n' "$var" "fixture-$var"
              ;;
            *)
              printf '%s\\n' "$line"
              ;;
          esac
        done <<<"$input"
        exit 0
        """
    )
    heredoc = "\n".join(
        [
            "export STRIPE_SECRET_KEY='op://SyntheticVault/synthetic-item/secret-key'",
            "export STRIPE_WEBHOOK_SECRET='op://SyntheticVault/synthetic-item/webhook-secret'",
        ]
    )
    result = _run_helper(tmp_path, heredoc=heredoc, op_script=op_script)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "SUCCESS\n"
    assert result.stderr == ""
    for reason in REASONS:
        assert reason not in result.stdout
        assert reason not in result.stderr
    _assert_no_value_leak(result.stdout + result.stderr)


def test_helper_never_echoes_op_cli_stderr(tmp_path: Path) -> None:
    op_script = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        set -euo pipefail
        echo 'could not resolve op://SyntheticVault/synthetic-item/secret-key value={LEAK}' >&2
        exit 1
        """
    )
    heredoc = "export STRIPE_SECRET_KEY='op://SyntheticVault/synthetic-item/secret-key'"
    result = _run_helper(tmp_path, heredoc=heredoc, op_script=op_script)
    assert result.returncode == 1
    assert result.stderr.strip() == "STRIPE_SECRET_KEY: lookup failed"
    combined = result.stdout + result.stderr
    assert "could not resolve" not in combined
    assert "op://" not in combined
    assert LEAK not in combined
