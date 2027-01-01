#!/usr/bin/env python3
"""Read-only Release verified candidate preflight: PASS/STOP checks and John's click list.

Never dispatches workflows, writes secrets, mutates cloud/billing APIs, or prints secrets/raw az stderr.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from scripts.verify_release_verified_candidate import (
    DIGEST,
    REPOSITORY,
    RUN_ID,
    SHA,
    STAGING_WORKFLOW,
    STAGING_WORKFLOW_NAME,
    verify_release_and_publication,
    verify_staging_run,
)

ROOT = Path(__file__).resolve().parents[1]
GATE_RELATIVE = "scripts/release_verified_candidate_gate.py"
RELEASE_WORKFLOW_PATH = (
    ROOT / ".github" / "workflows" / "release_verified_candidate.yml"
)

EXPECTED_SUBSCRIPTION_ID = "bab2a709-1fcb-4c87-a9fc-802f7477ec13"
PRODUCTION_RESOURCE_GROUP = "cosmaneura-prod"
PRODUCTION_MIGRATION_JOB = "cosmaneura-prod-migrate"
STAGING_RESOURCE_GROUP = "cosmaneura-staging"
STAGING_APP = "cosmaneura-staging-app"
RELEASE_WORKFLOW_NAME = "Release verified candidate"
RELEASE_WORKFLOW_BRANCH = "master"
ARM_ORIGIN = "https://management.azure.com"

STAGING_RUNTIME_PATHS = (
    ".env.staging.backend",
    ".env.staging.frontend",
    "infra-staging/deploy.sh",
    "scripts/staging_runtime_configuration.py",
    "scripts/staging_release_contract.py",
)

TERRAFORM_SETTINGS_NOTICE = (
    "Stripe price ids and other Terraform-delivered settings reach production "
    "only via Terraform Plan/Apply, never via Release."
)

REQUIRED_GITHUB_ENVIRONMENT_SECRETS = (
    "OP_PRODUCTION_SERVICE_ACCOUNT_TOKEN",
    "CONTAINER_REGISTRY_PASSWORD",
    "RECALL_WEBHOOK_SECRET",
)

AZURE_IDENTITY_NAMES = (
    "AZURE_CLIENT_ID",
    "AZURE_TENANT_ID",
    "AZURE_SUBSCRIPTION_ID",
)

REQUIRED_MIGRATION_SECRET_NAMES = ("database-url",)

FORBIDDEN_ARGV_SUBSTRINGS = (
    "".join(("list", "Secrets")),
    "".join(("--show", "-values")),
    " ".join(("secret", "show")),
    " ".join(("keyvault", "secret", "show")),
    " ".join(("workflow", "run")),
    " ".join(("run", "rerun")),
    " ".join(("--method", "post")),
    " ".join(("--method", "put")),
    " ".join(("--method", "patch")),
    " ".join(("--method", "delete")),
)
FORBIDDEN_WRITE_VERBS = frozenset(
    {
        "".join(("cre", "ate")),
        "".join(("se", "t")),
        "".join(("up", "date")),
        "".join(("dele", "te")),
        "".join(("app", "ly")),
    }
)

CommandRunner = Callable[[Sequence[str]], "CommandResult"]


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    stdout_bytes: bytes | None = None


@dataclass
class CheckResult:
    name: str
    status: str  # PASS | STOP
    detail: str
    fix: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def stopped(self) -> bool:
        return self.status != "PASS"


SAFE_EXC = (
    RuntimeError,
    ValueError,
    TypeError,
    AttributeError,
    json.JSONDecodeError,
    zipfile.BadZipFile,
    OSError,
    KeyError,
)


def _pass(name: str, detail: str, data: dict[str, Any] | None = None) -> CheckResult:
    return CheckResult(name=name, status="PASS", detail=detail, data=data or {})


def _stop(
    name: str,
    detail: str,
    fix: str = "",
    data: dict[str, Any] | None = None,
) -> CheckResult:
    return CheckResult(
        name=name, status="STOP", detail=detail, fix=fix, data=data or {}
    )


def _stop_exc(
    name: str,
    detail: str,
    fix: str,
    *,
    reason: str = "preflight_command_or_payload_error",
    error: str | None = None,
    **extra: Any,
) -> CheckResult:
    data: dict[str, Any] = {"reason": reason, **extra}
    if error:
        data["error"] = error
    return _stop(name, detail, fix, data)


def assert_read_only_argv(argv: Sequence[str]) -> None:
    """Refuse write/secret-value verbs before any subprocess is invoked."""
    joined = " ".join(str(part) for part in argv)
    lowered = joined.lower()
    for pattern in FORBIDDEN_ARGV_SUBSTRINGS:
        if pattern.lower() in lowered:
            raise RuntimeError(f"refusing non-read-only argv containing {pattern!r}")
    tokens = {str(part).lower() for part in argv}
    if tokens & {verb.lower() for verb in FORBIDDEN_WRITE_VERBS}:
        raise RuntimeError("refusing non-read-only argv with write verb")


def _default_runner(argv: Sequence[str]) -> CommandResult:
    assert_read_only_argv(argv)
    binary = (
        len(argv) >= 3
        and argv[0] == "gh"
        and argv[1] == "api"
        and str(argv[2]).endswith("/zip")
    )
    completed = subprocess.run(
        list(argv),
        check=False,
        capture_output=True,
        text=not binary,
        cwd=ROOT,
    )
    if binary:
        raw = completed.stdout or b""
        stdout_bytes = bytes(raw) if isinstance(raw, (bytes, bytearray)) else None
        return CommandResult(
            returncode=completed.returncode,
            stdout="",
            stderr="",
            stdout_bytes=stdout_bytes,
        )
    return CommandResult(
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr="",
    )


class ReleasePreflight:
    """Read-only Release verified candidate preflight checks."""

    @staticmethod
    def run(runner: CommandRunner, argv: Sequence[str]) -> CommandResult:
        assert_read_only_argv(argv)
        try:
            return runner(argv)
        except OSError as exc:
            raise RuntimeError(f"command unavailable: {argv[0]}") from exc

    @staticmethod
    def require_sha(value: str | None, *, label: str) -> str:
        text = (value or "").strip().lower()
        if not SHA.fullmatch(text):
            raise ValueError(f"{label} must be a 40-char lowercase hex SHA")
        return text

    @staticmethod
    def require_run_id(value: str | None, *, label: str) -> str | None:
        if value is None or value == "":
            return None
        text = str(value).strip()
        if not RUN_ID.fullmatch(text):
            raise ValueError(f"{label} must be a positive integer run id")
        return text

    @staticmethod
    def gh_api_json(runner: CommandRunner, path: str) -> Any:
        result = ReleasePreflight.run(runner, ["gh", "api", path])
        if result.returncode != 0:
            raise RuntimeError(f"gh api {path} failed")
        try:
            return json.loads(result.stdout or "")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gh api {path} returned invalid JSON") from exc

    @staticmethod
    def download_artifact_files(
        runner: CommandRunner, artifact_id: int
    ) -> dict[str, bytes]:
        result = ReleasePreflight.run(
            runner,
            ["gh", "api", f"repos/{REPOSITORY}/actions/artifacts/{artifact_id}/zip"],
        )
        if result.returncode != 0 or not result.stdout_bytes:
            raise RuntimeError(f"artifact {artifact_id} download failed")
        try:
            with zipfile.ZipFile(io.BytesIO(result.stdout_bytes)) as bundle:
                files: dict[str, bytes] = {}
                for entry in bundle.infolist():
                    if entry.is_dir():
                        continue
                    if entry.filename in files:
                        raise RuntimeError("malformed artifact zip")
                    files[entry.filename] = bundle.read(entry)
                return files
        except zipfile.BadZipFile as exc:
            raise RuntimeError("artifact zip unreadable") from exc

    @staticmethod
    def git_diff_names(
        runner: CommandRunner,
        left: str,
        right: str,
        paths: Sequence[str],
    ) -> list[str]:
        result = ReleasePreflight.run(
            runner,
            ["git", "diff", "--name-only", left, right, "--", *paths],
        )
        if result.returncode not in (0, 1):
            raise RuntimeError("git diff --name-only failed")
        return [line for line in (result.stdout or "").splitlines() if line.strip()]

    @staticmethod
    def git_show(runner: CommandRunner, revision_path: str) -> str:
        result = ReleasePreflight.run(runner, ["git", "show", revision_path])
        if result.returncode != 0:
            raise RuntimeError(f"git show {revision_path} failed")
        return result.stdout or ""

    @staticmethod
    def parse_watched_paths_from_gate_source(source: str) -> tuple[str, ...]:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, TypeError):
            return ()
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
                value = stmt.value
                if not isinstance(value, (ast.List, ast.Tuple)):
                    return ()
                paths: list[str] = []
                for element in value.elts:
                    if isinstance(element, ast.Constant) and isinstance(
                        element.value, str
                    ):
                        paths.append(element.value)
                    else:
                        return ()
                return tuple(paths)
        return ()

    @staticmethod
    def load_watched_production_paths(
        *,
        runner: CommandRunner,
        candidate_sha: str,
    ) -> tuple[str, ...]:
        """Read watched paths from the candidate's gate file (fail-closed)."""
        try:
            source = ReleasePreflight.git_show(
                runner, f"{candidate_sha}:{GATE_RELATIVE}"
            )
        except RuntimeError:
            return ()
        return ReleasePreflight.parse_watched_paths_from_gate_source(source)

    @staticmethod
    def release_workflow_input_names() -> tuple[str, ...]:
        text = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8")
        start = text.find("    inputs:")
        if start < 0:
            return ()
        tail = text[start:]
        stop = tail.find("\nconcurrency:")
        section = tail if stop < 0 else tail[:stop]
        return tuple(re.findall(r"^      ([a-z_]+):", section, re.MULTILINE))

    @staticmethod
    def check_candidate_is_current_master(
        *,
        runner: CommandRunner,
        candidate_sha: str,
    ) -> CheckResult:
        name = "0. Candidate equals origin/master HEAD"
        try:
            ref = ReleasePreflight.gh_api_json(
                runner, f"repos/{REPOSITORY}/git/ref/heads/master"
            )
            head = str(((ref.get("object") or {}).get("sha") or "")).lower()
            if not SHA.fullmatch(head):
                return _stop(
                    name,
                    "origin/master HEAD unreadable.",
                    "Confirm gh read access to refs/heads/master.",
                    {"reason": "master_head_unreadable"},
                )
            if head != candidate_sha:
                return _stop(
                    name,
                    f"candidate_sha {candidate_sha} != origin/master HEAD {head}.",
                    "Release only the current master tip.",
                    {"master_head": head, "candidate_sha": candidate_sha},
                )
            return _pass(
                name,
                f"candidate_sha matches origin/master HEAD {head}.",
                {"master_head": head},
            )
        except (RuntimeError, TypeError, AttributeError, json.JSONDecodeError) as exc:
            return _stop_exc(
                name,
                "Could not verify candidate against origin/master HEAD.",
                "Confirm read-only gh access to the master tip.",
                error=type(exc).__name__,
            )

    @staticmethod
    def _artifact_config_hashes(
        files: Mapping[str, bytes],
    ) -> tuple[str | None, str | None]:
        if "release.json" not in files:
            return None, None
        try:
            payload = json.loads(files["release.json"])
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
            return None, None
        if not isinstance(payload, dict):
            return None, None
        staging_cfg = payload.get("staging_effective_configuration")
        if not isinstance(staging_cfg, dict):
            return None, None
        expected = staging_cfg.get("expected_sha256")
        observed = staging_cfg.get("observed_sha256")
        expected_s = expected if isinstance(expected, str) and expected else None
        observed_s = observed if isinstance(observed, str) and observed else None
        return expected_s, observed_s

    @staticmethod
    def check_staging_deploy(
        *,
        runner: CommandRunner,
        candidate_sha: str,
        staging_run_id: str | None,
    ) -> CheckResult:
        name = "1. Staging deploy for candidate SHA"
        try:
            if staging_run_id is None:
                listing = ReleasePreflight.gh_api_json(
                    runner,
                    f"repos/{REPOSITORY}/actions/workflows/deploy_staging_candidate.yml"
                    f"/runs?head_sha={candidate_sha}&event=workflow_dispatch&per_page=20",
                )
                runs = [
                    item
                    for item in listing.get("workflow_runs", [])
                    if item.get("name") == STAGING_WORKFLOW_NAME
                    and item.get("path") == STAGING_WORKFLOW
                    and item.get("conclusion") == "success"
                    and item.get("status") == "completed"
                    and item.get("head_sha") == candidate_sha
                    and item.get("head_branch") == "master"
                ]
                if not runs:
                    return _stop(
                        name,
                        f"No successful Deploy Staging Candidate for {candidate_sha}.",
                        "Dispatch on master and wait for success before Release.",
                    )
                run_id = str(
                    sorted(runs, key=lambda item: int(item["id"]), reverse=True)[0][
                        "id"
                    ]
                )
            else:
                run_id = staging_run_id

            run = ReleasePreflight.gh_api_json(
                runner, f"repos/{REPOSITORY}/actions/runs/{run_id}"
            )
            if (
                run.get("head_sha") != candidate_sha
                or run.get("event") != "workflow_dispatch"
                or run.get("head_branch") != "master"
                or run.get("conclusion") != "success"
                or run.get("status") != "completed"
            ):
                return _stop(
                    name,
                    f"Staging run {run_id} not successful dispatch for {candidate_sha}.",
                    "Pass --staging-run-id whose head_sha equals --candidate-sha.",
                    {"staging_run_id": run_id},
                )
            jobs = ReleasePreflight.gh_api_json(
                runner,
                f"repos/{REPOSITORY}/actions/runs/{run_id}/jobs?per_page=100&filter=latest",
            )
            artifacts = ReleasePreflight.gh_api_json(
                runner,
                f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100",
            )
            attempt = run.get("run_attempt")
            release_name = (
                f"canonical-staging-release-{candidate_sha}-{run['id']}-{attempt}"
            )
            publication_name = (
                f"canonical-staging-publication-{candidate_sha}-{run['id']}-{attempt}"
            )
            release_matches = [
                item
                for item in artifacts.get("artifacts", [])
                if item.get("name") == release_name and item.get("expired") is False
            ]
            publication_matches = [
                item
                for item in artifacts.get("artifacts", [])
                if item.get("name") == publication_name and item.get("expired") is False
            ]
            if len(release_matches) != 1 or len(publication_matches) != 1:
                return _stop(
                    name,
                    "Staging publication/release artifacts missing or ambiguous.",
                    "Re-run Deploy Staging Candidate for both canonical artifacts.",
                    {"staging_run_id": run_id},
                )
            release_files = ReleasePreflight.download_artifact_files(
                runner, int(release_matches[0]["id"])
            )
            publication_files = ReleasePreflight.download_artifact_files(
                runner, int(publication_matches[0]["id"])
            )
            digest = (
                (
                    (json.loads(release_files["release.json"]).get("image") or {}).get(
                        "digest"
                    )
                )
                if "release.json" in release_files
                else None
            )
            if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
                return _stop(
                    name,
                    "Staging release artifact lacks valid image digest.",
                    "Re-run staging deploy; confirm release.json image.digest.",
                )

            # Reuse verify_release_verified_candidate admission (no edits here).
            verify_staging_run(
                run,
                artifacts,
                jobs,
                candidate_sha,
                digest,
                release_files=release_files,
                publication_files=publication_files,
            )
            verify_release_and_publication(
                release_files=release_files,
                publication_files=publication_files,
                candidate_sha=candidate_sha,
                digest=digest,
                run_id=int(run["id"]),
                attempt=int(attempt),
            )
            expected_hash, observed_hash = ReleasePreflight._artifact_config_hashes(
                release_files
            )
            src = (
                json.loads(release_files["release.json"]).get("source_sha")
                if "release.json" in release_files
                else None
            )
            return _pass(
                name,
                f"Staging run {run_id} OK for {candidate_sha}; digest {digest}.",
                {
                    "staging_run_id": str(run_id),
                    "staging_image_digest": digest,
                    "staging_effective_configuration_expected_sha256": expected_hash,
                    "staging_effective_configuration_observed_sha256": observed_hash,
                    "staging_head_sha": run.get("head_sha"),
                    "staging_source_sha": src,
                },
            )
        except ValueError as exc:
            return _stop(
                name,
                f"Staging verifier refused admission: {exc}.",
                "Fix JohnClem actors, required jobs, artifacts, smoke.",
            )
        except SAFE_EXC as exc:
            return _stop_exc(
                name,
                "Could not verify staging deploy.",
                "Use a successful staging run and readable release artifacts.",
                error=type(exc).__name__,
            )

    @staticmethod
    def latest_successful_staging_baseline(
        *,
        runner: CommandRunner,
    ) -> tuple[str, str | None, str | None]:
        """Return (source_sha, expected_hash, observed_hash) for staging as it runs now."""
        listing = ReleasePreflight.gh_api_json(
            runner,
            f"repos/{REPOSITORY}/actions/workflows/deploy_staging_candidate.yml"
            f"/runs?event=workflow_dispatch&status=completed&per_page=20",
        )
        runs = [
            item
            for item in listing.get("workflow_runs", [])
            if item.get("name") == STAGING_WORKFLOW_NAME
            and item.get("path") == STAGING_WORKFLOW
            and item.get("conclusion") == "success"
            and item.get("head_branch") == "master"
            and isinstance(item.get("id"), int)
        ]
        if not runs:
            raise RuntimeError("no successful staging deploy found")
        latest = sorted(runs, key=lambda item: int(item["id"]), reverse=True)[0]
        run_id = int(latest["id"])
        attempt = latest.get("run_attempt") or 1
        head_sha = str(latest.get("head_sha") or "")
        artifacts = ReleasePreflight.gh_api_json(
            runner,
            f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100",
        )
        release_name = f"canonical-staging-release-{head_sha}-{run_id}-{attempt}"
        matches = [
            item
            for item in artifacts.get("artifacts", [])
            if item.get("name") == release_name and item.get("expired") is False
        ]
        if len(matches) != 1:
            matches = [
                item
                for item in artifacts.get("artifacts", [])
                if isinstance(item.get("name"), str)
                and str(item["name"]).startswith("canonical-staging-release-")
                and item.get("expired") is False
            ]
        if len(matches) != 1:
            raise RuntimeError("latest staging release artifact missing")
        files = ReleasePreflight.download_artifact_files(runner, int(matches[0]["id"]))
        payload = json.loads(files["release.json"])
        source_sha = str(payload.get("source_sha") or head_sha)
        if not SHA.fullmatch(source_sha):
            raise RuntimeError("latest staging source_sha invalid")
        expected_hash, observed_hash = ReleasePreflight._artifact_config_hashes(files)
        return source_sha, expected_hash, observed_hash

    @staticmethod
    def check_staging_runtime_preservation(
        *,
        runner: CommandRunner,
        candidate_sha: str,
    ) -> CheckResult:
        name = "2. Staging config hash / preserved runtime"
        try:
            baseline_sha, expected_hash, observed_hash = (
                ReleasePreflight.latest_successful_staging_baseline(runner=runner)
            )
        except SAFE_EXC:
            return _stop(
                name,
                "Staging baseline/config fingerprint unverifiable.",
                "Latest successful staging deploy must record expected/observed hashes.",
                {"reason": "config_hash_unverifiable"},
            )

        try:
            changed = ReleasePreflight.git_diff_names(
                runner, baseline_sha, candidate_sha, STAGING_RUNTIME_PATHS
            )
            if changed:
                return _stop(
                    name,
                    "Preserved staging runtime paths changed: "
                    + ", ".join(changed)
                    + ".",
                    "Use the staging configuration-change path, then re-deploy.",
                    {"changed_paths": changed, "baseline_sha": baseline_sha},
                )

            show = ReleasePreflight.run(
                runner,
                [
                    "az",
                    "containerapp",
                    "show",
                    "-n",
                    STAGING_APP,
                    "-g",
                    STAGING_RESOURCE_GROUP,
                    "--query",
                    "properties.template.containers[0].env",
                    "-o",
                    "json",
                ],
            )
            unver = {"reason": "config_hash_unverifiable"}
            if show.returncode != 0 or not (show.stdout or "").strip():
                return _stop(
                    name,
                    "Config hash unverifiable (az show failed or empty stdout).",
                    "az containerapp show must return public env JSON.",
                    unver,
                )
            try:
                env_rows = json.loads(show.stdout)
            except (json.JSONDecodeError, TypeError):
                return _stop(
                    name,
                    "Config hash unverifiable (az stdout not JSON).",
                    "Repair az output and retry.",
                    unver,
                )
            if not isinstance(env_rows, list):
                return _stop(
                    name,
                    "Config hash unverifiable (unexpected env shape).",
                    "Confirm --query returns the container env array.",
                    unver,
                )
            if not expected_hash or not observed_hash:
                return _stop(
                    name,
                    "Config hash unverifiable (missing recorded fingerprint).",
                    "Staging deploy must record expected_sha256 and observed_sha256.",
                    {
                        **unver,
                        "expected_sha256": expected_hash,
                        "observed_sha256": observed_hash,
                        "baseline_sha": baseline_sha,
                    },
                )
            if expected_hash != observed_hash:
                return _stop(
                    name,
                    f"Config hash mismatch (expected {expected_hash}, observed {observed_hash}).",
                    "Re-run staging deploy until fingerprints match.",
                    {
                        "expected_sha256": expected_hash,
                        "observed_sha256": observed_hash,
                        "baseline_sha": baseline_sha,
                    },
                )
            return _pass(
                name,
                f"Fingerprint {expected_hash} matches; runtime paths unchanged vs {baseline_sha}.",
                {
                    "expected_sha256": expected_hash,
                    "observed_sha256": observed_hash,
                    "baseline_sha": baseline_sha,
                    "public_env_count": len(env_rows),
                },
            )
        except SAFE_EXC:
            return _stop(
                name,
                "Staging config hash unverifiable.",
                "Fix git/az access and staging release.json fingerprints.",
                {"reason": "config_hash_unverifiable"},
            )

    @staticmethod
    def check_watched_production_paths(
        *,
        runner: CommandRunner,
        candidate_sha: str,
        terraform_apply_run_id: str,
        expect_terraform_setting_change: bool = False,
    ) -> CheckResult:
        name = "3. Watched production paths / Terraform-delivered settings"
        try:
            if expect_terraform_setting_change:
                return _stop(
                    name,
                    "Plan and Apply first",
                    "Plan and Apply first",
                    {"reason": "expect_terraform_setting_change"},
                )

            watched_paths = ReleasePreflight.load_watched_production_paths(
                runner=runner, candidate_sha=candidate_sha
            )
            if not watched_paths:
                return _stop(
                    name,
                    f"Watched paths unreadable from {candidate_sha}:{GATE_RELATIVE}.",
                    "git show must expose paths = [...] in gate main().",
                    {"reason": "watched_paths_unreadable"},
                )

            apply_run = ReleasePreflight.gh_api_json(
                runner, f"repos/{REPOSITORY}/actions/runs/{terraform_apply_run_id}"
            )
            if (
                apply_run.get("name") != "Terraform Apply"
                or apply_run.get("path") != ".github/workflows/infra_apply_local.yml"
                or apply_run.get("conclusion") != "success"
                or apply_run.get("head_branch") != "master"
                or apply_run.get("event") != "workflow_dispatch"
                or apply_run.get("status") != "completed"
            ):
                return _stop(
                    name,
                    f"Run {terraform_apply_run_id} is not successful workflow_dispatch Apply on master.",
                    "Supply --terraform-apply-run-id of a successful master Apply.",
                )
            apply_sha = str(apply_run.get("head_sha") or "")
            if not SHA.fullmatch(apply_sha):
                return _stop(
                    name,
                    "Terraform Apply run lacks valid head SHA.",
                    "Re-run Terraform Apply on master.",
                )

            ancestor = ReleasePreflight.run(
                runner,
                ["git", "merge-base", "--is-ancestor", apply_sha, candidate_sha],
            )
            if ancestor.returncode != 0:
                return _stop(
                    name,
                    f"Apply commit {apply_sha} not ancestor of candidate {candidate_sha}.",
                    "Terraform Plan and Apply needed first",
                    {
                        "terraform_apply_run_id": terraform_apply_run_id,
                        "apply_sha": apply_sha,
                    },
                )
            changed = ReleasePreflight.git_diff_names(
                runner, apply_sha, candidate_sha, watched_paths
            )
            if changed:
                return _stop(
                    name,
                    f"Watched paths changed after Apply {terraform_apply_run_id}: "
                    + ", ".join(changed)
                    + ".",
                    "Terraform Plan and Apply needed first",
                    {
                        "terraform_apply_run_id": terraform_apply_run_id,
                        "apply_sha": apply_sha,
                        "changed_paths": changed,
                    },
                )
            return _pass(
                name,
                f"No watched-path drift since Apply {terraform_apply_run_id} ({apply_sha}). "
                + TERRAFORM_SETTINGS_NOTICE,
                {
                    "terraform_apply_run_id": terraform_apply_run_id,
                    "apply_sha": apply_sha,
                    "terraform_settings_notice": TERRAFORM_SETTINGS_NOTICE,
                },
            )
        except SAFE_EXC as exc:
            return _stop_exc(
                name,
                "Watched-path check failed.",
                "Terraform Plan and Apply needed first",
                error=type(exc).__name__,
            )

    @staticmethod
    def _names_from_listing(payload: Any, *, key: str) -> set[str]:
        if not isinstance(payload, dict):
            return set()
        rows = payload.get(key) or payload.get("variables") or []
        if not isinstance(rows, list):
            return set()
        names: set[str] = set()
        for item in rows:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if isinstance(name, str):
                names.add(name)
        return names

    @staticmethod
    def check_required_secrets(*, runner: CommandRunner) -> CheckResult:
        name = "4. Required secrets present (names only)"
        try:
            env_secrets = ReleasePreflight._names_from_listing(
                ReleasePreflight.gh_api_json(
                    runner,
                    f"repos/{REPOSITORY}/environments/production/secrets?per_page=100",
                ),
                key="secrets",
            )
            env_vars = ReleasePreflight._names_from_listing(
                ReleasePreflight.gh_api_json(
                    runner,
                    f"repos/{REPOSITORY}/environments/production/variables?per_page=100",
                ),
                key="variables",
            )
            repo_secrets = ReleasePreflight._names_from_listing(
                ReleasePreflight.gh_api_json(
                    runner,
                    f"repos/{REPOSITORY}/actions/secrets?per_page=100",
                ),
                key="secrets",
            )
            repo_vars = ReleasePreflight._names_from_listing(
                ReleasePreflight.gh_api_json(
                    runner,
                    f"repos/{REPOSITORY}/actions/variables?per_page=100",
                ),
                key="variables",
            )

            missing_github = [
                secret
                for secret in REQUIRED_GITHUB_ENVIRONMENT_SECRETS
                if secret not in env_secrets
            ]
            missing_azure = [
                secret
                for secret in AZURE_IDENTITY_NAMES
                if secret not in env_secrets | env_vars | repo_secrets | repo_vars
            ]

            secret_list = ReleasePreflight.run(
                runner,
                [
                    "az",
                    "containerapp",
                    "job",
                    "secret",
                    "list",
                    "-n",
                    PRODUCTION_MIGRATION_JOB,
                    "-g",
                    PRODUCTION_RESOURCE_GROUP,
                    "-o",
                    "json",
                ],
            )
            if secret_list.returncode != 0:
                return _stop(
                    name,
                    "Could not list migration job secret names (read-only).",
                    "az secret list on cosmaneura-prod-migrate must succeed without values.",
                    {
                        "missing_github_secrets": missing_github,
                        "missing_azure_identity_names": missing_azure,
                    },
                )
            rows = json.loads(secret_list.stdout or "[]")
            if not isinstance(rows, list):
                raise TypeError("secret list must be an array")
            job_names: set[str] = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                row_name = row.get("name")
                if isinstance(row_name, str):
                    job_names.add(row_name)
            for row in rows:
                if isinstance(row, dict) and row.get("value"):
                    return _stop(
                        name,
                        "Secret list included values; refusing to risk printing them.",
                        "Re-run secret listing without value projection.",
                    )
            missing_job = [
                secret
                for secret in REQUIRED_MIGRATION_SECRET_NAMES
                if secret not in job_names
            ]
            if missing_github or missing_azure or missing_job:
                parts = []
                if missing_github:
                    parts.append(
                        "GitHub environment secrets missing: "
                        + ", ".join(missing_github)
                    )
                if missing_azure:
                    parts.append(
                        "Azure identity names missing from env/repo vars|secrets: "
                        + ", ".join(missing_azure)
                    )
                if missing_job:
                    parts.append(
                        "migration job secret names missing: " + ", ".join(missing_job)
                    )
                return _stop(
                    name,
                    "; ".join(parts) + ".",
                    "Add missing names (values never pasted). Azure identity: vars or secrets.",
                    {
                        "missing_github_secrets": missing_github,
                        "missing_azure_identity_names": missing_azure,
                        "missing_migration_secret_names": missing_job,
                    },
                )
            return _pass(
                name,
                "Required GitHub/Azure identity names and migration secret names present.",
            )
        except SAFE_EXC:
            return _stop_exc(
                name,
                "Secret name presence check failed.",
                "Fix gh/az read access to name listings.",
            )

    @staticmethod
    def check_azure_identity(*, runner: CommandRunner) -> CheckResult:
        name = "5. Azure identity for database-secret reconcile"
        try:
            account = ReleasePreflight.run(
                runner, ["az", "account", "show", "-o", "json"]
            )
            if account.returncode != 0:
                return _stop(
                    name,
                    "az account show failed.",
                    "Run az login so account show succeeds.",
                )
            try:
                payload = json.loads(account.stdout or "{}")
            except json.JSONDecodeError:
                return _stop(
                    name,
                    "az account show returned unreadable JSON.",
                    "Repair Azure CLI account context.",
                )
            if not isinstance(payload, dict):
                raise TypeError("account show payload")
            subscription = str(payload.get("id") or "")
            if subscription != EXPECTED_SUBSCRIPTION_ID:
                return _stop(
                    name,
                    f"Subscription {subscription!r} != expected {EXPECTED_SUBSCRIPTION_ID}.",
                    f"az account set --subscription {EXPECTED_SUBSCRIPTION_ID} and retry.",
                    {"observed_subscription": subscription},
                )
            token = ReleasePreflight.run(
                runner,
                [
                    "az",
                    "account",
                    "get-access-token",
                    "--resource",
                    f"{ARM_ORIGIN}/",
                    "--query",
                    "expiresOn",
                    "--output",
                    "tsv",
                ],
            )
            if token.returncode != 0 or not (token.stdout or "").strip():
                return _stop(
                    name,
                    "az get-access-token failed for ARM reconcile probe.",
                    "Restore credentials (do not paste tokens) and retry.",
                )
            expires_on = (token.stdout or "").strip()
            return _pass(
                name,
                f"Azure ready; expiresOn={expires_on} (token value not read).",
                {"expiresOn": expires_on},
            )
        except SAFE_EXC:
            return _stop_exc(
                name,
                "Azure identity check failed.",
                "Repair az login / subscription context.",
            )

    @staticmethod
    def check_staging_billing(*, runner: CommandRunner) -> CheckResult:
        name = "6. Staging Stripe billing flag"
        try:
            show = ReleasePreflight.run(
                runner,
                [
                    "az",
                    "containerapp",
                    "show",
                    "-n",
                    STAGING_APP,
                    "-g",
                    STAGING_RESOURCE_GROUP,
                    "--query",
                    "properties.template.containers[0].env",
                    "-o",
                    "json",
                ],
            )
            if show.returncode != 0 or not (show.stdout or "").strip():
                return _stop(
                    name,
                    "Could not read staging public env for STRIPE_BILLING_ENABLED.",
                    "Confirm az can show cosmaneura-staging-app env.",
                )
            rows = json.loads(show.stdout)
            if not isinstance(rows, list):
                raise TypeError("env rows")
            public = {
                row["name"]: row.get("value")
                for row in rows
                if isinstance(row, dict)
                and isinstance(row.get("name"), str)
                and "secretRef" not in row
            }
            flag = public.get("STRIPE_BILLING_ENABLED")
            if str(flag).lower() != "true":
                return _stop(
                    name,
                    "STRIPE_BILLING_ENABLED is not true on staging.",
                    "Turn staging billing on and redeploy.",
                    {"STRIPE_BILLING_ENABLED": flag},
                )
            return _pass(
                name,
                "Staging STRIPE_BILLING_ENABLED is true.",
                {"STRIPE_BILLING_ENABLED": flag},
            )
        except SAFE_EXC:
            return _stop_exc(
                name,
                "Staging billing check failed.",
                "Fix az read access to staging public env.",
            )

    @staticmethod
    def build_click_list(
        *,
        candidate_sha: str,
        staging_run_id: str,
        staging_image_digest: str,
        terraform_apply_run_id: str,
        recall_choice: str,
    ) -> list[dict[str, Any]]:
        if recall_choice not in {
            "provider_signed_recall_callback_verified",
            "recall_callback_deferred_recall_off",
        }:
            raise ValueError("recall_choice must select exactly one Recall attestation")
        return [
            {"field": "workflow", "value": RELEASE_WORKFLOW_NAME},
            {"field": "branch", "value": RELEASE_WORKFLOW_BRANCH},
            {"field": "github_hosted_fallback_authorized", "value": True},
            {"field": "candidate_sha", "value": candidate_sha},
            {"field": "staging_run_id", "value": staging_run_id},
            {"field": "staging_image_digest", "value": staging_image_digest},
            {"field": "terraform_apply_run_id", "value": terraform_apply_run_id},
            {
                "field": "provider_signed_recall_callback_verified",
                "value": recall_choice == "provider_signed_recall_callback_verified",
            },
            {
                "field": "recall_callback_deferred_recall_off",
                "value": recall_choice == "recall_callback_deferred_recall_off",
            },
        ]

    @staticmethod
    def render_human(
        checks: Sequence[CheckResult], clicks: Sequence[Mapping[str, Any]] | None
    ) -> str:
        lines: list[str] = ["Release preflight report", ""]
        for check in checks:
            suffix = f" — {check.detail}"
            if check.status == "STOP" and check.fix:
                suffix += f" Fix: {check.fix}."
            lines.append(f"[{check.status}] {check.name}{suffix}")
        lines.append(f"NOTE: {TERRAFORM_SETTINGS_NOTICE}")
        lines.append("")
        if any(check.stopped for check in checks):
            lines.append("RESULT: STOP (exit 1). Do not ask John to Release yet.")
        else:
            lines.append("RESULT: PASS (exit 0). John's ordered clicks:")
            for index, item in enumerate(list(clicks or ()), start=1):
                lines.append(f"  {index}. {item['field']} = {item['value']}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def evaluate(
        *,
        candidate_sha: str,
        staging_run_id: str | None,
        terraform_apply_run_id: str | None,
        recall_choice: str,
        expect_terraform_setting_change: bool = False,
        runner: CommandRunner | None = None,
    ) -> tuple[list[CheckResult], list[dict[str, Any]] | None]:
        active = runner or _default_runner
        candidate = ReleasePreflight.require_sha(candidate_sha, label="candidate_sha")
        staging_id = ReleasePreflight.require_run_id(
            staging_run_id, label="staging_run_id"
        )
        apply_id = ReleasePreflight.require_run_id(
            terraform_apply_run_id, label="terraform_apply_run_id"
        )
        if apply_id is None:
            return [
                _stop(
                    "0. Inputs",
                    "--terraform-apply-run-id is required.",
                    "Pass successful Apply run id.",
                )
            ], None
        if recall_choice not in {
            "provider_signed_recall_callback_verified",
            "recall_callback_deferred_recall_off",
        }:
            return [
                _stop(
                    "0. Inputs",
                    "--recall-choice is required.",
                    "Pass provider_signed_recall_callback_verified or recall_callback_deferred_recall_off.",
                )
            ], None

        checks: list[CheckResult] = [
            ReleasePreflight.check_candidate_is_current_master(
                runner=active, candidate_sha=candidate
            ),
            ReleasePreflight.check_staging_deploy(
                runner=active, candidate_sha=candidate, staging_run_id=staging_id
            ),
            ReleasePreflight.check_staging_runtime_preservation(
                runner=active, candidate_sha=candidate
            ),
            ReleasePreflight.check_watched_production_paths(
                runner=active,
                candidate_sha=candidate,
                terraform_apply_run_id=apply_id,
                expect_terraform_setting_change=expect_terraform_setting_change,
            ),
            ReleasePreflight.check_required_secrets(runner=active),
            ReleasePreflight.check_azure_identity(runner=active),
            ReleasePreflight.check_staging_billing(runner=active),
        ]

        if any(check.stopped for check in checks):
            return checks, None

        staging = checks[1]
        staging_run = str((staging.data or {}).get("staging_run_id") or "")
        digest = str((staging.data or {}).get("staging_image_digest") or "")
        clicks = ReleasePreflight.build_click_list(
            candidate_sha=candidate,
            staging_run_id=staging_run,
            staging_image_digest=digest,
            terraform_apply_run_id=apply_id,
            recall_choice=recall_choice,
        )
        return checks, clicks


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-sha", required=True)
    parser.add_argument("--staging-run-id")
    parser.add_argument("--terraform-apply-run-id", required=True)
    parser.add_argument(
        "--recall-choice",
        required=True,
        choices=(
            "provider_signed_recall_callback_verified",
            "recall_callback_deferred_recall_off",
        ),
        help="Exactly one Recall attestation John will set true (required).",
    )
    parser.add_argument(
        "--expect-terraform-setting-change",
        action="store_true",
        help="Operator claims Terraform-delivered settings changed — STOP and Plan/Apply first.",
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit machine-readable JSON."
    )
    return parser


def main(argv: list[str] | None = None, *, runner: CommandRunner | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        checks, clicks = ReleasePreflight.evaluate(
            candidate_sha=args.candidate_sha,
            staging_run_id=args.staging_run_id,
            terraform_apply_run_id=args.terraform_apply_run_id,
            recall_choice=args.recall_choice,
            expect_terraform_setting_change=args.expect_terraform_setting_change,
            runner=runner,
        )
    except ValueError as exc:
        print(f"[STOP] Inputs — {exc}", file=sys.stderr)
        return 1

    all_pass = bool(checks) and all(check.status == "PASS" for check in checks)
    payload = {
        "checks": [asdict(check) for check in checks],
        "clicks": clicks if all_pass else None,
        "result": "PASS" if all_pass else "STOP",
        "terraform_settings_notice": TERRAFORM_SETTINGS_NOTICE,
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        print(
            ReleasePreflight.render_human(checks, clicks if all_pass else None), end=""
        )
    return 0 if all_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
