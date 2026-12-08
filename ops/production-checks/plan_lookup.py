"""Resolve the reviewed Terraform Production Plan run for Apply.

When Apply is dispatched without a plan run id or attestation digest, look up
the newest successful founder-started production-plan run for the exact Apply
SHA and read its live attestation digest. Partial inputs fail closed. Typed
inputs pass through unchanged so the existing Apply checks still verify them.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import NoReturn

REPOSITORY = "CosmaNeura/cosmaneura"
FOUNDER = "JohnClem"
PLAN_WORKFLOW = "infra_production_plan_local.yml"
PLAN_WORKFLOW_PATH = f".github/workflows/{PLAN_WORKFLOW}"
PLAN_WORKFLOW_NAME = "Terraform Production Plan"
API_ROOT = f"https://api.github.com/repos/{REPOSITORY}/"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
RUN_ID_RE = re.compile(r"^[0-9]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
Lookup = Callable[[str], object]


class PlanLookup:
    """Static helpers that resolve or validate production-plan evidence inputs."""

    @staticmethod
    def fail(message: str) -> NoReturn:
        print(f"::error::{message}", file=sys.stderr)
        raise SystemExit(1)

    @staticmethod
    def api(path: str, token: str) -> object:
        request = urllib.request.Request(
            API_ROOT + path,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                body = response.read(2 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as error:
            PlanLookup.fail(
                f"GitHub API lookup failed for production plan evidence ({error.code})."
            )
        except urllib.error.URLError:
            PlanLookup.fail("GitHub API lookup failed for production plan evidence.")
        if len(body) > 2 * 1024 * 1024:
            PlanLookup.fail(
                "GitHub API response for production plan evidence was too large."
            )
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            PlanLookup.fail("GitHub API returned malformed production plan metadata.")

    @staticmethod
    def normalize_input(value: str | None) -> str:
        if value is None:
            return ""
        return value.strip()

    @staticmethod
    def artifact_name(run_id: int | str, run_attempt: int | str, head_sha: str) -> str:
        return (
            f"terraform-production-plan-attestation-{run_id}-{run_attempt}-{head_sha}"
        )

    @staticmethod
    def _login(value: object) -> str | None:
        if not isinstance(value, dict):
            return None
        login = value.get("login")
        return login if isinstance(login, str) else None

    @staticmethod
    def require_founder_actors(run: dict) -> None:
        actor = PlanLookup._login(run.get("actor"))
        triggering = PlanLookup._login(run.get("triggering_actor"))
        if actor != FOUNDER or triggering != FOUNDER:
            PlanLookup.fail(
                "The resolved production plan run was not started by the allowed founder actor."
            )

    @staticmethod
    def require_plan_shape(run: dict, target_sha: str) -> None:
        if run.get("name") != PLAN_WORKFLOW_NAME:
            PlanLookup.fail("The resolved run is not named Terraform Production Plan.")
        if run.get("path") != PLAN_WORKFLOW_PATH:
            PlanLookup.fail(
                "The resolved run is not the protected production plan workflow."
            )
        if run.get("event") != "workflow_dispatch":
            PlanLookup.fail(
                "The resolved production plan run was not a manual workflow_dispatch."
            )
        if run.get("head_branch") != "master":
            PlanLookup.fail(
                "The resolved production plan run is not on the master branch."
            )
        if run.get("head_sha") != target_sha:
            PlanLookup.fail(
                "The resolved production plan run head SHA does not match this Apply commit."
            )
        attempt = run.get("run_attempt")
        if not isinstance(attempt, int) or attempt < 1:
            PlanLookup.fail(
                "The resolved production plan run attempt is missing or malformed."
            )

    @staticmethod
    def read_attestation_digest(run: dict, target_sha: str, lookup: Lookup) -> str:
        run_id = run["id"]
        attempt = run["run_attempt"]
        expected_name = PlanLookup.artifact_name(run_id, attempt, target_sha)
        artifacts = lookup(f"actions/runs/{run_id}/artifacts?per_page=100")
        if not isinstance(artifacts, dict):
            PlanLookup.fail(
                "GitHub returned malformed production plan artifact metadata."
            )
        matches = [
            item
            for item in artifacts.get("artifacts") or []
            if isinstance(item, dict)
            and item.get("name") == expected_name
            and item.get("expired") is False
        ]
        if len(matches) != 1:
            PlanLookup.fail(
                "The production plan run must contain exactly one live attestation artifact with the expected name."
            )
        digest = matches[0].get("digest")
        if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
            PlanLookup.fail(
                "The production plan attestation artifact digest is missing or malformed."
            )
        return digest

    @staticmethod
    def find_newest_successful_plan(target_sha: str, lookup: Lookup) -> dict:
        if not SHA_RE.fullmatch(target_sha):
            PlanLookup.fail("Apply target SHA is missing or malformed.")

        listing = lookup(
            f"actions/workflows/{PLAN_WORKFLOW}/runs?"
            f"branch=master&event=workflow_dispatch&head_sha={target_sha}&per_page=100"
        )
        if not isinstance(listing, dict):
            PlanLookup.fail("GitHub returned malformed production plan run listings.")
        runs = listing.get("workflow_runs")
        if not isinstance(runs, list):
            PlanLookup.fail("GitHub returned malformed production plan run listings.")
        if not runs:
            PlanLookup.fail(
                "No successful Terraform Production Plan run exists for this exact master commit."
            )

        newest_successful: dict | None = None
        newest_successful_index: int | None = None
        for index, run in enumerate(runs):
            if not isinstance(run, dict):
                PlanLookup.fail("GitHub returned a malformed production plan run.")
            if run.get("status") == "completed" and run.get("conclusion") == "success":
                PlanLookup.require_founder_actors(run)
                PlanLookup.require_plan_shape(run, target_sha)
                newest_successful = run
                newest_successful_index = index
                break

        if newest_successful is None or newest_successful_index is None:
            # Prefer an explicit wrong-actor diagnosis when the newest matching
            # completed/success candidate fails only the founder check.
            for run in runs:
                if (
                    isinstance(run, dict)
                    and run.get("status") == "completed"
                    and run.get("conclusion") == "success"
                    and run.get("path") == PLAN_WORKFLOW_PATH
                    and run.get("event") == "workflow_dispatch"
                    and run.get("head_branch") == "master"
                    and run.get("head_sha") == target_sha
                ):
                    PlanLookup.require_founder_actors(run)
            PlanLookup.fail(
                "No successful Terraform Production Plan run exists for this exact master commit."
            )

        if newest_successful_index != 0:
            PlanLookup.fail(
                "A newer Terraform Production Plan run exists for this exact master commit; refusing a stale successful plan."
            )

        run_id = newest_successful.get("id")
        if not isinstance(run_id, int) or run_id < 1:
            PlanLookup.fail("The resolved production plan run id is malformed.")
        return newest_successful

    @staticmethod
    def resolve(
        run_id: str | None,
        digest: str | None,
        target_sha: str,
        *,
        lookup: Lookup | None = None,
        token: str | None = None,
    ) -> tuple[str, str]:
        """Return (run_id, digest). Lookup only when both inputs are empty."""
        normalized_run_id = PlanLookup.normalize_input(run_id)
        normalized_digest = PlanLookup.normalize_input(digest)

        if bool(normalized_run_id) != bool(normalized_digest):
            PlanLookup.fail(
                "Provide both production_plan_run_id and production_plan_artifact_digest, or leave both empty to resolve the newest successful plan for this commit."
            )

        if normalized_run_id and normalized_digest:
            if not RUN_ID_RE.fullmatch(normalized_run_id):
                PlanLookup.fail("The production plan run ID must be numeric.")
            if not DIGEST_RE.fullmatch(normalized_digest):
                PlanLookup.fail(
                    "The production plan artifact digest must be a SHA-256 digest."
                )
            return normalized_run_id, normalized_digest

        resolved_lookup = lookup
        if resolved_lookup is None:
            github_token = PlanLookup.normalize_input(token)
            if not github_token:
                PlanLookup.fail(
                    "GitHub token is required to resolve the production plan run."
                )

            def api_lookup(path: str) -> object:
                return PlanLookup.api(path, github_token)

            resolved_lookup = api_lookup

        run = PlanLookup.find_newest_successful_plan(target_sha, resolved_lookup)
        resolved_digest = PlanLookup.read_attestation_digest(
            run, target_sha, resolved_lookup
        )
        return str(run["id"]), resolved_digest


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv not in ([], ["--export"]):
        PlanLookup.fail("Usage: plan_lookup.py [--export]")

    run_id, digest = PlanLookup.resolve(
        os.environ.get("PRODUCTION_PLAN_RUN_ID"),
        os.environ.get("PRODUCTION_PLAN_ARTIFACT_DIGEST"),
        os.environ.get("TARGET_SHA", ""),
        token=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"),
    )

    if argv == ["--export"]:
        # Safe for eval in the Apply shell step; values are already shape-checked.
        sys.stdout.write(f"PRODUCTION_PLAN_RUN_ID={run_id}\n")
        sys.stdout.write(f"PRODUCTION_PLAN_ARTIFACT_DIGEST={digest}\n")
    else:
        output_path = os.environ.get("GITHUB_OUTPUT")
        if output_path:
            with open(output_path, "a", encoding="utf-8") as handle:
                handle.write(f"run_id={run_id}\n")
                handle.write(f"artifact_digest={digest}\n")
        else:
            sys.stdout.write(f"run_id={run_id}\n")
            sys.stdout.write(f"artifact_digest={digest}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
