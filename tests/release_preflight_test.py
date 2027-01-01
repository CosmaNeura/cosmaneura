# fmt: off
"""Tests for the read-only Release verified candidate preflight."""
from __future__ import annotations  # noqa: I001

import hashlib
import io
import json
import zipfile
import ast
import textwrap
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from scripts import release_preflight as preflight
from scripts.verify_release_verified_candidate import STAGING_WORKFLOW, STAGING_WORKFLOW_NAME

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/release_preflight.py"
GATE = ROOT / "scripts/release_verified_candidate_gate.py"
DOC = ROOT / "docs/flight-plans/release-preflight.md"

CANDIDATE = "a" * 40
APPLY_SHA = "b" * 40
DIGEST = "sha256:" + "c" * 64
CONFIG_HASH = "sha256:" + "d" * 64
STAGING_RUN_ID = "991001"
APPLY_RUN_ID = "882001"
CANARY = "canary-secret-value-NEVER-PRINT-me-9f3c"


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, payload in files.items():
            bundle.writestr(name, payload)
    return buffer.getvalue()


def _release_artifact(*, candidate: str = CANDIDATE, digest: str = DIGEST, config_hash: str = CONFIG_HASH) -> bytes:
    payload = {
        "source_sha": candidate,
        "image": {"digest": digest},
        "release_contract_result": "passed",
        "deployment_outcome": "success",
        "staging_effective_configuration": {
            "expected_sha256": config_hash,
            "observed_sha256": config_hash,
        },
        "github": {"run_id": int(STAGING_RUN_ID), "run_attempt": 1},
    }
    raw = json.dumps(payload, sort_keys=True).encode()
    return _zip_bytes(
        {
            "release.json": raw,
            "SHA256SUMS": f"{hashlib.sha256(raw).hexdigest()}  release.json\n".encode(),
        }
    )


