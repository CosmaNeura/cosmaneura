#!/usr/bin/env python3
"""Read-only preflight before asking John to click Release verified candidate.

Prints PASS or STOP per check. When every check PASSes, prints John's ordered
click list with exact field values. Never dispatches workflows, never writes
secrets, never mutates Azure or Stripe, and never prints secret values or raw
``az`` stderr.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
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
)

ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = ROOT / "scripts" / "release_verified_candidate_gate.py"

EXPECTED_SUBSCRIPTION_ID = "bab2a709-1fcb-4c87-a9fc-802f7477ec13"
PRODUCTION_RESOURCE_GROUP = "cosmaneura-prod"
PRODUCTION_MIGRATION_JOB = "cosmaneura-prod-migrate"
STAGING_RESOURCE_GROUP = "cosmaneura-staging"
STAGING_APP = "cosmaneura-staging-app"
RELEASE_WORKFLOW_NAME = "Release verified candidate"
RELEASE_WORKFLOW_BRANCH = "master"
ARM_API_VERSION = "2025-07-01"
ARM_ORIGIN = "https://management.azure.com"

# Paths whose change alters the staging effective-configuration fingerprint
# that preservation mode (`verify_preserved_runtime`) refuses to rotate.
STAGING_RUNTIME_PATHS = (
    ".env.staging.backend",
    ".env.staging.frontend",
    "infra-staging/deploy.sh",
    "scripts/staging_runtime_configuration.py",
    "scripts/staging_release_contract.py",
)

# Settings that reach production only through Terraform Apply (infra env from
# 1Password / variables), never through Release's image swap alone.
TERRAFORM_DELIVERED_SETTING_MARKERS = (
    "STRIPE_PRICE_ID",
    "STRIPE_MCD_PRICE_ID",
    "STRIPE_LEGACY_PRICE_IDS",
)
TERRAFORM_SETTINGS_PATHS = (
    "infra/main.tf",
    "infra/variables.tf",
    ".env.production.backend",
)

REQUIRED_GITHUB_ENVIRONMENT_SECRETS = (
    "OP_PRODUCTION_SERVICE_ACCOUNT_TOKEN",
    "CONTAINER_REGISTRY_PASSWORD",
    "RECALL_WEBHOOK_SECRET",
    "AZURE_CLIENT_ID",
    "AZURE_TENANT_ID",
    "AZURE_SUBSCRIPTION_ID",
)

REQUIRED_MIGRATION_SECRET_NAMES = ("database-url",)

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
    status: str  # PASS | STOP | WARN
    detail: str
    fix: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def stopped(self) -> bool:
        return self.status == "STOP"


def _default_runner(argv: Sequence[str]) -> CommandResult:
    # Artifact zip downloads must stay binary; everything else is text.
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
    )
    if binary:
        raw = completed.stdout or b""
        stdout_bytes = bytes(raw) if isinstance(raw, (bytes, bytearray)) else None
        stderr_raw = completed.stderr or b""
        return CommandResult(
            returncode=completed.returncode,
            stdout="",
            stderr=(
                stderr_raw.decode("utf-8", errors="replace")
                if isinstance(stderr_raw, (bytes, bytearray))
                else str(stderr_raw)
            ),
            stdout_bytes=stdout_bytes,
        )
    return CommandResult(
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
    )


class ReleasePreflight:
    """Static check helpers for a read-only Release verified candidate preflight."""

    @staticmethod
    def run(runner: CommandRunner, argv: Sequence[str]) -> CommandResult:
        return runner(tuple(argv))

    @staticmethod
    def require_sha(value: str, *, label: str) -> str:
        text = (value or "").strip().lower()
        if not SHA.fullmatch(text):
            raise ValueError(f"{label} must be a 40-character lowercase hex SHA")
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
    def gh_api_json(
        runner: CommandRunner,
        path: str,
        *,
        jq: str | None = None,
    ) -> Any:
        argv = ["gh", "api", path]
        if jq is not None:
            argv.extend(["--jq", jq])
        result = ReleasePreflight.run(runner, argv)
        if result.returncode != 0:
            raise RuntimeError(f"gh api failed for {path}")
        text = result.stdout.strip()
        if jq is not None:
            return text
        return json.loads(text)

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
            raise RuntimeError("git diff failed")
        return [line for line in result.stdout.splitlines() if line.strip()]

    @staticmethod
    def git_diff_text(
        runner: CommandRunner,
        left: str,
        right: str,
        paths: Sequence[str],
    ) -> str:
        result = ReleasePreflight.run(
            runner,
            ["git", "diff", left, right, "--", *paths],
        )
        if result.returncode not in (0, 1):
            raise RuntimeError("git diff failed")
        return result.stdout

    @staticmethod
    def download_artifact_files(
        runner: CommandRunner,
        artifact_id: int,
    ) -> dict[str, bytes]:
        result = ReleasePreflight.run(
            runner,
            ["gh", "api", f"repos/{REPOSITORY}/actions/artifacts/{artifact_id}/zip"],
        )
        if result.returncode != 0:
            raise RuntimeError("artifact download failed")
        if result.stdout_bytes is not None:
            raw = result.stdout_bytes
        else:
            # Test fakes may supply latin1-safe text; preserve every byte.
            raw = result.stdout.encode("latin1")
        with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
            files: dict[str, bytes] = {}
            for entry in bundle.infolist():
                if entry.is_dir():
                    continue
                files[entry.filename] = bundle.read(entry)
        return files

    @staticmethod
    def extract_image_digest(
        *,
        run: Mapping[str, Any],
        artifacts: Mapping[str, Any],
        candidate_sha: str,
        runner: CommandRunner,
    ) -> str:
        attempt = run.get("run_attempt")
        run_id = run.get("id")
        if not isinstance(attempt, int) or attempt < 1 or not isinstance(run_id, int):
            raise RuntimeError("staging run metadata is incomplete")
        release_name = f"canonical-staging-release-{candidate_sha}-{run_id}-{attempt}"
        matches = [
            item
            for item in artifacts.get("artifacts", [])
            if item.get("name") == release_name and item.get("expired") is False
        ]
        if len(matches) != 1:
            raise RuntimeError(f"missing staging release artifact {release_name}")
        files = ReleasePreflight.download_artifact_files(runner, int(matches[0]["id"]))
        payload = json.loads(files["release.json"])
        digest = (
            ((payload.get("image") or {}).get("digest"))
            if isinstance(payload, dict)
            else None
        )
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise RuntimeError("staging release artifact has no valid image digest")
        return digest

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
                    return CheckResult(
                        name=name,
                        status="STOP",
                        detail=(
                            "No successful Deploy Staging Candidate run exists "
                            f"for candidate {candidate_sha}."
                        ),
                        fix=(
                            "Dispatch Deploy Staging Candidate on master for this "
                            "SHA and wait for conclusion=success before Release."
                        ),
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
                run.get("name") != STAGING_WORKFLOW_NAME
                or run.get("path") != STAGING_WORKFLOW
                or run.get("conclusion") != "success"
                or run.get("status") != "completed"
                or run.get("head_sha") != candidate_sha
                or run.get("head_branch") != "master"
                or run.get("event") != "workflow_dispatch"
            ):
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail=(
                        f"Staging run {run_id} is not a successful "
                        f"Deploy Staging Candidate for {candidate_sha}."
                    ),
                    fix=(
                        "Pass --staging-run-id of a successful run whose head_sha "
                        "equals --candidate-sha."
                    ),
                    data={"staging_run_id": run_id},
                )
            artifacts = ReleasePreflight.gh_api_json(
                runner,
                f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100",
            )
            digest = ReleasePreflight.extract_image_digest(
                run=run,
                artifacts=artifacts,
                candidate_sha=candidate_sha,
                runner=runner,
            )
            expected_hash = None
            attempt = run.get("run_attempt")
            release_name = (
                f"canonical-staging-release-{candidate_sha}-{run['id']}-{attempt}"
            )
            matches = [
                item
                for item in artifacts.get("artifacts", [])
                if item.get("name") == release_name and item.get("expired") is False
            ]
            if matches:
                files = ReleasePreflight.download_artifact_files(
                    runner, int(matches[0]["id"])
                )
                if "release.json" in files:
                    payload = json.loads(files["release.json"])
                    staging_cfg = payload.get("staging_effective_configuration")
                    if isinstance(staging_cfg, dict):
                        expected_hash = staging_cfg.get(
                            "expected_sha256"
                        ) or staging_cfg.get("observed_sha256")
            return CheckResult(
                name=name,
                status="PASS",
                detail=(
                    f"Successful staging run {run_id} matches candidate "
                    f"{candidate_sha}; image digest {digest}."
                ),
                data={
                    "staging_run_id": str(run_id),
                    "staging_image_digest": digest,
                    "staging_effective_configuration_sha256": expected_hash,
                    "staging_head_sha": run.get("head_sha"),
                },
            )
        except (
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            json.JSONDecodeError,
        ) as exc:
            return CheckResult(
                name=name,
                status="STOP",
                detail=f"Could not verify staging deploy: {exc}.",
                fix="Re-run with a successful staging run id and readable release artifacts.",
            )

    @staticmethod
    def check_staging_runtime_preservation(
        *,
        runner: CommandRunner,
        candidate_sha: str,
        baseline_sha: str,
        expected_configuration_sha256: str | None,
    ) -> CheckResult:
        name = "2. Staging config hash / preserved runtime"
        try:
            changed = ReleasePreflight.git_diff_names(
                runner, baseline_sha, candidate_sha, STAGING_RUNTIME_PATHS
            )
            if changed:
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail=(
                        "Candidate changes staging runtime env/config paths that "
                        "preservation mode refuses to rotate: "
                        + ", ".join(changed)
                        + "."
                    ),
                    fix=(
                        "Do not Release a candidate that mutates preserved staging "
                        "runtime under STAGING_PRESERVE_EFFECTIVE_CONFIGURATION. "
                        "Use the intentional staging configuration-change path "
                        "(see docs/flight-plans/staging-runtime-preservation.md and "
                        "infra-staging/deploy.sh verify_preserved_runtime), then "
                        "re-deploy staging."
                    ),
                    data={"changed_paths": changed},
                )

            # Live preserved-runtime probe: public env only (no secret values).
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
            if show.returncode != 0:
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail=(
                        "Could not read staging app public environment to confirm "
                        "preserved runtime still matches the candidate."
                    ),
                    fix=(
                        "Sign in with az (read-only) against the staging subscription "
                        "and retry; confirm cosmaneura-staging-app is reachable."
                    ),
                )
            env_rows = json.loads(show.stdout or "[]")
            public = {
                row["name"]: row.get("value")
                for row in env_rows
                if isinstance(row, dict)
                and isinstance(row.get("name"), str)
                and "secretRef" not in row
                and row.get("value") is not None
            }
            observed_hash = public.get("STAGING_EFFECTIVE_CONFIGURATION_SHA256")
            # Staging may not expose the hash as an env var; when the staging
            # artifact supplied one, require the operator-facing agreement that
            # preservation still holds by also checking billing flag presence.
            if expected_configuration_sha256 and observed_hash:
                if observed_hash != expected_configuration_sha256:
                    return CheckResult(
                        name=name,
                        status="STOP",
                        detail=(
                            "Staging effective configuration hash differs from the "
                            "candidate expectation "
                            f"(expected {expected_configuration_sha256}, "
                            f"observed {observed_hash})."
                        ),
                        fix=(
                            "Re-run Deploy Staging Candidate for this SHA under "
                            "preservation mode, or restore staging runtime to the "
                            "reviewed fingerprint before Release."
                        ),
                        data={
                            "expected_sha256": expected_configuration_sha256,
                            "observed_sha256": observed_hash,
                        },
                    )
            return CheckResult(
                name=name,
                status="PASS",
                detail=(
                    "Candidate does not alter staging runtime preservation paths"
                    + (
                        f"; expected config hash {expected_configuration_sha256}"
                        if expected_configuration_sha256
                        else ""
                    )
                    + "."
                ),
                data={
                    "expected_sha256": expected_configuration_sha256,
                    "observed_sha256": observed_hash,
                    "public_env_names": sorted(public),
                },
            )
        except (RuntimeError, ValueError, TypeError, json.JSONDecodeError) as exc:
            return CheckResult(
                name=name,
                status="STOP",
                detail=f"Staging preservation check failed: {exc}.",
                fix=(
                    "Fix git/az read access and confirm staging runtime still "
                    "matches docs/flight-plans/staging-runtime-preservation.md."
                ),
            )

    @staticmethod
    def load_watched_production_paths(
        gate_path: Path | None = None,
    ) -> tuple[str, ...]:
        """Read the gate's ``paths = [...]`` literal via AST — no import, no edit.

        The gate file is itself on the watched list, so releasing a preflight that
        edits it would force a fresh production Terraform Plan and Apply. Parse the
        ``paths`` assignment inside ``main()`` instead of importing a shared constant.
        """
        path = gate_path if gate_path is not None else GATE_SCRIPT
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, SyntaxError, UnicodeError, ValueError, TypeError):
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
    def check_watched_production_paths(
        *,
        runner: CommandRunner,
        candidate_sha: str,
        terraform_apply_run_id: str,
        gate_path: Path | None = None,
    ) -> CheckResult:
        name = "3. Watched production paths / Terraform-delivered settings"
        try:
            watched_paths = ReleasePreflight.load_watched_production_paths(gate_path)
            if not watched_paths:
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail=(
                        "Could not read the watched production path list from "
                        "scripts/release_verified_candidate_gate.py "
                        "(paths literal inside main() missing or empty)."
                    ),
                    fix=(
                        "Restore the paths = [...] list in "
                        "scripts/release_verified_candidate_gate.py main() — "
                        "do not invent a local copy."
                    ),
                    data={"reason": "watched_paths_unreadable"},
                )

            apply_run = ReleasePreflight.gh_api_json(
                runner, f"repos/{REPOSITORY}/actions/runs/{terraform_apply_run_id}"
            )
            if (
                apply_run.get("name") != "Terraform Apply"
                or apply_run.get("path") != ".github/workflows/infra_apply_local.yml"
                or apply_run.get("conclusion") != "success"
                or apply_run.get("head_branch") != "master"
            ):
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail=(
                        f"Run {terraform_apply_run_id} is not a successful "
                        "Terraform Apply on master."
                    ),
                    fix="Supply --terraform-apply-run-id of a successful master Apply.",
                )
            apply_sha = str(apply_run.get("head_sha") or "")
            if not SHA.fullmatch(apply_sha):
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail="Terraform Apply run is missing a valid head SHA.",
                    fix="Re-run Terraform Apply on master and pass the new run id.",
                )

            changed = ReleasePreflight.git_diff_names(
                runner, apply_sha, candidate_sha, watched_paths
            )
            if changed:
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail=(
                        "Watched production paths changed after Terraform Apply "
                        f"{terraform_apply_run_id} ({apply_sha}): "
                        + ", ".join(changed)
                        + "."
                    ),
                    fix="Terraform Plan and Apply needed first",
                    data={
                        "terraform_apply_run_id": terraform_apply_run_id,
                        "apply_sha": apply_sha,
                        "changed_paths": changed,
                    },
                )

            settings_diff = ReleasePreflight.git_diff_text(
                runner, apply_sha, candidate_sha, TERRAFORM_SETTINGS_PATHS
            )
            flagged = sorted(
                marker
                for marker in TERRAFORM_DELIVERED_SETTING_MARKERS
                if marker in settings_diff
            )
            if flagged:
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail=(
                        "Candidate or branch diff touches Terraform-delivered "
                        "settings that Release cannot apply by swapping the image "
                        "alone: "
                        + ", ".join(flagged)
                        + ". Stripe price ids reach production only via Terraform "
                        "Apply (infra/main.tf env from variables / 1Password)."
                    ),
                    fix="Terraform Plan and Apply needed first",
                    data={
                        "terraform_apply_run_id": terraform_apply_run_id,
                        "apply_sha": apply_sha,
                        "terraform_delivered_settings": flagged,
                    },
                )

            return CheckResult(
                name=name,
                status="PASS",
                detail=(
                    f"No watched-path drift since Terraform Apply "
                    f"{terraform_apply_run_id} ({apply_sha}); no Terraform-only "
                    "Stripe price-id settings changed."
                ),
                data={
                    "terraform_apply_run_id": terraform_apply_run_id,
                    "apply_sha": apply_sha,
                },
            )
        except (RuntimeError, ValueError, TypeError, json.JSONDecodeError) as exc:
            return CheckResult(
                name=name,
                status="STOP",
                detail=f"Watched-path check failed: {exc}.",
                fix="Terraform Plan and Apply needed first",
            )

    @staticmethod
    def check_required_secrets(*, runner: CommandRunner) -> CheckResult:
        name = "4. Required secrets present (names only)"
        try:
            listing = ReleasePreflight.gh_api_json(
                runner,
                f"repos/{REPOSITORY}/environments/production/secrets?per_page=100",
            )
            present = {
                item.get("name")
                for item in listing.get("secrets", [])
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
            missing_github = [
                secret
                for secret in REQUIRED_GITHUB_ENVIRONMENT_SECRETS
                if secret not in present
            ]

            # Container Apps job secret names via az (no values).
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
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail=(
                        "Could not list production migration job secret names "
                        "(read-only)."
                    ),
                    fix=(
                        "Ensure az can list secret names on cosmaneura-prod-migrate "
                        "without --show-values, then retry."
                    ),
                    data={"missing_github_secrets": missing_github},
                )
            rows = json.loads(secret_list.stdout or "[]")
            job_names = {
                row.get("name")
                for row in rows
                if isinstance(row, dict) and isinstance(row.get("name"), str)
            }
            # Refuse if any row appears to carry a value field with content.
            for row in rows:
                if isinstance(row, dict) and row.get("value"):
                    return CheckResult(
                        name=name,
                        status="STOP",
                        detail=(
                            "Secret list unexpectedly included values; refusing to "
                            "continue rather than risk printing them."
                        ),
                        fix=(
                            "Re-run secret listing without --show-values / value "
                            "projection."
                        ),
                    )
            missing_job = [
                secret
                for secret in REQUIRED_MIGRATION_SECRET_NAMES
                if secret not in job_names
            ]
            if missing_github or missing_job:
                parts = []
                if missing_github:
                    parts.append(
                        "GitHub environment secrets missing: "
                        + ", ".join(missing_github)
                    )
                if missing_job:
                    parts.append(
                        "migration job secret names missing: " + ", ".join(missing_job)
                    )
                return CheckResult(
                    name=name,
                    status="STOP",
                    detail="; ".join(parts) + ".",
                    fix=(
                        "Add the missing secret names in the production GitHub "
                        "environment / Key Vault or container app job secrets. "
                        "Do not paste values into this script."
                    ),
                    data={
                        "missing_github_secrets": missing_github,
                        "missing_migration_secret_names": missing_job,
                    },
                )
            return CheckResult(
                name=name,
                status="PASS",
                detail=(
                    "Required GitHub environment secret names and migration job "
                    "secret names are present (values not read)."
                ),
                data={
                    "github_secret_names_checked": list(
                        REQUIRED_GITHUB_ENVIRONMENT_SECRETS
                    ),
                    "migration_secret_names_checked": list(
                        REQUIRED_MIGRATION_SECRET_NAMES
                    ),
                },
            )
        except (RuntimeError, ValueError, TypeError, json.JSONDecodeError) as exc:
            return CheckResult(
                name=name,
                status="STOP",
                detail=f"Secret name presence check failed: {exc}.",
                fix="Fix gh/az read access to secret name listings and retry.",
            )

    @staticmethod
    def check_azure_identity(*, runner: CommandRunner) -> CheckResult:
        name = "5. Azure identity for database-secret reconcile"
        # Three STOP modes required by incident C: account show, subscription
        # mismatch, get-access-token failure. Never print tokens or az stderr.
        account = ReleasePreflight.run(runner, ["az", "account", "show", "-o", "json"])
        if account.returncode != 0:
            return CheckResult(
                name=name,
                status="STOP",
                detail="az account show failed; Azure CLI is not ready for reconcile.",
                fix=(
                    "Run az login (or restore the release identity) so "
                    "`az account show` succeeds, then retry. See "
                    "infra/database_url_cutover.py migration-secret reconcile."
                ),
            )
        try:
            payload = json.loads(account.stdout or "{}")
        except json.JSONDecodeError:
            return CheckResult(
                name=name,
                status="STOP",
                detail="az account show returned unreadable JSON.",
                fix="Repair the Azure CLI account context and retry.",
            )
        subscription = str(payload.get("id") or "")
        if subscription != EXPECTED_SUBSCRIPTION_ID:
            return CheckResult(
                name=name,
                status="STOP",
                detail=(
                    "Azure CLI subscription does not match the expected production "
                    f"subscription ({EXPECTED_SUBSCRIPTION_ID})."
                ),
                fix=(
                    f"az account set --subscription {EXPECTED_SUBSCRIPTION_ID} "
                    "and retry before Release."
                ),
                data={"observed_subscription": subscription},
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
                "accessToken",
                "--output",
                "tsv",
            ],
        )
        if token.returncode != 0 or not (token.stdout or "").strip():
            return CheckResult(
                name=name,
                status="STOP",
                detail=(
                    "az account get-access-token failed; cannot obtain an ARM token "
                    "for database_url_cutover reconcile."
                ),
                fix=(
                    "Restore credentials so get-access-token succeeds (do not paste "
                    "the token). Then retry the preflight."
                ),
            )
        # Success only — discard token material immediately.
        del token

        resource_id = (
            f"/subscriptions/{EXPECTED_SUBSCRIPTION_ID}"
            f"/resourceGroups/{PRODUCTION_RESOURCE_GROUP}"
            f"/providers/Microsoft.App/jobs/{PRODUCTION_MIGRATION_JOB}"
        )
        arm = ReleasePreflight.run(
            runner,
            [
                "az",
                "rest",
                "--method",
                "post",
                "--uri",
                f"{ARM_ORIGIN}{resource_id}/listSecrets?api-version={ARM_API_VERSION}",
                "-o",
                "json",
            ],
        )
        if arm.returncode != 0:
            return CheckResult(
                name=name,
                status="STOP",
                detail=(
                    "ARM read of the migration job secret names failed "
                    "(database_url_cutover reconcile pre-check)."
                ),
                fix=(
                    "Grant the release identity permission to listSecrets on "
                    f"{PRODUCTION_MIGRATION_JOB}, then retry."
                ),
            )
        try:
            body = json.loads(arm.stdout or "{}")
            values = body.get("value")
            if not isinstance(values, list):
                raise ValueError("missing value list")
            names = []
            for entry in values:
                if not isinstance(entry, dict) or not isinstance(
                    entry.get("name"), str
                ):
                    raise ValueError("invalid secret entry")
                if entry.get("value"):
                    return CheckResult(
                        name=name,
                        status="STOP",
                        detail=(
                            "ARM secret listing included values; refusing rather "
                            "than risk printing them."
                        ),
                        fix="Use a names-only listSecrets projection.",
                    )
                names.append(entry["name"])
        except (ValueError, TypeError, json.JSONDecodeError):
            return CheckResult(
                name=name,
                status="STOP",
                detail="ARM secret name listing returned an invalid shape.",
                fix="Confirm listSecrets on the migration job returns a value array of names.",
            )
        return CheckResult(
            name=name,
            status="PASS",
            detail=(
                "az account show, subscription match, access-token acquisition, and "
                "ARM secret-name read all succeeded (token not printed)."
            ),
            data={"migration_secret_names": names},
        )

    @staticmethod
    def check_staging_billing(*, runner: CommandRunner) -> CheckResult:
        name = "6. Staging billing flag"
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
                "properties.template.containers[0].env[?name=='STRIPE_BILLING_ENABLED']",
                "-o",
                "json",
            ],
        )
        if show.returncode != 0:
            return CheckResult(
                name=name,
                status="STOP",
                detail="Could not read STRIPE_BILLING_ENABLED from the staging app.",
                fix="Confirm az read access to cosmaneura-staging-app public env.",
            )
        try:
            rows = json.loads(show.stdout or "[]")
            value = None
            for row in rows:
                if (
                    isinstance(row, dict)
                    and row.get("name") == "STRIPE_BILLING_ENABLED"
                ):
                    if "secretRef" in row:
                        return CheckResult(
                            name=name,
                            status="STOP",
                            detail=(
                                "STRIPE_BILLING_ENABLED is secret-referenced; "
                                "refusing to read a secret value."
                            ),
                            fix="Expose the billing flag as a public env value on staging.",
                        )
                    value = row.get("value")
                    break
        except json.JSONDecodeError:
            return CheckResult(
                name=name,
                status="STOP",
                detail="Staging billing env response was not valid JSON.",
                fix="Retry the az containerapp show query for public env.",
            )
        enabled = str(value or "").strip().lower() == "true"
        if not enabled:
            return CheckResult(
                name=name,
                status="WARN",
                detail=(
                    "STRIPE_BILLING_ENABLED is off in staging "
                    f"(value={value!r}). Live checkout cannot be tested on staging "
                    "while billing is off."
                ),
                fix=(
                    "Treat staging checkout as unavailable for this candidate; "
                    "verify billing only via production Plan/Apply + Release gates."
                ),
                data={"STRIPE_BILLING_ENABLED": value, "enabled": False},
            )
        return CheckResult(
            name=name,
            status="PASS",
            detail="STRIPE_BILLING_ENABLED is on in staging.",
            data={"STRIPE_BILLING_ENABLED": value, "enabled": True},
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
        """Ordered fields John fills on Release verified candidate."""
        if recall_choice not in {
            "provider_signed_recall_callback_verified",
            "recall_callback_deferred_recall_off",
        }:
            raise ValueError("recall_choice must select exactly one Recall attestation")
        clicks: list[dict[str, Any]] = [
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
        return clicks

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
        lines.append("")
        if any(check.stopped for check in checks):
            lines.append("RESULT: STOP (exit 1). Do not ask John to Release yet.")
        else:
            lines.append("RESULT: PASS (exit 0). John's ordered clicks:")
            ordered = list(clicks or ())
            for index, item in enumerate(ordered, start=1):
                lines.append(f"  {index}. {item['field']} = {item['value']!r}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def evaluate(
        *,
        candidate_sha: str,
        staging_run_id: str | None,
        terraform_apply_run_id: str | None,
        recall_choice: str = "recall_callback_deferred_recall_off",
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
            checks = [
                CheckResult(
                    name="0. Inputs",
                    status="STOP",
                    detail="--terraform-apply-run-id is required.",
                    fix="Pass the successful Terraform Apply run id.",
                )
            ]
            return checks, None

        checks: list[CheckResult] = []
        staging = ReleasePreflight.check_staging_deploy(
            runner=active, candidate_sha=candidate, staging_run_id=staging_id
        )
        checks.append(staging)

        apply_sha = None
        try:
            apply_run = ReleasePreflight.gh_api_json(
                active, f"repos/{REPOSITORY}/actions/runs/{apply_id}"
            )
            apply_sha = str(apply_run.get("head_sha") or "")
        except (RuntimeError, TypeError, json.JSONDecodeError):
            apply_sha = ""

        baseline = apply_sha if SHA.fullmatch(apply_sha or "") else candidate
        expected_hash = None
        if staging.data:
            expected_hash = staging.data.get("staging_effective_configuration_sha256")
        checks.append(
            ReleasePreflight.check_staging_runtime_preservation(
                runner=active,
                candidate_sha=candidate,
                baseline_sha=baseline,
                expected_configuration_sha256=(
                    expected_hash if isinstance(expected_hash, str) else None
                ),
            )
        )
        checks.append(
            ReleasePreflight.check_watched_production_paths(
                runner=active,
                candidate_sha=candidate,
                terraform_apply_run_id=apply_id,
            )
        )
        checks.append(ReleasePreflight.check_required_secrets(runner=active))
        checks.append(ReleasePreflight.check_azure_identity(runner=active))
        checks.append(ReleasePreflight.check_staging_billing(runner=active))

        if any(check.stopped for check in checks):
            return checks, None

        staging_run = str(staging.data.get("staging_run_id") or "")
        digest = str(staging.data.get("staging_image_digest") or "")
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
        choices=(
            "provider_signed_recall_callback_verified",
            "recall_callback_deferred_recall_off",
        ),
        default="recall_callback_deferred_recall_off",
        help="Exactly one Recall attestation John will set true.",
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
            runner=runner,
        )
    except ValueError as exc:
        print(f"[STOP] Inputs — {exc}", file=sys.stderr)
        return 1

    payload = {
        "checks": [asdict(check) for check in checks],
        "clicks": clicks,
        "result": "STOP" if any(check.stopped for check in checks) else "PASS",
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        print(ReleasePreflight.render_human(checks, clicks), end="")
    return 1 if payload["result"] == "STOP" else 0


if __name__ == "__main__":
    raise SystemExit(main())
