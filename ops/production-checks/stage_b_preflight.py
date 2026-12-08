"""Fail-closed Stage B Stripe checkout-drain gate for the production Plan.

When reviewed production config turns Stripe acquisition on
(``STRIPE_BILLING_ENABLED=true``), Plan must prove the checkout-session drain
is complete before Apply can proceed. This module only runs
``scripts/stripe_checkout_activation_preflight.py`` in dry-run; it never
passes ``--apply``, never expires sessions, and never prints secret values.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

# Keep in lockstep with scripts/stripe_checkout_activation_preflight.py.
MINIMUM_DRAIN = timedelta(hours=24, minutes=5)
API_APP_ADDRESS = "azurerm_container_app.app"
BILLING_ENV_NAME = "STRIPE_BILLING_ENABLED"
DRAIN_ENV_NAME = "STRIPE_DRAIN_STARTED_AT"
PREFLIGHT_RELATIVE = Path("scripts") / "stripe_checkout_activation_preflight.py"
CONFIG_RELATIVE = Path(".env.production.backend")
EXPORT_FLAG_RE = re.compile(
    rf"^export\s+({BILLING_ENV_NAME}|{DRAIN_ENV_NAME})=(.*)$",
    re.MULTILINE,
)
SECRET_ENV_NAMES = frozenset(
    {
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "OP_SERVICE_ACCOUNT_TOKEN",
        "RECALL_WEBHOOK_SECRET",
        "ARM_CLIENT_ID",
        "ARM_CLIENT_SECRET",
        "CLERK_PRIVATE_KEY",
        "DATABASE_URL",
        "POSTGRES_PASSWORD",
    }
)


class StageBPreflightError(RuntimeError):
    """Sanitized Stage B gate failure; message must never contain secrets."""


class StageBPreflight:
    """Static helpers for detecting Stage B and failing closed on drain readiness."""

    @staticmethod
    def is_truthy(value: Any) -> bool:
        return str(value or "").strip().lower() == "true"

    @staticmethod
    def mask_secrets(text: str, secrets: Mapping[str, str] | None = None) -> str:
        """Return text with known secret values replaced by a fixed mask."""
        masked = text
        values: list[str] = []
        for name, value in (secrets or {}).items():
            if name in SECRET_ENV_NAMES and isinstance(value, str) and value.strip():
                values.append(value)
        for name in SECRET_ENV_NAMES:
            ambient = os.environ.get(name, "")
            if ambient.strip():
                values.append(ambient)
        # Longest first so overlapping fragments mask completely.
        for value in sorted(set(values), key=len, reverse=True):
            if len(value) < 8:
                continue
            masked = masked.replace(value, "***")
        return masked

    @staticmethod
    def parse_config_exports(config_text: str) -> dict[str, str]:
        """Parse non-secret Stage B flags from the reviewed env file text."""
        found: dict[str, str] = {}
        for match in EXPORT_FLAG_RE.finditer(config_text):
            raw = match.group(2).strip()
            if (raw.startswith("'") and raw.endswith("'")) or (
                raw.startswith('"') and raw.endswith('"')
            ):
                raw = raw[1:-1]
            found[match.group(1)] = raw
        return found

    @staticmethod
    def _env_value_from_container_state(state: Any, name: str) -> str | None:
        if not isinstance(state, dict):
            return None
        template = state.get("template")
        if not isinstance(template, list):
            return None
        for entry in template:
            if not isinstance(entry, dict):
                continue
            containers = entry.get("container")
            if not isinstance(containers, list):
                continue
            for container in containers:
                if not isinstance(container, dict):
                    continue
                env_rows = container.get("env")
                if not isinstance(env_rows, list):
                    continue
                for row in env_rows:
                    if not isinstance(row, dict):
                        continue
                    if row.get("name") == name:
                        value = row.get("value")
                        if value is None:
                            return None
                        return str(value)
        return None

    @staticmethod
    def api_billing_before_after(
        plan: Mapping[str, Any],
    ) -> tuple[str | None, str | None]:
        """Return API container STRIPE_BILLING_ENABLED before/after from plan JSON."""
        before: str | None = None
        after: str | None = None
        for resource in plan.get("resource_changes") or []:
            if not isinstance(resource, dict):
                continue
            if resource.get("address") != API_APP_ADDRESS:
                continue
            change = resource.get("change")
            if not isinstance(change, dict):
                continue
            before = StageBPreflight._env_value_from_container_state(
                change.get("before"), BILLING_ENV_NAME
            )
            after = StageBPreflight._env_value_from_container_state(
                change.get("after"), BILLING_ENV_NAME
            )
            break
        return before, after

    @staticmethod
    def is_stage_b(
        *,
        config_billing_enabled: bool,
        billing_before: str | None,
        billing_after: str | None,
    ) -> bool:
        """True when reviewed config enables billing and Plan would leave it on.

        Primary case: config true and API env flips false→true.
        Later plans: config true and billing remains/is true (including when the
        API app is absent from resource_changes because nothing about it drifts).
        """
        if not config_billing_enabled:
            return False
        if billing_after is not None:
            return StageBPreflight.is_truthy(billing_after)
        if billing_before is not None:
            return StageBPreflight.is_truthy(billing_before)
        # Config says acquisition is on and the plan does not show the API app
        # flipping off — treat as a later Stage B plan.
        return True

    @staticmethod
    def parse_drain_started_at(value: str) -> datetime:
        text = (value or "").strip()
        if not text:
            raise StageBPreflightError(
                f"{DRAIN_ENV_NAME} is required for Stage B and must be an ISO-8601 timestamp"
            )
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise StageBPreflightError(
                f"{DRAIN_ENV_NAME} must be a valid ISO-8601 timestamp"
            ) from exc
        if parsed.tzinfo is None:
            raise StageBPreflightError(
                f"{DRAIN_ENV_NAME} must include a timezone offset or Z"
            )
        return parsed.astimezone(UTC)

    @staticmethod
    def require_drain_elapsed(drain_started_at: datetime, *, now: datetime) -> None:
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        else:
            now = now.astimezone(UTC)
        elapsed = now - drain_started_at
        if elapsed < MINIMUM_DRAIN:
            raise StageBPreflightError(
                f"{DRAIN_ENV_NAME} must be at least 24h05m before Plan "
                f"(need {MINIMUM_DRAIN}; elapsed {elapsed})"
            )

    @staticmethod
    def build_dry_run_command(
        *,
        repo_root: Path,
        operator_ref: str,
        drain_started_at: str,
        live_mode: bool = True,
    ) -> list[str]:
        script = repo_root / PREFLIGHT_RELATIVE
        command = [
            sys.executable,
            str(script),
            "--operator-ref",
            operator_ref,
            "--drain-started-at",
            drain_started_at,
            "--confirm-acquisition-disabled",
            "--confirm-old-code-stopped",
            "--confirm-price-inventory-complete",
        ]
        if live_mode:
            command.append("--live-mode")
        if "--apply" in command:
            raise StageBPreflightError("Stage B preflight refused an apply argv")
        return command

    @staticmethod
    def run_dry_run_preflight(
        *,
        repo_root: Path,
        operator_ref: str,
        drain_started_at: str,
        env: Mapping[str, str],
        live_mode: bool = True,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Invoke the standalone Stripe preflight in dry-run only."""
        command = StageBPreflight.build_dry_run_command(
            repo_root=repo_root,
            operator_ref=operator_ref,
            drain_started_at=drain_started_at,
            live_mode=live_mode,
        )
        run = runner or subprocess.run
        completed = run(
            command,
            cwd=str(repo_root),
            env=dict(env),
            capture_output=True,
            text=True,
            check=False,
        )
        stdout = StageBPreflight.mask_secrets(completed.stdout or "", env)
        stderr = StageBPreflight.mask_secrets(completed.stderr or "", env)
        if completed.returncode not in (0, 1):
            raise StageBPreflightError(
                "Stripe checkout activation preflight failed closed "
                f"(exit {completed.returncode})"
            )
        line = stdout.strip().splitlines()[-1] if stdout.strip() else ""
        try:
            evidence = json.loads(line)
        except json.JSONDecodeError as exc:
            raise StageBPreflightError(
                "Stripe checkout activation preflight returned non-JSON evidence"
            ) from exc
        if not isinstance(evidence, dict):
            raise StageBPreflightError(
                "Stripe checkout activation preflight returned an invalid evidence shape"
            )
        if stderr.strip():
            # Keep operator diagnostics without secret values.
            print(stderr, file=sys.stderr)
        return evidence

    @staticmethod
    def require_ready(evidence: Mapping[str, Any]) -> None:
        if evidence.get("ready_for_acquisition") is not True:
            raise StageBPreflightError(
                "Stage B checkout drain preflight is not ready_for_acquisition"
            )

    @staticmethod
    def evaluate(
        *,
        plan: Mapping[str, Any],
        config_text: str,
        repo_root: Path,
        operator_ref: str,
        now: datetime | None = None,
        preflight_env: Mapping[str, str] | None = None,
        runner: Any = None,
        live_mode: bool = True,
    ) -> int:
        """Return 0 when skipped or ready; raise/print ::error:: and return 2 on refuse."""
        flags = StageBPreflight.parse_config_exports(config_text)
        config_billing = StageBPreflight.is_truthy(flags.get(BILLING_ENV_NAME))
        before, after = StageBPreflight.api_billing_before_after(plan)
        if not StageBPreflight.is_stage_b(
            config_billing_enabled=config_billing,
            billing_before=before,
            billing_after=after,
        ):
            print(
                "Stage B Stripe checkout drain preflight skipped: "
                f"{BILLING_ENV_NAME} is not enabling acquisition on this Plan."
            )
            return 0

        print(
            "Stage B detected: reviewed config enables Stripe acquisition; "
            "running checkout drain preflight in dry-run only."
        )
        try:
            drain_raw = flags.get(DRAIN_ENV_NAME, "")
            drain_started = StageBPreflight.parse_drain_started_at(drain_raw)
            StageBPreflight.require_drain_elapsed(
                drain_started, now=now or datetime.now(UTC)
            )
            env = dict(preflight_env or os.environ)
            evidence = StageBPreflight.run_dry_run_preflight(
                repo_root=repo_root,
                operator_ref=operator_ref,
                drain_started_at=drain_started.isoformat().replace("+00:00", "Z"),
                env=env,
                live_mode=live_mode,
                runner=runner,
            )
            StageBPreflight.require_ready(evidence)
        except StageBPreflightError as exc:
            message = StageBPreflight.mask_secrets(str(exc), preflight_env)
            print(f"::error::{message}", file=sys.stderr)
            return 2
        except Exception:
            print(
                "::error::Stage B checkout drain preflight failed closed",
                file=sys.stderr,
            )
            return 2

        # Aggregate, non-secret readiness only.
        print(
            "Stage B checkout drain preflight ready_for_acquisition=true "
            f"(drain_satisfied={evidence.get('drain_satisfied')}, "
            f"eligible={evidence.get('eligible_cosmaneura_open_sessions')}, "
            f"ambiguous={evidence.get('ambiguous_cosmaneura_open_sessions')})"
        )
        return 0


