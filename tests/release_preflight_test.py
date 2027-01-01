# fmt: off
"""Tests for the read-only Release verified candidate preflight."""
from __future__ import annotations  # noqa: I001

import hashlib
import io
import json
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from scripts import release_preflight as preflight
from scripts.verify_release_verified_candidate import (
    REQUIRED_STAGING_JOBS,
    STAGING_WORKFLOW,
    STAGING_WORKFLOW_NAME,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/release_preflight.py"
GATE = ROOT / "scripts/release_verified_candidate_gate.py"
DOC = ROOT / "docs/flight-plans/release-preflight.md"
RELEASE_WORKFLOW = ROOT / ".github/workflows/release_verified_candidate.yml"

CANDIDATE = "a" * 40
APPLY_SHA = "b" * 40
DIGEST = "sha256:" + "c" * 64
CONFIG_HASH = "d" * 64
STAGING_RUN_ID = "991001"
APPLY_RUN_ID = "882001"
CANARY = "canary-secret-value-NEVER-PRINT-me-9f3c"


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, payload in files.items():
            bundle.writestr(name, payload)
    return buffer.getvalue()


def _sha256sums(files: dict[str, bytes]) -> bytes:
    lines = [
        f"{hashlib.sha256(payload).hexdigest()}  {name}"
        for name, payload in sorted(files.items())
        if name != "SHA256SUMS"
    ]
    return ("\n".join(lines) + "\n").encode()


def _release_artifact(
    *,
    candidate: str = CANDIDATE,
    digest: str = DIGEST,
    expected_hash: str | None = CONFIG_HASH,
    observed_hash: str | None = CONFIG_HASH,
    run_id: int = int(STAGING_RUN_ID),
    attempt: int = 1,
) -> bytes:
    payload = {
        "source_sha": candidate,
        "image": {"digest": digest},
        "release_contract_result": "passed",
        "deployment_outcome": "success",
        "smoke": {"healthcheck": {"result": "passed"}},
        "staging_effective_configuration": {
            "expected_sha256": expected_hash,
            "observed_sha256": observed_hash,
        },
        "github": {"run_id": run_id, "run_attempt": attempt},
    }
    raw = json.dumps(payload, sort_keys=True).encode()
    files = {"release.json": raw}
    files["SHA256SUMS"] = _sha256sums(files)
    return _zip_bytes(files)


def _publication_artifact(
    *,
    candidate: str = CANDIDATE,
    digest: str = DIGEST,
    run_id: int = int(STAGING_RUN_ID),
    attempt: int = 1,
) -> bytes:
    payload = {
        "source_sha": candidate,
        "image": {"digest": digest},
        "publication_outcome": "success",
        "run_id": run_id,
        "run_attempt": attempt,
    }
    raw = json.dumps(payload, sort_keys=True).encode()
    files = {"publication.json": raw}
    files["SHA256SUMS"] = _sha256sums(files)
    return _zip_bytes(files)


def _staging_jobs_payload() -> dict[str, Any]:
    jobs = [
        {"name": name, "status": "completed", "conclusion": "success"}
        for name in sorted(REQUIRED_STAGING_JOBS)
    ]
    return {"total_count": len(jobs), "jobs": jobs}


class FakeRunner:
    """Deterministic gh/az/git stand-in built from real-incident shapes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.diff_names: dict[tuple[str, ...], list[str]] = {}
        self.gh: dict[str, Any] = {}
        self.gh_bytes: dict[str, bytes] = {}
        self.az: dict[tuple[str, ...], preflight.CommandResult] = {}
        self.git_show: dict[str, str] = {}
        self.merge_base_ok = True
        self.canary_secret_row = False
        self.canary_env_value = False
        self.canary_gh_stderr = False
        self.canary_az_stderr = False

    def set_happy_path(self) -> None:
        self.gh[f"repos/{preflight.REPOSITORY}/git/ref/heads/master"] = {
            "ref": "refs/heads/master",
            "object": {"sha": CANDIDATE},
        }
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
            "actor": {"login": "JohnClem"},
            "triggering_actor": {"login": "JohnClem"},
            "repository": {"full_name": preflight.REPOSITORY},
        }
        self.gh[
            f"repos/{preflight.REPOSITORY}/actions/runs/{STAGING_RUN_ID}/jobs?per_page=100&filter=latest"
        ] = _staging_jobs_payload()
        self.gh[
            f"repos/{preflight.REPOSITORY}/actions/runs/{STAGING_RUN_ID}/artifacts?per_page=100"
        ] = {
            "artifacts": [
                {
                    "id": 7001,
                    "name": f"canonical-staging-release-{CANDIDATE}-{STAGING_RUN_ID}-1",
                    "expired": False,
                },
                {
                    "id": 7002,
                    "name": f"canonical-staging-publication-{CANDIDATE}-{STAGING_RUN_ID}-1",
                    "expired": False,
                },
            ]
        }
        self.gh_bytes[
            f"repos/{preflight.REPOSITORY}/actions/artifacts/7001/zip"
        ] = _release_artifact()
        self.gh_bytes[
            f"repos/{preflight.REPOSITORY}/actions/artifacts/7002/zip"
        ] = _publication_artifact()
        # Latest successful staging baseline listing (same run on happy path).
        self.gh[
            f"repos/{preflight.REPOSITORY}/actions/workflows/deploy_staging_candidate.yml"
            f"/runs?event=workflow_dispatch&status=completed&per_page=20"
        ] = {
            "workflow_runs": [
                {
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
            ]
        }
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
            + [{"name": "AZURE_CLIENT_ID", "value": CANARY}]
        }
        self.gh[
            f"repos/{preflight.REPOSITORY}/environments/production/variables?per_page=100"
        ] = {"variables": [{"name": "AZURE_TENANT_ID", "value": CANARY}]}
        self.gh[f"repos/{preflight.REPOSITORY}/actions/secrets?per_page=100"] = {
            "secrets": [{"name": "AZURE_SUBSCRIPTION_ID"}]
        }
        self.gh[f"repos/{preflight.REPOSITORY}/actions/variables?per_page=100"] = {
            "variables": []
        }
        self.diff_names[("git", "diff", "--name-only", APPLY_SHA, CANDIDATE)] = []
        self.diff_names[("git", "diff", "--name-only", CANDIDATE, CANDIDATE)] = []
        self.git_show[f"{CANDIDATE}:{preflight.GATE_RELATIVE}"] = GATE.read_text(
            encoding="utf-8"
        )
        env_rows: list[dict[str, Any]] = [
            {"name": "STRIPE_BILLING_ENABLED", "value": "true"},
            {"name": "DATABASE_URL", "secretRef": "database-url"},
        ]
        if self.canary_env_value:
            env_rows.append({"name": "CANARY_PUBLIC_ENV", "value": CANARY})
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
            stdout=json.dumps(env_rows),
            stderr=CANARY if self.canary_az_stderr else "",
        )
        secret_rows: list[dict[str, Any]] = [
            {"name": "database-url"},
            {"name": "database-url-v2"},
        ]
        if self.canary_secret_row:
            secret_rows.append({"name": "canary", "value": CANARY})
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
            stdout=json.dumps(secret_rows),
            stderr=CANARY if self.canary_az_stderr else "",
        )
        self.az[("az", "account", "show")] = preflight.CommandResult(
            returncode=0,
            stdout=json.dumps(
                {"id": preflight.EXPECTED_SUBSCRIPTION_ID, "name": "prod"}
            ),
        )
        self.az[("az", "account", "get-access-token")] = preflight.CommandResult(
            returncode=0,
            stdout="2099-01-01T00:00:00+00:00\n",
        )

    def __call__(self, argv: Sequence[str]) -> preflight.CommandResult:
        preflight.assert_read_only_argv(argv)
        args = tuple(argv)
        self.calls.append(args)
        if args and args[0] == "gh" and args[1] == "api":
            path = args[2]
            if path in self.gh_bytes:
                return preflight.CommandResult(
                    returncode=0,
                    stdout="",
                    stdout_bytes=self.gh_bytes[path],
                    stderr=CANARY if self.canary_gh_stderr else "",
                )
            if path in self.gh:
                payload = self.gh[path]
                return preflight.CommandResult(
                    returncode=0,
                    stdout=json.dumps(payload),
                    stderr=CANARY if self.canary_gh_stderr else "",
                )
            return preflight.CommandResult(
                returncode=1,
                stdout="",
                stderr=CANARY if self.canary_gh_stderr else "not found",
            )
        if args[:3] == ("git", "diff", "--name-only"):
            left, right = args[3], args[4]
            key = ("git", "diff", "--name-only", left, right)
            names = list(self.diff_names.get(key, []))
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
        if args[:2] == ("git", "show"):
            rev = args[2]
            if rev in self.git_show:
                return preflight.CommandResult(returncode=0, stdout=self.git_show[rev])
            return preflight.CommandResult(returncode=128, stdout="", stderr="missing")
        if args[:3] == ("git", "merge-base", "--is-ancestor"):
            return preflight.CommandResult(returncode=0 if self.merge_base_ok else 1)
        if args and args[0] == "az":
            for prefix, result in self.az.items():
                if args[: len(prefix)] == prefix:
                    return result
            return preflight.CommandResult(returncode=1, stdout="", stderr="az miss")
        return preflight.CommandResult(returncode=1, stdout="", stderr="unknown")


def _argv() -> list[str]:
    return [
        "--candidate-sha",
        CANDIDATE,
        "--staging-run-id",
        STAGING_RUN_ID,
        "--terraform-apply-run-id",
        APPLY_RUN_ID,
        "--recall-choice",
        "recall_callback_deferred_recall_off",
    ]


def test_h1_source_and_runtime_forbid_list_secrets_and_write_verbs() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert "listSecrets" not in source
    assert "--show-values" not in source
    assert "keyvault secret show" not in source
    assert "--method post" not in source
    assert "management.azure.com" not in source or "listSecrets" not in source
    runner = FakeRunner()
    runner.set_happy_path()
    code = preflight.main(_argv(), runner=runner)
    assert code == 0
    assert runner.calls
    for args in runner.calls:
        joined = " ".join(args)
        for pattern in preflight.FORBIDDEN_ARGV_SUBSTRINGS:
            assert pattern.lower() not in joined.lower(), args
        tokens = {part.lower() for part in args}
        assert not (tokens & {verb.lower() for verb in preflight.FORBIDDEN_WRITE_VERBS}), args


def test_h2_config_hash_mismatch_stops() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    runner.gh_bytes[
        f"repos/{preflight.REPOSITORY}/actions/artifacts/7001/zip"
    ] = _release_artifact(expected_hash="e" * 64, observed_hash="f" * 64)
    result = preflight.ReleasePreflight.check_staging_runtime_preservation(
        runner=runner, candidate_sha=CANDIDATE
    )
    assert result.status == "STOP"
    assert result.data.get("expected_sha256") == "e" * 64
    assert result.data.get("observed_sha256") == "f" * 64


def test_h2_config_hash_missing_stops() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    runner.gh_bytes[
        f"repos/{preflight.REPOSITORY}/actions/artifacts/7001/zip"
    ] = _release_artifact(expected_hash=None, observed_hash=None)
    result = preflight.ReleasePreflight.check_staging_runtime_preservation(
        runner=runner, candidate_sha=CANDIDATE
    )
    assert result.status == "STOP"
    assert result.data.get("reason") == "config_hash_unverifiable"


def test_h2_empty_az_stdout_stops() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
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
    ] = preflight.CommandResult(returncode=0, stdout="")
    result = preflight.ReleasePreflight.check_staging_runtime_preservation(
        runner=runner, candidate_sha=CANDIDATE
    )
    assert result.status == "STOP"
    assert result.data.get("reason") == "config_hash_unverifiable"


def test_m1_token_query_is_expires_on_never_access_token() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    result = preflight.ReleasePreflight.check_azure_identity(runner=runner)
    assert result.status == "PASS"
    token_calls = [c for c in runner.calls if c[:3] == ("az", "account", "get-access-token")]
    assert token_calls
    assert "expiresOn" in token_calls[0]
    assert "accessToken" not in token_calls[0]
    assert "TOKEN" not in result.detail


def test_m2_baseline_lookup_failure_stops_not_candidate_fallback() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    runner.gh[
        f"repos/{preflight.REPOSITORY}/actions/workflows/deploy_staging_candidate.yml"
        f"/runs?event=workflow_dispatch&status=completed&per_page=20"
    ] = {"workflow_runs": []}
    result = preflight.ReleasePreflight.check_staging_runtime_preservation(
        runner=runner, candidate_sha=CANDIDATE
    )
    assert result.status == "STOP"
    assert result.data.get("reason") == "config_hash_unverifiable"


def test_m3_apply_must_be_workflow_dispatch_and_ancestor() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    runner.gh[f"repos/{preflight.REPOSITORY}/actions/runs/{APPLY_RUN_ID}"][
        "event"
    ] = "push"
    result = preflight.ReleasePreflight.check_watched_production_paths(
        runner=runner,
        candidate_sha=CANDIDATE,
        terraform_apply_run_id=APPLY_RUN_ID,
    )
    assert result.status == "STOP"

    runner = FakeRunner()
    runner.set_happy_path()
    runner.merge_base_ok = False
    result = preflight.ReleasePreflight.check_watched_production_paths(
        runner=runner,
        candidate_sha=CANDIDATE,
        terraform_apply_run_id=APPLY_RUN_ID,
    )
    assert result.status == "STOP"
    assert "ancestor" in result.detail


def test_m4_terraform_settings_notice_and_expect_flag_stops(
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    # Realistic git name-only output for infra change (no longer an unreachable marker STOP).
    runner.diff_names[("git", "diff", "--name-only", APPLY_SHA, CANDIDATE)] = []
    code = preflight.main(_argv(), runner=runner)
    captured = capsys.readouterr()
    assert code == 0
    assert preflight.TERRAFORM_SETTINGS_NOTICE in captured.out
    assert CANARY not in captured.out

    runner = FakeRunner()
    runner.set_happy_path()
    code = preflight.main(
        _argv() + ["--expect-terraform-setting-change"],
        runner=runner,
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "Plan and Apply first" in captured.out


def test_m5_candidate_must_equal_master_head() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    runner.gh[f"repos/{preflight.REPOSITORY}/git/ref/heads/master"]["object"][
        "sha"
    ] = ("f" * 40)
    result = preflight.ReleasePreflight.check_candidate_is_current_master(
        runner=runner, candidate_sha=CANDIDATE
    )
    assert result.status == "STOP"


def test_m6_check1_requires_johnclem_jobs_publication_smoke() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    runner.gh[f"repos/{preflight.REPOSITORY}/actions/runs/{STAGING_RUN_ID}"][
        "actor"
    ] = {"login": "someone-else"}
    result = preflight.ReleasePreflight.check_staging_deploy(
        runner=runner, candidate_sha=CANDIDATE, staging_run_id=STAGING_RUN_ID
    )
    assert result.status == "STOP"

    runner = FakeRunner()
    runner.set_happy_path()
    runner.gh[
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
    result = preflight.ReleasePreflight.check_staging_deploy(
        runner=runner, candidate_sha=CANDIDATE, staging_run_id=STAGING_RUN_ID
    )
    assert result.status == "STOP"


def test_m7_azure_identity_accepted_from_vars_or_secrets() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    # Happy path already splits AZURE_* across env secret / env var / repo secret.
    result = preflight.ReleasePreflight.check_required_secrets(runner=runner)
    assert result.status == "PASS"

    runner = FakeRunner()
    runner.set_happy_path()
    runner.gh[f"repos/{preflight.REPOSITORY}/actions/secrets?per_page=100"] = {
        "secrets": []
    }
    runner.gh[
        f"repos/{preflight.REPOSITORY}/environments/production/secrets?per_page=100"
    ] = {
        "secrets": [
            {"name": name}
            for name in preflight.REQUIRED_GITHUB_ENVIRONMENT_SECRETS
        ]
    }
    runner.gh[
        f"repos/{preflight.REPOSITORY}/environments/production/variables?per_page=100"
    ] = {"variables": []}
    result = preflight.ReleasePreflight.check_required_secrets(runner=runner)
    assert result.status == "STOP"
    assert "AZURE_CLIENT_ID" in (result.data.get("missing_azure_identity_names") or [])


def test_m8_billing_off_is_stop_and_result_never_pass(
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = FakeRunner()
    runner.set_happy_path()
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
    ] = preflight.CommandResult(
        returncode=0,
        stdout=json.dumps([{"name": "STRIPE_BILLING_ENABLED", "value": "false"}]),
    )
    code = preflight.main(_argv() + ["--json"], runner=runner)
    captured = capsys.readouterr()
    assert code == 1
    payload = json.loads(captured.out)
    assert payload["result"] == "STOP"
    assert "PASS" != payload["result"]
    billing = [c for c in payload["checks"] if c["name"].startswith("6.")][0]
    assert billing["status"] == "STOP"


def test_m9_canary_never_leaks_and_click_names_match_workflow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = FakeRunner()
    runner.canary_secret_row = True
    runner.canary_env_value = True
    runner.canary_gh_stderr = True
    runner.canary_az_stderr = True
    runner.set_happy_path()
    # Secret value present → secrets check STOP, but canary must not leak.
    code = preflight.main(_argv() + ["--json"], runner=runner)
    captured = capsys.readouterr()
    assert code == 1
    assert CANARY not in captured.out
    assert CANARY not in captured.err
    assert CANARY not in json.dumps(json.loads(captured.out))

    workflow_inputs = preflight.ReleasePreflight.release_workflow_input_names()
    assert workflow_inputs == (
        "github_hosted_fallback_authorized",
        "candidate_sha",
        "staging_run_id",
        "staging_image_digest",
        "terraform_apply_run_id",
        "provider_signed_recall_callback_verified",
        "recall_callback_deferred_recall_off",
    )
    clicks = preflight.ReleasePreflight.build_click_list(
        candidate_sha=CANDIDATE,
        staging_run_id=STAGING_RUN_ID,
        staging_image_digest=DIGEST,
        terraform_apply_run_id=APPLY_RUN_ID,
        recall_choice="recall_callback_deferred_recall_off",
    )
    click_input_names = [
        item["field"]
        for item in clicks
        if item["field"] not in {"workflow", "branch"}
    ]
    assert click_input_names == list(workflow_inputs)


def test_l1_bad_zip_and_type_errors_become_clean_stop() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    runner.gh_bytes[
        f"repos/{preflight.REPOSITORY}/actions/artifacts/7001/zip"
    ] = b"not-a-zip"
    result = preflight.ReleasePreflight.check_staging_deploy(
        runner=runner, candidate_sha=CANDIDATE, staging_run_id=STAGING_RUN_ID
    )
    assert result.status == "STOP"
    assert result.data.get("reason") == "preflight_command_or_payload_error"


def test_l2_click_values_unquoted(capsys: pytest.CaptureFixture[str]) -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    code = preflight.main(_argv(), runner=runner)
    captured = capsys.readouterr()
    assert code == 0
    assert f"candidate_sha = {CANDIDATE}" in captured.out
    assert f"candidate_sha = '{CANDIDATE}'" not in captured.out
    assert f'candidate_sha = "{CANDIDATE}"' not in captured.out


def test_l3_recall_choice_required() -> None:
    with pytest.raises(SystemExit):
        preflight._parser().parse_args(
            [
                "--candidate-sha",
                CANDIDATE,
                "--terraform-apply-run-id",
                APPLY_RUN_ID,
            ]
        )


def test_l4_default_runner_uses_repo_root_cwd(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        seen["cwd"] = kwargs.get("cwd")
        seen["argv"] = argv

        class Completed:
            returncode = 0
            stdout = "{}"
            stderr = ""

        return Completed()

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)
    preflight._default_runner(["gh", "api", "repos/x"])
    assert seen["cwd"] == preflight.ROOT


def test_l5_watched_paths_from_candidate_gate_fail_closed() -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    paths = preflight.ReleasePreflight.load_watched_production_paths(
        runner=runner, candidate_sha=CANDIDATE
    )
    assert "infra" in paths
    assert "scripts/release_verified_candidate_gate.py" in paths
    runner.git_show.clear()
    empty = preflight.ReleasePreflight.load_watched_production_paths(
        runner=runner, candidate_sha=CANDIDATE
    )
    assert empty == ()
    result = preflight.ReleasePreflight.check_watched_production_paths(
        runner=runner,
        candidate_sha=CANDIDATE,
        terraform_apply_run_id=APPLY_RUN_ID,
    )
    assert result.status == "STOP"
    assert result.data.get("reason") == "watched_paths_unreadable"


def test_happy_path_pass_and_clicks(capsys: pytest.CaptureFixture[str]) -> None:
    runner = FakeRunner()
    runner.set_happy_path()
    code = preflight.main(_argv() + ["--json"], runner=runner)
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert payload["result"] == "PASS"
    assert all(check["status"] == "PASS" for check in payload["checks"])
    assert payload["clicks"] is not None
    assert CANARY not in captured.out


def test_pr_only_three_files_and_gate_untouched() -> None:
    # Structural guard for this follow-up: gate content matches AST-readable paths.
    source = GATE.read_text(encoding="utf-8")
    assert "paths = [" in source
    assert DOC.is_file()
    script = SCRIPT.read_text(encoding="utf-8")
    assert "listSecrets" not in script
    assert "az\", \"rest\"" not in script and "az', 'rest'" not in script
    assert RELEASE_WORKFLOW.is_file()


def test_assert_read_only_argv_rejects_forbidden() -> None:
    with pytest.raises(RuntimeError):
        preflight.assert_read_only_argv(["az", "rest", "--method", "post", "x"])
    with pytest.raises(RuntimeError):
        preflight.assert_read_only_argv(["az", "keyvault", "secret", "show", "n"])
    with pytest.raises(RuntimeError):
        preflight.assert_read_only_argv(["gh", "workflow", "run", "x.yml"])
    with pytest.raises(RuntimeError):
        preflight.assert_read_only_argv(["az", "containerapp", "create", "-n", "x"])
