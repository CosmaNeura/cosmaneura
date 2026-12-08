"""Production wiring for ZOOM_PROD_EXTRA_EMAIL_DIGESTS (CTO-24 Zoom restore).

Pins that production restores exactly six of the eight runbook accounts, as
one-way digests, and that the setting reaches the API, worker and scheduler.
Runbook positions 1 and 4 are held. Only digests appear here; no addresses.
Reads source text and loads one stdlib-only module, so it needs no Core startup.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SETTING = "ZOOM_PROD_EXTRA_EMAIL_DIGESTS"
OWNER_DIGEST = "98b2d6355547e19446f010500cfb3df8ce41f89f7df64c885422a9cca7303971"
RESTORED_RUNBOOK_POSITIONS = (2, 3, 5, 6, 7, 8)
HELD_RUNBOOK_POSITIONS = (1, 4)

_spec = importlib.util.spec_from_file_location(
    "email_allowlist_for_zoom_prod_extra", ROOT / "app/services/email_allowlist.py"
)
assert _spec and _spec.loader
email_allowlist = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(email_allowlist)


class ZoomProdExtraSources:
    @staticmethod
    def read(path: str) -> str:
        return (ROOT / path).read_text(encoding="utf-8")

    @staticmethod
    def hcl_block(source: str, header: str) -> str:
        start = source.index(header)
        opening = source.index("{", start)
        depth = 0
        for offset, character in enumerate(source[opening:], start=opening):
            if character == "{":
                depth += 1
            elif character == "}":
                depth -= 1
                if depth == 0:
                    return source[start : offset + 1]
        raise AssertionError(f"unterminated HCL block: {header}")

    @staticmethod
    def production_raw_value() -> str:
        lines = re.findall(
            rf"^export {SETTING}=(.*)$",
            ZoomProdExtraSources.read(".env.production.backend"),
            re.M,
        )
        assert len(lines) == 1, "the setting must be exported exactly once"
        return lines[0]

    @staticmethod
    def runbook_restore_value() -> list[str]:
        text = ZoomProdExtraSources.read("docs/ZOOM_BOT_ALLOWLIST_TEST_WINDOW.md")
        block = text.split("<!-- restore-value:start -->")[1].split(
            "<!-- restore-value:end -->"
        )[0]
        match = re.search(rf"^export {SETTING}=(\S+)$", block, re.M)
        assert match
        return match.group(1).split(",")

    @staticmethod
    def web_prod_digests() -> set[str]:
        body = re.search(
            r"const PROD_BETA_EMAIL_DIGESTS[^=]*=\s*new Set\(\[(.*?)\]\)",
            ZoomProdExtraSources.read("web/app/utils/beta-access.ts"),
            re.S,
        )
        assert body
        return set(re.findall(r'"([0-9a-f]{64})"', body.group(1)))


def test_production_value_parses_like_the_app_so_startup_cannot_fail() -> None:
    raw = ZoomProdExtraSources.production_raw_value()
    assert raw == raw.strip() and "@" not in raw and '"' not in raw
    entries = raw.split(",")
    parsed = email_allowlist.parse_digest_list(raw)
    assert len(entries) == 6 and len(parsed) == 6


def test_production_restores_exactly_runbook_positions_2_3_5_6_7_8() -> None:
    runbook = ZoomProdExtraSources.runbook_restore_value()
    assert len(runbook) == 8
    production = ZoomProdExtraSources.production_raw_value().split(",")
    assert production == [runbook[p - 1] for p in RESTORED_RUNBOOK_POSITIONS]
    for position in HELD_RUNBOOK_POSITIONS:
        assert runbook[position - 1] not in production


def test_restored_digests_are_existing_web_pilots_and_not_the_owner() -> None:
    production = set(ZoomProdExtraSources.production_raw_value().split(","))
    assert production <= ZoomProdExtraSources.web_prod_digests()
    assert OWNER_DIGEST not in production


def test_setting_is_public_config_on_api_worker_and_scheduler_only() -> None:
    variables = ZoomProdExtraSources.read("infra/variables.tf")
    public = ZoomProdExtraSources.hcl_block(variables, 'variable "python_public_vars"')
    assert public.count(f'"{SETTING}"') == 1
    for name in (
        "python_secret_vars",
        "python_api_only_secret_vars",
        "python_billing_public_vars",
    ):
        block = ZoomProdExtraSources.hcl_block(variables, f'variable "{name}"')
        assert SETTING not in block, name

    main = ZoomProdExtraSources.read("infra/main.tf")
    for workload in ("app", "worker", "scheduler"):
        block = ZoomProdExtraSources.hcl_block(
            main, f'resource "azurerm_container_app" "{workload}"'
        )
        assert "var.python_public_vars" in block, workload

    deploy = ZoomProdExtraSources.read("infra/deploy.sh")
    assert SETTING not in deploy, "the migration job does not need the setting"


def test_secretless_plan_stubs_declare_the_setting_once_per_secret_map() -> None:
    source = ZoomProdExtraSources.read("infra/tests/secretless_plan.tftest.hcl")
    secret_overrides = [
        ZoomProdExtraSources.hcl_block(source[match.start() :], "override_data")
        for match in re.finditer(r"^[ \t]*override_data\s*\{", source, re.M)
    ]
    secret_overrides = [
        block
        for block in secret_overrides
        if re.search(r"^\s*target\s*=\s*data\.external\.secrets\s*$", block, re.M)
    ]
    assert len(secret_overrides) == 2
    for block in secret_overrides:
        assert re.findall(rf"^\s*{SETTING}\s*=\s*(.*)$", block, re.M) == ['""']


def test_staging_does_not_get_the_production_setting() -> None:
    assert SETTING not in ZoomProdExtraSources.read(".env.staging.backend")
    assert SETTING not in ZoomProdExtraSources.read("infra-staging/variables.tf")