def _load_config_text(repo_root: Path) -> str:
    path = repo_root / CONFIG_RELATIVE
    return path.read_text(encoding="utf-8")


def _resolve_preflight_env(repo_root: Path) -> dict[str, str]:
    """Resolve production backend env through the existing direnv + OP token path."""
    completed = subprocess.run(
        ["just", "direnv_export", str(CONFIG_RELATIVE)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        env=os.environ.copy(),
    )
    if completed.returncode != 0:
        stderr = StageBPreflight.mask_secrets(completed.stderr or "")
        raise StageBPreflightError(
            "Could not resolve production backend configuration for Stage B "
            f"(direnv_export exit {completed.returncode})"
            + (f": {stderr.strip()}" if stderr.strip() else "")
        )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise StageBPreflightError(
            "direnv_export returned non-JSON production configuration"
        ) from exc
    if not isinstance(payload, dict):
        raise StageBPreflightError(
            "direnv_export returned an invalid configuration shape"
        )
    merged = os.environ.copy()
    for key, value in payload.items():
        if isinstance(key, str) and isinstance(value, str):
            merged[key] = value
    return merged


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parents[2]),
        help="Repository root containing .env.production.backend and scripts/",
    )
    parser.add_argument(
        "--operator-ref",
        required=True,
        help="Non-secret change reference recorded in preflight evidence",
    )
    parser.add_argument(
        "--plan-json",
        help="Path to tofu show -json output; defaults to stdin",
    )
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    try:
        if args.plan_json:
            plan = json.loads(Path(args.plan_json).read_text(encoding="utf-8"))
        else:
            plan = json.load(sys.stdin)
    except (OSError, json.JSONDecodeError, UnicodeError):
        print("::error::Could not read OpenTofu plan JSON for Stage B", file=sys.stderr)
        return 2
    if not isinstance(plan, dict):
        print("::error::OpenTofu plan JSON has an invalid shape", file=sys.stderr)
        return 2

    try:
        config_text = _load_config_text(repo_root)
    except OSError:
        print(
            "::error::Could not read reviewed production backend configuration",
            file=sys.stderr,
        )
        return 2

    flags = StageBPreflight.parse_config_exports(config_text)
    before, after = StageBPreflight.api_billing_before_after(plan)
    stage_b = StageBPreflight.is_stage_b(
        config_billing_enabled=StageBPreflight.is_truthy(flags.get(BILLING_ENV_NAME)),
        billing_before=before,
        billing_after=after,
    )
    preflight_env: Mapping[str, str] | None = None
    if stage_b:
        try:
            preflight_env = _resolve_preflight_env(repo_root)
        except StageBPreflightError as exc:
            print(f"::error::{StageBPreflight.mask_secrets(str(exc))}", file=sys.stderr)
            return 2

    return StageBPreflight.evaluate(
        plan=plan,
        config_text=config_text,
        repo_root=repo_root,
        operator_ref=args.operator_ref.strip(),
        preflight_env=preflight_env,
        live_mode=True,
    )


if __name__ == "__main__":
    raise SystemExit(main())
