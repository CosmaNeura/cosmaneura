"""Unit tests for Apply's production-plan auto-resolution."""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from plan_lookup import FOUNDER, PLAN_WORKFLOW_NAME, PLAN_WORKFLOW_PATH, PlanLookup

TARGET_SHA = "a" * 40
OTHER_SHA = "b" * 40
DIGEST = "sha256:" + "c" * 64
BAD_DIGEST = "sha256:" + "d" * 64


def _run(
    *,
    run_id: int = 101,
    attempt: int = 1,
    status: str = "completed",
    conclusion: str = "success",
    head_sha: str = TARGET_SHA,
    actor: str = FOUNDER,
    triggering_actor: str | None = None,
    name: str = PLAN_WORKFLOW_NAME,
    path: str = PLAN_WORKFLOW_PATH,
) -> dict:
    return {
        "id": run_id,
        "name": name,
        "path": path,
        "event": "workflow_dispatch",
        "status": status,
        "conclusion": conclusion,
        "head_branch": "master",
        "head_sha": head_sha,
        "run_attempt": attempt,
        "actor": {"login": actor},
        "triggering_actor": {
            "login": FOUNDER if triggering_actor is None else triggering_actor
        },
    }


def _artifacts(
    run_id: int = 101,
    attempt: int = 1,
    digest: str = DIGEST,
    *,
    expired: bool = False,
    omit_digest: bool = False,
):
    item: dict = {
        "name": PlanLookup.artifact_name(run_id, attempt, TARGET_SHA),
        "expired": expired,
    }
    if not omit_digest:
        item["digest"] = digest
    return {"artifacts": [item]}


