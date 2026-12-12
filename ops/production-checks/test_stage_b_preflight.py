"""Offline Stage B preflight tests: mock plan JSON and Stripe preflight only.

Also the CI discovery entry: ``unittest discover -s ops/production-checks``
loads top-level ``test_*.py``. The same suite is imported from
``tests/test_stage_b_preflight.py`` so the T2 path stays populated.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import stage_b_preflight as stage_b_module
from stage_b_preflight import StageBPreflight, StageBPreflightError

REPO_ROOT = Path(__file__).resolve().parents[2]
SECRET_CANARY = "sk_live_SYNTHETIC_STAGE_B_SECRET_VALUE_NEVER_PRINT"
OP_CANARY = "ops_SYNTHETIC_OP_TOKEN_NEVER_PRINT"
DRAIN_OLD = "2026-01-01T00:00:00Z"
NOW = datetime(2026, 1, 3, 12, 0, 0, tzinfo=UTC)


def _container_state(billing: str | None) -> dict:
    env = [
        {"name": "RECALL_API_BASE", "value": "https://synthetic.invalid"},
    ]
    if billing is not None:
        env.append({"name": "STRIPE_BILLING_ENABLED", "value": billing})
    return {
        "name": "synthetic-app",
        "template": [{"container": [{"name": "main", "env": env}]}],
    }


def _plan(
    *,
    before: str | None = "false",
    after: str | None = "true",
    include_app: bool = True,
    omit_after_billing: bool = False,
    omit_change: bool = False,
):
    resources = []
    if include_app:
        if omit_change:
            resources.append({"address": "azurerm_container_app.app"})
        else:
            after_state = _container_state(None if omit_after_billing else after)
            resources.append(
                {
                    "address": "azurerm_container_app.app",
                    "change": {
                        "actions": ["update"],
                        "before": _container_state(before),
                        "after": after_state,
                    },
                }
            )
    return {"format_version": "1.2", "resource_changes": resources}


def _config(*, billing: str = "true", drain: str | None = DRAIN_OLD) -> str:
    lines = [
        "export STRIPE_INTEGRATION_ENABLED=true",
        f"export STRIPE_BILLING_ENABLED={billing}",
    ]
    if drain is not None:
        lines.append(f"export STRIPE_DRAIN_STARTED_AT={drain}")
    return "\n".join(lines) + "\n"


def _ready_evidence(**overrides):
    evidence = {
        "ready_for_acquisition": True,
        "drain_satisfied": True,
        "eligible_cosmaneura_open_sessions": 0,
        "ambiguous_cosmaneura_open_sessions": 0,
        "applied": False,
    }
    evidence.update(overrides)
    return evidence


class _FakeCompleted:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class StageBDetectionTests(unittest.TestCase):
    def test_not_true_to_true_is_stage_b(self):
        self.assertTrue(
            StageBPreflight.is_stage_b(billing_before="false", billing_after="true")
        )
        self.assertTrue(
            StageBPreflight.is_stage_b(billing_before=None, billing_after="true")
        )

    def test_true_to_true_is_not_stage_b(self):
        self.assertFalse(
            StageBPreflight.is_stage_b(billing_before="true", billing_after="true")
        )

    def test_false_to_false_is_not_stage_b(self):
        self.assertFalse(
            StageBPreflight.is_stage_b(billing_before="false", billing_after="false")
        )

    def test_api_billing_before_after_reads_plan_json(self):
        before, after = StageBPreflight.api_billing_before_after(
            _plan(before="false", after="true")
        )
        self.assertEqual(before, "false")
        self.assertEqual(after, "true")

    def test_absent_before_to_true_reads_as_stage_b_inputs(self):
        before, after = StageBPreflight.api_billing_before_after(
            _plan(before=None, after="true")
        )
        self.assertIsNone(before)
        self.assertEqual(after, "true")
        self.assertTrue(
            StageBPreflight.is_stage_b(billing_before=before, billing_after=after)
        )


class EvaluateGateTests(unittest.TestCase):
    def test_not_true_to_true_runs_preflight(self):
        evidence = _ready_evidence()
        ran = {"count": 0}

        def runner(command, **kwargs):
            ran["count"] += 1
            self.assertNotIn("--apply", command)
            return _FakeCompleted(0, stdout=json.dumps(evidence, sort_keys=True))

        code = StageBPreflight.evaluate(
            plan=_plan(before="false", after="true"),
            config_text=_config(billing="true"),
            repo_root=REPO_ROOT,
            operator_ref="synthetic-change",
            now=NOW,
            preflight_env={"STRIPE_SECRET_KEY": SECRET_CANARY},
            runner=runner,
        )
        self.assertEqual(code, 0)
        self.assertEqual(ran["count"], 1)

    def test_absent_to_true_runs_preflight(self):
        evidence = _ready_evidence()
        ran = {"count": 0}

        def runner(command, **kwargs):
            ran["count"] += 1
            return _FakeCompleted(0, stdout=json.dumps(evidence, sort_keys=True))

        code = StageBPreflight.evaluate(
            plan=_plan(before=None, after="true"),
            config_text=_config(billing="true"),
            repo_root=REPO_ROOT,
            operator_ref="synthetic-change",
            now=NOW,
            preflight_env={"STRIPE_SECRET_KEY": SECRET_CANARY},
            runner=runner,
        )
        self.assertEqual(code, 0)
        self.assertEqual(ran["count"], 1)

    def test_true_to_true_skips(self):
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = StageBPreflight.evaluate(
                plan=_plan(before="true", after="true"),
                config_text=_config(billing="true"),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 0)
        self.assertIn("skipped", stdout.getvalue())

    def test_false_to_false_skips(self):
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = StageBPreflight.evaluate(
                plan=_plan(before="false", after="false"),
                config_text=_config(billing="false"),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 0)
        self.assertIn("skipped", stdout.getvalue())

    def test_env_plan_mismatch_fails_closed(self):
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(before="false", after="true"),
                config_text=_config(billing="false"),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("disagrees", stderr.getvalue())

    def test_missing_resource_fails_closed(self):
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(include_app=False),
                config_text=_config(billing="true"),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("azurerm_container_app.app", stderr.getvalue())

    def test_missing_attribute_fails_closed(self):
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(before="false", after="true", omit_after_billing=True),
                config_text=_config(billing="true"),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("STRIPE_BILLING_ENABLED", stderr.getvalue())

    def test_none_billing_after_fails_closed(self):
        with self.assertRaises(StageBPreflightError) as ctx:
            StageBPreflight.require_env_matches_plan_after(
                config_billing_raw="true",
                billing_after=None,
            )
        self.assertIn("missing or empty", str(ctx.exception))

        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(before="false", after="true", omit_after_billing=True),
                config_text=_config(billing="true"),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())
        self.assertNotIn("running checkout drain preflight", stderr.getvalue())

    def test_empty_billing_after_fails_closed(self):
        with self.assertRaises(StageBPreflightError) as ctx:
            StageBPreflight.require_env_matches_plan_after(
                config_billing_raw="false",
                billing_after="",
            )
        self.assertIn("missing or empty", str(ctx.exception))

        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(before="false", after=""),
                config_text=_config(billing="false"),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("STRIPE_BILLING_ENABLED", stderr.getvalue())

    def test_unreadable_change_block_fails_closed(self):
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(omit_change=True),
                config_text=_config(billing="true"),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())

    def test_malformed_plan_json_fails_closed_via_main(self):
        stderr = io.StringIO()
        with (
            patch("sys.stderr", stderr),
            patch("sys.stdin", io.StringIO("not-json{")),
        ):
            code = stage_b_module.main(["--operator-ref", "synthetic"])
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("Could not read OpenTofu plan JSON", stderr.getvalue())

    def test_unreadable_plan_file_fails_closed_via_main(self):
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = stage_b_module.main(
                [
                    "--operator-ref",
                    "synthetic",
                    "--plan-json",
                    "/tmp/synthetic-stage-b-plan-missing.json",
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())

    def test_ready_passes(self):
        evidence = _ready_evidence()

        def runner(command, **kwargs):
            self.assertNotIn("--apply", command)
            self.assertIn("--confirm-acquisition-disabled", command)
            self.assertIn("--live-mode", command)
            return _FakeCompleted(0, stdout=json.dumps(evidence, sort_keys=True))

        code = StageBPreflight.evaluate(
            plan=_plan(),
            config_text=_config(),
            repo_root=REPO_ROOT,
            operator_ref="synthetic-change",
            now=NOW,
            preflight_env={"STRIPE_SECRET_KEY": SECRET_CANARY},
            runner=runner,
        )
        self.assertEqual(code, 0)

    def test_not_ready_fails_closed(self):
        evidence = _ready_evidence(ready_for_acquisition=False)

        def runner(command, **kwargs):
            return _FakeCompleted(1, stdout=json.dumps(evidence, sort_keys=True))

        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(),
                config_text=_config(),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                preflight_env={"STRIPE_SECRET_KEY": SECRET_CANARY},
                runner=runner,
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("ready_for_acquisition", stderr.getvalue())

    def test_missing_drain_fails_closed(self):
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(),
                config_text=_config(drain=None),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("STRIPE_DRAIN_STARTED_AT", stderr.getvalue())

    def test_malformed_drain_fails_closed(self):
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(),
                config_text=_config(drain="yesterday"),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())

    def test_too_recent_drain_fails_closed(self):
        recent = (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(),
                config_text=_config(drain=recent),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("24h05m", stderr.getvalue())

    def test_preflight_error_fails_closed(self):
        def runner(command, **kwargs):
            return _FakeCompleted(
                2, stdout="", stderr="Stripe activation preflight failed"
            )

        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(),
                config_text=_config(),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                preflight_env={"STRIPE_SECRET_KEY": SECRET_CANARY},
                runner=runner,
            )
        self.assertEqual(code, 2)
        self.assertIn("::error::", stderr.getvalue())
        self.assertIn("failed closed", stderr.getvalue())

    def test_secret_values_never_appear_in_output(self):
        def runner(command, **kwargs):
            return _FakeCompleted(
                2,
                stdout="",
                stderr=f"upstream echo {SECRET_CANARY} and {OP_CANARY}",
            )

        stdout = io.StringIO()
        stderr = io.StringIO()
        env = {
            "STRIPE_SECRET_KEY": SECRET_CANARY,
            "OP_SERVICE_ACCOUNT_TOKEN": OP_CANARY,
        }
        with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(),
                config_text=_config(),
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                preflight_env=env,
                runner=runner,
            )
        combined = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(code, 2)
        self.assertNotIn(SECRET_CANARY, combined)
        self.assertNotIn(OP_CANARY, combined)

    def test_mask_secrets_redacts_known_values(self):
        text = f"key={SECRET_CANARY}; token={OP_CANARY}"
        masked = StageBPreflight.mask_secrets(
            text,
            {
                "STRIPE_SECRET_KEY": SECRET_CANARY,
                "OP_SERVICE_ACCOUNT_TOKEN": OP_CANARY,
            },
        )
        self.assertNotIn(SECRET_CANARY, masked)
        self.assertNotIn(OP_CANARY, masked)
        self.assertIn("***", masked)

    def test_dry_run_command_never_includes_apply(self):
        command = StageBPreflight.build_dry_run_command(
            repo_root=REPO_ROOT,
            operator_ref="synthetic",
            drain_started_at=DRAIN_OLD,
        )
        self.assertNotIn("--apply", command)
        self.assertTrue(
            any(
                part.endswith("stripe_checkout_activation_preflight.py")
                for part in command
            )
        )


class EnvFormatAgreementTests(unittest.TestCase):
    """Weird .env shapes must not silently skip when plan after is true."""

    def test_trailing_comment_disagrees_with_plan_after_true(self):
        # Parser takes the whole RHS including the comment → not truthy "true".
        config = (
            "export STRIPE_BILLING_ENABLED=true # flip tonight\n"
            f"export STRIPE_DRAIN_STARTED_AT={DRAIN_OLD}\n"
        )
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(before="false", after="true"),
                config_text=config,
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("disagrees", stderr.getvalue())

    def test_indented_export_disagrees_with_plan_after_true(self):
        config = (
            "  export STRIPE_BILLING_ENABLED=true\n"
            f"export STRIPE_DRAIN_STARTED_AT={DRAIN_OLD}\n"
        )
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(before="false", after="true"),
                config_text=config,
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("disagrees", stderr.getvalue())

    def test_no_export_keyword_disagrees_with_plan_after_true(self):
        config = (
            f"STRIPE_BILLING_ENABLED=true\nexport STRIPE_DRAIN_STARTED_AT={DRAIN_OLD}\n"
        )
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = StageBPreflight.evaluate(
                plan=_plan(before="false", after="true"),
                config_text=config,
                repo_root=REPO_ROOT,
                operator_ref="synthetic-change",
                now=NOW,
                runner=lambda *a, **k: self.fail("preflight must not run"),
            )
        self.assertEqual(code, 2)
        self.assertIn("disagrees", stderr.getvalue())


class DrainTimeTests(unittest.TestCase):
    def test_missing_drain_time_fails(self):
        with self.assertRaisesRegex(StageBPreflightError, "STRIPE_DRAIN_STARTED_AT"):
            StageBPreflight.parse_drain_started_at("")

    def test_malformed_drain_time_fails(self):
        with self.assertRaisesRegex(StageBPreflightError, "ISO-8601"):
            StageBPreflight.parse_drain_started_at("not-a-timestamp")

    def test_timezone_naive_drain_time_fails(self):
        with self.assertRaisesRegex(StageBPreflightError, "timezone"):
            StageBPreflight.parse_drain_started_at("2026-01-01T00:00:00")

    def test_too_recent_drain_time_fails(self):
        started = StageBPreflight.parse_drain_started_at("2026-01-03T00:00:00Z")
        with self.assertRaisesRegex(StageBPreflightError, "24h05m"):
            StageBPreflight.require_drain_elapsed(started, now=NOW)


class ConfigParseTests(unittest.TestCase):
    def test_parse_config_exports_reads_billing_and_drain(self):
        flags = StageBPreflight.parse_config_exports(_config())
        self.assertEqual(flags["STRIPE_BILLING_ENABLED"], "true")
        self.assertEqual(flags["STRIPE_DRAIN_STARTED_AT"], DRAIN_OLD)

    def test_current_production_backend_keeps_billing_off(self):
        # Stage B flip: production config turns billing on with reviewed drain stamp.
        text = (REPO_ROOT / ".env.production.backend").read_text(encoding="utf-8")
        flags = StageBPreflight.parse_config_exports(text)
        self.assertEqual(flags.get("STRIPE_BILLING_ENABLED"), "true")
        self.assertEqual(flags.get("STRIPE_DRAIN_STARTED_AT"), "2026-12-11T14:38:11Z")
        self.assertIn("export STRIPE_DRAIN_STARTED_AT=2026-12-11T14:38:11Z", text)
        started = StageBPreflight.parse_drain_started_at(
            flags["STRIPE_DRAIN_STARTED_AT"]
        )
        self.assertEqual(started.year, 2026)
        self.assertEqual(started.month, 12)
        self.assertEqual(started.day, 11)
        self.assertIn("export PUBLIC_ONBOARDING_ENABLED=true", text)
        staging = (REPO_ROOT / ".env.staging.backend").read_text(encoding="utf-8")
        self.assertIn("export STRIPE_BILLING_ENABLED=false", staging)
        self.assertNotIn("PUBLIC_ONBOARDING_ENABLED", staging)
        self.assertNotIn("STRIPE_DRAIN_STARTED_AT", staging)


class PlanFixtureFileTests(unittest.TestCase):
    def test_fixture_false_to_true_is_stage_b(self):
        fixture = {
            "format_version": "1.2",
            "resource_changes": [
                {
                    "address": "azurerm_container_app.app",
                    "change": {
                        "actions": ["update"],
                        "before": _container_state("false"),
                        "after": _container_state("true"),
                    },
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stage_b_false_to_true.json"
            path.write_text(json.dumps(fixture), encoding="utf-8")
            plan = json.loads(path.read_text(encoding="utf-8"))
        before, after = StageBPreflight.api_billing_before_after(plan)
        self.assertTrue(
            StageBPreflight.is_stage_b(billing_before=before, billing_after=after)
        )


if __name__ == "__main__":
    unittest.main()