class FakeRunner:
    """Deterministic gh/az/git stand-in built from real-incident shapes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.diff_names: dict[tuple[str, ...], list[str]] = {}
        self.diff_text: dict[tuple[str, ...], str] = {}
        self.gh: dict[str, Any] = {}
        self.gh_bytes: dict[str, bytes] = {}
        self.az: dict[tuple[str, ...], preflight.CommandResult] = {}
        self.canary_emitted = False

    def set_happy_path(self) -> None:
        self.gh[f"repos/{preflight.REPOSITORY}/actions/runs/{STAGING_RUN_ID}"] = {
            "id": int(STAGING_RUN_ID),
            "name": STAGING_WORKFLOW_NAME,
            "path": STAGING_WORKFLOW,
            "event": "workflow_dispatch",
            "head_branch": "master",
            "head_sha": CANDIDATE,
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
        self.gh[
            f"repos/{preflight.REPOSITORY}/actions/runs/{STAGING_RUN_ID}/artifacts?per_page=100"
        ] = {
            "artifacts": [
                {
                    "id": 7001,
                    "name": f"canonical-staging-release-{CANDIDATE}-{STAGING_RUN_ID}-1",
                    "expired": False,
                }
            ]
        }
        self.gh_bytes[
            f"repos/{preflight.REPOSITORY}/actions/artifacts/7001/zip"
        ] = _release_artifact()
        self.gh[f"repos/{preflight.REPOSITORY}/actions/runs/{APPLY_RUN_ID}"] = {
            "id": int(APPLY_RUN_ID),
            "name": "Terraform Apply",
            "path": ".github/workflows/infra_apply_local.yml",
            "event": "workflow_dispatch",
            "head_branch": "master",
            "head_sha": APPLY_SHA,
            "status": "completed",
            "conclusion": "success",
        }
        self.gh[
            f"repos/{preflight.REPOSITORY}/environments/production/secrets?per_page=100"
        ] = {
            "secrets": [
                {"name": name}
                for name in preflight.REQUIRED_GITHUB_ENVIRONMENT_SECRETS
            ]
        }
        self.diff_names[("git", "diff", "--name-only", APPLY_SHA, CANDIDATE)] = []
        self.diff_text[("git", "diff", APPLY_SHA, CANDIDATE)] = ""
        self.az[
            (
                "az",
                "containerapp",
                "show",
                "-n",
                preflight.STAGING_APP,
                "-g",
                preflight.STAGING_RESOURCE_GROUP,
            )
        ] = preflight.CommandResult(
            returncode=0,
            stdout=json.dumps(
                [
                    {"name": "STRIPE_BILLING_ENABLED", "value": "true"},
                    {
                        "name": "STAGING_EFFECTIVE_CONFIGURATION_SHA256",
                        "value": CONFIG_HASH,
                    },
                    {"name": "DATABASE_URL", "secretRef": "database-url"},
                ]
            ),
        )
        self.az[
            (
                "az",
                "containerapp",
                "job",
                "secret",
                "list",
                "-n",
                preflight.PRODUCTION_MIGRATION_JOB,
                "-g",
                preflight.PRODUCTION_RESOURCE_GROUP,
            )
        ] = preflight.CommandResult(
            returncode=0,
            stdout=json.dumps([{"name": "database-url"}, {"name": "database-url-v2"}]),
        )
        self.az[("az", "account", "show")] = preflight.CommandResult(
            returncode=0,
            stdout=json.dumps({"id": preflight.EXPECTED_SUBSCRIPTION_ID, "name": "prod"}),
        )
        self.az[("az", "account", "get-access-token")] = preflight.CommandResult(
            returncode=0,
            stdout="TOKEN_MATERIAL_MUST_NOT_APPEAR\n",
        )
        self.az[("az", "rest")] = preflight.CommandResult(
            returncode=0,
            stdout=json.dumps({"value": [{"name": "database-url"}, {"name": "database-url-v2"}]}),
        )

    def __call__(self, argv: Sequence[str]) -> preflight.CommandResult:
        args = tuple(argv)
        self.calls.append(args)
        if args and args[0] == "gh" and args[1] == "api":
            path = args[2]
            if path in self.gh_bytes:
                return preflight.CommandResult(
                    returncode=0, stdout="", stdout_bytes=self.gh_bytes[path]
                )
            if path in self.gh:
                payload = self.gh[path]
                if "--jq" in args:
                    # Not used on happy path JSON loads.
                    return preflight.CommandResult(returncode=0, stdout=str(payload))
                return preflight.CommandResult(
                    returncode=0, stdout=json.dumps(payload)
                )
            return preflight.CommandResult(returncode=1, stdout="", stderr="not found")
        if args[:3] == ("git", "diff", "--name-only"):
            left, right = args[3], args[4]
            key = ("git", "diff", "--name-only", left, right)
            names = self.diff_names.get(key, [])
            # Filter to requested path prefixes when present.
            paths = set(args[6:]) if len(args) > 6 and args[5] == "--" else None
            if paths is not None:
                filtered = []
                for name in names:
                    if name in paths or any(
                        name == path or name.startswith(path.rstrip("/") + "/")
                        for path in paths
                    ):
                        filtered.append(name)
                names = filtered
            return preflight.CommandResult(returncode=0, stdout="\n".join(names) + ("\n" if names else ""))
        if args[:2] == ("git", "diff") and "--name-only" not in args:
            left, right = args[2], args[3]
            key = ("git", "diff", left, right)
            text = self.diff_text.get(key, "")
            return preflight.CommandResult(returncode=0, stdout=text)
        if args and args[0] == "az":
            for prefix, result in self.az.items():
                if args[: len(prefix)] == prefix:
                    # Inject canary only into stderr of az failures/successes when asked.
                    if self.canary_emitted or CANARY in (result.stderr or ""):
                        pass
                    return result
            return preflight.CommandResult(returncode=1, stdout="", stderr=CANARY)
        return preflight.CommandResult(returncode=1, stdout="", stderr="unexpected")


def _gate_paths_from_source(source: str) -> tuple[str, ...]:
    tree = ast.parse(source)
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name != "main":
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.Assign):
                continue
            if not any(
                isinstance(target, ast.Name) and target.id == "paths"
                for target in stmt.targets
            ):
                continue
            assert isinstance(stmt.value, ast.List)
            return tuple(
                element.value
                for element in stmt.value.elts
                if isinstance(element, ast.Constant) and isinstance(element.value, str)
            )
    raise AssertionError("paths list not found in gate main()")


def test_script_is_outside_watched_list_and_docs_exist():
    assert SCRIPT.is_file()
    assert DOC.is_file()
    watched = preflight.ReleasePreflight.load_watched_production_paths(GATE)
    assert watched
    assert "scripts/release_preflight.py" not in watched
    source = SCRIPT.read_text()
    assert "load_watched_production_paths" in source
    assert "from scripts.release_verified_candidate_gate import" not in source
    assert "import ast" in source


def test_happy_path_prints_clicks_and_exits_zero(capsys):
    runner = FakeRunner()
    runner.set_happy_path()
    code = preflight.main(
        [
            "--candidate-sha",
            CANDIDATE,
            "--staging-run-id",
            STAGING_RUN_ID,
            "--terraform-apply-run-id",
            APPLY_RUN_ID,
            "--recall-choice",
            "recall_callback_deferred_recall_off",
        ],
        runner=runner,
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "[PASS] 1. Staging deploy" in out
    assert DIGEST in out
    assert "RESULT: PASS" in out
    assert "github_hosted_fallback_authorized" in out
    assert "True" in out
    assert "recall_callback_deferred_recall_off" in out


def test_json_output_shape(capsys):
    runner = FakeRunner()
    runner.set_happy_path()
    code = preflight.main(
        [
            "--candidate-sha",
            CANDIDATE,
            "--staging-run-id",
            STAGING_RUN_ID,
            "--terraform-apply-run-id",
            APPLY_RUN_ID,
            "--json",
        ],
        runner=runner,
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["result"] == "PASS"
    assert payload["clicks"][0]["field"] == "workflow"
    assert payload["clicks"][0]["value"] == "Release verified candidate"
    assert payload["clicks"][2]["field"] == "github_hosted_fallback_authorized"
    assert payload["clicks"][2]["value"] is True


def test_case_a_staging_env_change_watched_infra_and_billing_off(capsys):
    runner = FakeRunner()
    runner.set_happy_path()
    runner.diff_names[("git", "diff", "--name-only", APPLY_SHA, CANDIDATE)] = [
        ".env.staging.backend",
        "infra/main.tf",
    ]
    # Billing off for the dedicated query and the broader env show.
    off = preflight.CommandResult(
        returncode=0,
        stdout=json.dumps([{"name": "STRIPE_BILLING_ENABLED", "value": "false"}]),
    )
    runner.az[
        (
            "az",
            "containerapp",
            "show",
            "-n",
            preflight.STAGING_APP,
            "-g",
            preflight.STAGING_RESOURCE_GROUP,
        )
    ] = off
    code = preflight.main(
        [
            "--candidate-sha",
            CANDIDATE,
            "--staging-run-id",
            STAGING_RUN_ID,
            "--terraform-apply-run-id",
            APPLY_RUN_ID,
        ],
        runner=runner,
    )
    assert code == 1
    out = capsys.readouterr().out
    assert "[STOP] 2. Staging config hash" in out
    assert "preservation mode" in out.lower() or "preservation" in out.lower()
    assert "[STOP] 3. Watched production paths" in out
    assert "Terraform Plan and Apply needed first" in out
    assert "[WARN] 6. Staging billing" in out
    assert "Live checkout cannot be tested on staging" in out


def test_case_b_stripe_price_ids_need_terraform_apply(capsys):
    runner = FakeRunner()
    runner.set_happy_path()
    # No watched-path file list change, but the settings diff mentions price ids
    # that only land via Terraform Apply / 1Password → infra env.
    runner.diff_text[("git", "diff", APPLY_SHA, CANDIDATE)] = (
        "diff --git a/infra/main.tf b/infra/main.tf\n"
        "+# rotate STRIPE_PRICE_ID and STRIPE_MCD_PRICE_ID from 1Password\n"
    )
    code = preflight.main(
        [
            "--candidate-sha",
            CANDIDATE,
            "--staging-run-id",
            STAGING_RUN_ID,
            "--terraform-apply-run-id",
            APPLY_RUN_ID,
        ],
        runner=runner,
    )
    assert code == 1
    out = capsys.readouterr().out
    assert "[STOP] 3. Watched production paths" in out
    assert "STRIPE_PRICE_ID" in out
    assert "Terraform Plan and Apply needed first" in out
    assert "Release cannot apply" in out or "image" in out.lower()


@pytest.mark.parametrize(
    "failure",
    ["account_show", "subscription", "access_token"],
)
def test_case_c_azure_identity_stops(failure, capsys):
    runner = FakeRunner()
    runner.set_happy_path()
    if failure == "account_show":
        runner.az[("az", "account", "show")] = preflight.CommandResult(
            returncode=1, stdout="", stderr=CANARY
        )
    elif failure == "subscription":
        runner.az[("az", "account", "show")] = preflight.CommandResult(
            returncode=0,
            stdout=json.dumps({"id": "00000000-0000-0000-0000-000000000000"}),
        )
    else:
        runner.az[("az", "account", "get-access-token")] = preflight.CommandResult(
            returncode=1, stdout="", stderr=CANARY
        )
    code = preflight.main(
        [
            "--candidate-sha",
            CANDIDATE,
            "--staging-run-id",
            STAGING_RUN_ID,
            "--terraform-apply-run-id",
            APPLY_RUN_ID,
        ],
        runner=runner,
    )
    assert code == 1
    out = capsys.readouterr().out
    assert "[STOP] 5. Azure identity" in out
    if failure == "account_show":
        assert "az account show failed" in out
    elif failure == "subscription":
        assert "subscription does not match" in out
    else:
        assert "get-access-token failed" in out
    assert CANARY not in out


def test_canary_secret_never_appears_in_output(capsys):
    runner = FakeRunner()
    runner.set_happy_path()
    runner.canary_emitted = True
    # Force a secrets listing failure whose stderr carries the canary.
    runner.az[
        (
            "az",
            "containerapp",
            "job",
            "secret",
            "list",
            "-n",
            preflight.PRODUCTION_MIGRATION_JOB,
            "-g",
            preflight.PRODUCTION_RESOURCE_GROUP,
        )
    ] = preflight.CommandResult(returncode=1, stdout="", stderr=CANARY)
    code = preflight.main(
        [
            "--candidate-sha",
            CANDIDATE,
            "--staging-run-id",
            STAGING_RUN_ID,
            "--terraform-apply-run-id",
            APPLY_RUN_ID,
            "--json",
        ],
        runner=runner,
    )
    assert code == 1
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert CANARY not in combined
    assert "TOKEN_MATERIAL_MUST_NOT_APPEAR" not in combined


def test_each_check_callable_directly():
    runner = FakeRunner()
    runner.set_happy_path()
    assert (
        preflight.ReleasePreflight.check_staging_deploy(
            runner=runner, candidate_sha=CANDIDATE, staging_run_id=STAGING_RUN_ID
        ).status
        == "PASS"
    )
    assert (
        preflight.ReleasePreflight.check_staging_runtime_preservation(
            runner=runner,
            candidate_sha=CANDIDATE,
            baseline_sha=APPLY_SHA,
            expected_configuration_sha256=CONFIG_HASH,
        ).status
        == "PASS"
    )
    assert (
        preflight.ReleasePreflight.check_watched_production_paths(
            runner=runner,
            candidate_sha=CANDIDATE,
            terraform_apply_run_id=APPLY_RUN_ID,
        ).status
        == "PASS"
    )
    assert preflight.ReleasePreflight.check_required_secrets(runner=runner).status == "PASS"
    assert preflight.ReleasePreflight.check_azure_identity(runner=runner).status == "PASS"
    assert preflight.ReleasePreflight.check_staging_billing(runner=runner).status == "PASS"


def test_ast_parsed_watched_list_matches_gate_file():
    parsed = preflight.ReleasePreflight.load_watched_production_paths(GATE)
    expected = _gate_paths_from_source(GATE.read_text())
    assert parsed == expected
    assert "scripts/release_verified_candidate_gate.py" in parsed
    assert "scripts/release_preflight.py" not in parsed


def test_missing_paths_literal_stops_with_watched_paths_unreadable(
    tmp_path: Path, capsys
):
    broken = tmp_path / "release_verified_candidate_gate.py"
    broken.write_text(
        textwrap.dedent(
            """\
            def main() -> None:
                watched = ["infra"]
                print(watched)
            """
        ),
        encoding="utf-8",
    )
    runner = FakeRunner()
    runner.set_happy_path()
    result = preflight.ReleasePreflight.check_watched_production_paths(
        runner=runner,
        candidate_sha=CANDIDATE,
        terraform_apply_run_id=APPLY_RUN_ID,
        gate_path=broken,
    )
    assert result.status == "STOP"
    assert result.data.get("reason") == "watched_paths_unreadable"

    empty = tmp_path / "empty_gate.py"
    empty.write_text(
        textwrap.dedent(
            """\
            def main() -> None:
                paths = []
            """
        ),
        encoding="utf-8",
    )
    empty_result = preflight.ReleasePreflight.check_watched_production_paths(
        runner=runner,
        candidate_sha=CANDIDATE,
        terraform_apply_run_id=APPLY_RUN_ID,
        gate_path=empty,
    )
    assert empty_result.status == "STOP"
    assert empty_result.data.get("reason") == "watched_paths_unreadable"

    code = preflight.main(
        [
            "--candidate-sha",
            CANDIDATE,
            "--staging-run-id",
            STAGING_RUN_ID,
            "--terraform-apply-run-id",
            APPLY_RUN_ID,
        ],
        runner=runner,
    )
    # Default path uses the real gate; happy path still exits 0.
    assert code == 0
    out = capsys.readouterr().out
    assert "watched_paths_unreadable" not in out