class PlanLookupTests(unittest.TestCase):
    def test_happy_path_resolves_newest_successful_run_and_digest(self):
        run = _run()
        responses = {
            f"actions/workflows/infra_production_plan_local.yml/runs?branch=master&event=workflow_dispatch&head_sha={TARGET_SHA}&per_page=100": {
                "workflow_runs": [run]
            },
            f"actions/runs/{run['id']}/artifacts?per_page=100": _artifacts(),
        }
        lookup = responses.__getitem__
        resolved_id, resolved_digest = PlanLookup.resolve(
            "", "", TARGET_SHA, lookup=lookup
        )
        self.assertEqual(resolved_id, "101")
        self.assertEqual(resolved_digest, DIGEST)

    def test_typed_inputs_pass_through_without_lookup(self):
        def lookup(_path: str):
            raise AssertionError("lookup must not run when both inputs are typed")

        resolved_id, resolved_digest = PlanLookup.resolve(
            "4242", DIGEST, TARGET_SHA, lookup=lookup
        )
        self.assertEqual((resolved_id, resolved_digest), ("4242", DIGEST))

    def test_none_found(self):
        responses = {
            f"actions/workflows/infra_production_plan_local.yml/runs?branch=master&event=workflow_dispatch&head_sha={TARGET_SHA}&per_page=100": {
                "workflow_runs": []
            }
        }
        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as raised:
            with patch("sys.stderr", stderr):
                PlanLookup.resolve("", "", TARGET_SHA, lookup=responses.__getitem__)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("No successful Terraform Production Plan run", stderr.getvalue())

    def test_newer_run_exists(self):
        # GitHub leaves conclusion null while a run is in progress; do not pass
        # None through the str-typed helper parameter.
        newer = _run(run_id=202, status="in_progress")
        newer["conclusion"] = None
        older = _run(run_id=101)
        responses = {
            f"actions/workflows/infra_production_plan_local.yml/runs?branch=master&event=workflow_dispatch&head_sha={TARGET_SHA}&per_page=100": {
                "workflow_runs": [newer, older]
            }
        }
        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as raised:
            with patch("sys.stderr", stderr):
                PlanLookup.resolve("", "", TARGET_SHA, lookup=responses.__getitem__)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("newer Terraform Production Plan run exists", stderr.getvalue())

    def test_missing_token_fails_closed(self):
        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as raised:
            with patch("sys.stderr", stderr):
                PlanLookup.resolve("", "", TARGET_SHA, lookup=None, token=None)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("GitHub token is required", stderr.getvalue())

    def test_sha_mismatch(self):
        run = _run(head_sha=OTHER_SHA)
        responses = {
            f"actions/workflows/infra_production_plan_local.yml/runs?branch=master&event=workflow_dispatch&head_sha={TARGET_SHA}&per_page=100": {
                "workflow_runs": [run]
            }
        }
        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as raised:
            with patch("sys.stderr", stderr):
                PlanLookup.resolve("", "", TARGET_SHA, lookup=responses.__getitem__)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("head SHA does not match", stderr.getvalue())

    def test_wrong_actor(self):
        run = _run(actor="someone-else", triggering_actor="someone-else")
        responses = {
            f"actions/workflows/infra_production_plan_local.yml/runs?branch=master&event=workflow_dispatch&head_sha={TARGET_SHA}&per_page=100": {
                "workflow_runs": [run]
            }
        }
        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as raised:
            with patch("sys.stderr", stderr):
                PlanLookup.resolve("", "", TARGET_SHA, lookup=responses.__getitem__)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("allowed founder actor", stderr.getvalue())

    def test_missing_artifact(self):
        run = _run()
        responses = {
            f"actions/workflows/infra_production_plan_local.yml/runs?branch=master&event=workflow_dispatch&head_sha={TARGET_SHA}&per_page=100": {
                "workflow_runs": [run]
            },
            f"actions/runs/{run['id']}/artifacts?per_page=100": {"artifacts": []},
        }
        stderr = io.StringIO()
        with self.assertRaises(SystemExit) as raised:
            with patch("sys.stderr", stderr):
                PlanLookup.resolve("", "", TARGET_SHA, lookup=responses.__getitem__)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("exactly one live attestation artifact", stderr.getvalue())

    def test_missing_or_malformed_digest(self):
        run = _run()
        listing_path = (
            "actions/workflows/infra_production_plan_local.yml/runs?"
            f"branch=master&event=workflow_dispatch&head_sha={TARGET_SHA}&per_page=100"
        )
        artifact_path = f"actions/runs/{run['id']}/artifacts?per_page=100"
        cases = {
            "missing": _artifacts(omit_digest=True),
            "malformed": _artifacts(digest="not-a-digest"),
            "expired": _artifacts(expired=True),
            "wrong digest shape": _artifacts(digest=BAD_DIGEST[:-1]),
        }
        for label, artifacts in cases.items():
            with self.subTest(label=label):
                responses = {
                    listing_path: {"workflow_runs": [run]},
                    artifact_path: artifacts,
                }
                stderr = io.StringIO()
                with self.assertRaises(SystemExit) as raised:
                    with patch("sys.stderr", stderr):
                        PlanLookup.resolve(
                            "", "", TARGET_SHA, lookup=responses.__getitem__
                        )
                self.assertEqual(raised.exception.code, 1)
                self.assertIn("::error::", stderr.getvalue())

    def test_one_input_only(self):
        for run_id, digest in (
            ("101", ""),
            ("", DIGEST),
            ("101", None),
            (None, DIGEST),
        ):
            with self.subTest(run_id=run_id, digest=digest):
                stderr = io.StringIO()
                with self.assertRaises(SystemExit) as raised:
                    with patch("sys.stderr", stderr):
                        PlanLookup.resolve(
                            run_id, digest, TARGET_SHA, lookup=lambda _path: {}
                        )
                self.assertEqual(raised.exception.code, 1)
                self.assertIn(
                    "both production_plan_run_id and production_plan_artifact_digest",
                    stderr.getvalue(),
                )


if __name__ == "__main__":
    unittest.main()
