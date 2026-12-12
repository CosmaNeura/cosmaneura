"""Deployment ownership for Stripe's acquisition and maintenance capabilities."""

import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _hcl_block(source: str, header: str) -> str:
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


def _shell_array(source: str, name: str) -> str:
    start = source.index(f"{name}=(")
    end = source.index("\n)", start)
    return source[start : end + 2]


def _shell_function(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    end = source.index("\n}", start)
    return source[start : end + 2]


def test_production_scopes_stripe_capabilities_to_api_and_worker() -> None:
    variables = _read("infra/variables.tf")
    common = _hcl_block(variables, 'variable "python_secret_vars"')
    billing = _hcl_block(variables, 'variable "python_billing_secret_vars"')
    api_only = _hcl_block(variables, 'variable "python_billing_api_only_secret_vars"')
    assert "STRIPE_SECRET_KEY" not in common
    assert billing.count("STRIPE_SECRET_KEY") == 1
    assert api_only.count("STRIPE_WEBHOOK_SECRET") == 1

    main = _read("infra/main.tf")
    api = _hcl_block(main, 'resource "azurerm_container_app" "app"')
    worker = _hcl_block(main, 'resource "azurerm_container_app" "worker"')
    assert api.count("var.python_billing_secret_vars") == 2
    assert api.count("var.python_billing_api_only_secret_vars") == 2
    assert worker.count("var.python_billing_secret_vars") == 2
    assert "python_billing_api_only_secret_vars" not in worker
    for workload in ("scheduler",):
        block = _hcl_block(main, f'resource "azurerm_container_app" "{workload}"')
        assert "python_billing" not in block

    migrations = _shell_function(_read("infra/deploy.sh"), "run_migrations")
    assert "STRIPE_SECRET_KEY" not in migrations
    assert "STRIPE_WEBHOOK_SECRET" not in migrations
    assert (
        'lower(try(data.external.secrets.result["STRIPE_LIVE_MODE"], "")) == "true"'
        in main
    )
    assert 'startswith(local.stripe_secret_key_value, "sk_live_")' in main
    assert 'startswith(local.stripe_secret_key_value, "rk_live_")' in main
    assert "stripe_configuration_error_message" in main
    assert "STRIPE_SECRET_KEY: missing field" in main
    assert "STRIPE_SECRET_KEY: wrong prefix" in main


def test_backend_envs_keep_acquisition_closed_and_resolve_vault_coordinates() -> None:
    for path in (".env.production.backend", ".env.staging.backend"):
        source = _read(path)
        assert "export STRIPE_INTEGRATION_ENABLED=true" in source
        assert "export STRIPE_API_VERSION=2025-09-30.clover" in source
        if path == ".env.production.backend":
            assert "export STRIPE_BILLING_ITEM_ID=bhwmie2die72oewt57waje4kmy" in source
            assert (
                "export STRIPE_PORTAL_CONFIGURATION_ID=bpc_1UkYxgIP9zoRZ9Y9TEU8uY8a"
                in source
            )
        else:
            assert "export STRIPE_BILLING_ITEM_ID=" in source
        for name in (
            "STRIPE_SECRET_KEY",
            "STRIPE_WEBHOOK_SECRET",
            "STRIPE_ACCOUNT_ID",
            "STRIPE_PRICE_ID",
            "STRIPE_MCD_PRICE_ID",
            "STRIPE_LEGACY_PRICE_IDS",
            "STRIPE_API_VERSION",
        ):
            assert f"export {name}=" in source
        assert "${STRIPE_BILLING_ITEM_ID}" in source
        assert "STRIPE_BILLING_ITEM_ID is required" in source

    staging = _read(".env.staging.backend")
    assert "export STRIPE_BILLING_ENABLED=false" in staging
    assert "PUBLIC_ONBOARDING_ENABLED" not in staging

    production = _read(".env.production.backend")
    assert "export STRIPE_BILLING_ENABLED=true" in production
    assert "export PUBLIC_ONBOARDING_ENABLED=true" in production
    billing_vars = _hcl_block(
        _read("infra/variables.tf"), 'variable "python_billing_public_vars"'
    )
    assert "PUBLIC_ONBOARDING_ENABLED" in billing_vars
    assert "STRIPE_BILLING_ENABLED" in billing_vars


@pytest.mark.parametrize("ambient_flag", ["true", "false", ""])
def test_staging_maintenance_configuration_overrides_ambient_billing_flags(
    ambient_flag: str,
) -> None:
    source = _read(".env.staging.backend")
    # Execute the actual billing section, with a recorder instead of 1Password.
    # No credentials, application imports, database or network calls occur.
    start = source.index("export STRIPE_INTEGRATION_ENABLED=")
    end = source.index("export SCRIBE_HANDOFF_ENABLED=", start)
    script = (
        """
set -eu
op_inject_source() { while IFS= read -r line; do printf '%s\\n' "$line"; done; }
"""
        + source[start:end]
        + """
printf 'flags=%s,%s,%s\\n' "$STRIPE_INTEGRATION_ENABLED" "$STRIPE_BILLING_ENABLED" "$STRIPE_LIVE_MODE"
printf 'item=%s\\n' "$STRIPE_BILLING_ITEM_ID"
printf 'secrets=%s,%s,%s,%s,%s\\n' "$STRIPE_SECRET_KEY" "$STRIPE_WEBHOOK_SECRET" "$STRIPE_ACCOUNT_ID" "$STRIPE_PRICE_ID" "$STRIPE_PORTAL_CONFIGURATION_ID"
"""
    )
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            "STRIPE_INTEGRATION_ENABLED": ambient_flag,
            "STRIPE_BILLING_ENABLED": ambient_flag,
            "STRIPE_LIVE_MODE": ambient_flag,
            "STRIPE_BILLING_ITEM_ID": "wrong-item",
            "STRIPE_SECRET_KEY": "sk_live_synthetic_ambient",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stderr == ""
    assert "flags=true,false,false\n" in result.stdout
    assert "item=6r5z4p4qzvluw7luh72zfbmbui\n" in result.stdout
    assert "secrets=,,,,\n" in result.stdout
    for field in (
        "secret-key",
        "webhook-secret",
        "account-id",
        "price-id",
        "portal-configuration-id",
    ):
        assert (
            result.stdout.count(
                f"op://${{OP_STAGING_VAULT_UID}}/${{STRIPE_BILLING_ITEM_ID}}/{field}"
            )
            == 1
        )
    # Billing stays off in the reviewed staging source: do not inject acquisition
    # price fields while STRIPE_BILLING_ENABLED=false.
    for field in ("mcd-price-id", "legacy-price-ids"):
        assert (
            f"op://${{OP_STAGING_VAULT_UID}}/${{STRIPE_BILLING_ITEM_ID}}/{field}"
            not in result.stdout
        )
    assert "sk_live_synthetic_ambient" not in result.stdout


def test_staging_injects_acquisition_price_ids_only_when_billing_is_enabled() -> None:
    source = _read(".env.staging.backend")
    start = source.index("export STRIPE_INTEGRATION_ENABLED=")
    end = source.index("export SCRIBE_HANDOFF_ENABLED=", start)
    # Flip only the billing flag in a synthetic copy; mock op, no vault access.
    section = source[start:end].replace(
        "export STRIPE_BILLING_ENABLED=false",
        "export STRIPE_BILLING_ENABLED=true",
        1,
    )
    script = (
        """
set -eu
op_inject_source() { while IFS= read -r line; do printf '%s\\n' "$line"; done; }
"""
        + section
        + """
printf 'flags=%s,%s\\n' "$STRIPE_INTEGRATION_ENABLED" "$STRIPE_BILLING_ENABLED"
"""
    )
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        env={"PATH": "/bin:/usr/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stderr == ""
    assert "flags=true,true\n" in result.stdout
    for field in ("mcd-price-id", "legacy-price-ids"):
        assert (
            result.stdout.count(
                f"op://${{OP_STAGING_VAULT_UID}}/${{STRIPE_BILLING_ITEM_ID}}/{field}"
            )
            == 1
        )


def test_staging_deploy_requires_acquisition_price_ids_only_when_billing_enabled() -> (
    None
):
    deploy = _read("infra-staging/deploy.sh")
    start = deploy.index('if [[ "$STRIPE_INTEGRATION_ENABLED" == "true" ]]; then')
    # Include the nested billing-on require block that follows the integration checks.
    end = deploy.index(
        "\nfi\n", deploy.index("STRIPE_MCD_PRICE_ID has an invalid shape.")
    )
    block = deploy[start : end + len("\nfi\n")]
    base = {
        "STRIPE_INTEGRATION_ENABLED": "true",
        "STRIPE_BILLING_ENABLED": "false",
        "STRIPE_LIVE_MODE": "false",
        "STRIPE_SECRET_KEY": "sk_test_synthetic",
        "STRIPE_WEBHOOK_SECRET": "whsec_synthetic",
        "STRIPE_ACCOUNT_ID": "acct_synthetic",
        "STRIPE_PRICE_ID": "price_synthetic",
        "STRIPE_PORTAL_CONFIGURATION_ID": "bpc_synthetic",
        "STRIPE_API_VERSION": "2025-09-30.clover",
    }

    def run(env_json: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", "-c", block],
            env={
                "PATH": "/bin:/usr/bin",
                "ENV_JSON": json.dumps(env_json),
                "STRIPE_INTEGRATION_ENABLED": env_json["STRIPE_INTEGRATION_ENABLED"],
                "STRIPE_BILLING_ENABLED": env_json["STRIPE_BILLING_ENABLED"],
            },
            capture_output=True,
            text=True,
            check=False,
        )

    # Billing off: missing acquisition price IDs are accepted.
    off = run(base)
    assert off.returncode == 0, off.stdout + off.stderr

    missing = run({**base, "STRIPE_BILLING_ENABLED": "true"})
    assert missing.returncode != 0
    assert "STRIPE_MCD_PRICE_ID is required when Stripe billing is enabled." in (
        missing.stdout + missing.stderr
    )

    empty_mcd = run(
        {
            **base,
            "STRIPE_BILLING_ENABLED": "true",
            "STRIPE_MCD_PRICE_ID": "",
            "STRIPE_LEGACY_PRICE_IDS": "price_legacy_synthetic",
        }
    )
    assert empty_mcd.returncode != 0
    assert "STRIPE_MCD_PRICE_ID is required when Stripe billing is enabled." in (
        empty_mcd.stdout + empty_mcd.stderr
    )

    empty_legacy = run(
        {
            **base,
            "STRIPE_BILLING_ENABLED": "true",
            "STRIPE_MCD_PRICE_ID": "price_mcd_synthetic",
            "STRIPE_LEGACY_PRICE_IDS": "",
        }
    )
    assert empty_legacy.returncode != 0
    assert "STRIPE_LEGACY_PRICE_IDS is required when Stripe billing is enabled." in (
        empty_legacy.stdout + empty_legacy.stderr
    )

    bad_shape = run(
        {
            **base,
            "STRIPE_BILLING_ENABLED": "true",
            "STRIPE_MCD_PRICE_ID": "not_a_price_id",
            "STRIPE_LEGACY_PRICE_IDS": "price_legacy_synthetic",
        }
    )
    assert bad_shape.returncode != 0
    assert "STRIPE_MCD_PRICE_ID has an invalid shape." in (
        bad_shape.stdout + bad_shape.stderr
    )

    ok = run(
        {
            **base,
            "STRIPE_BILLING_ENABLED": "true",
            "STRIPE_MCD_PRICE_ID": "price_mcd_synthetic",
            "STRIPE_LEGACY_PRICE_IDS": "price_legacy_synthetic",
        }
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr


def test_production_env_and_deploy_paths_are_untouched_by_staging_billing_gate() -> (
    None
):
    production = _read(".env.production.backend")
    integration = production[production.index("STRIPE_BILLING_ITEM_ID is required") :]
    integration = integration[integration.index("op_inject_source <<'EOF'") :]
    integration = integration[: integration.index("\nEOF\n")]
    assert "mcd-price-id" in integration
    assert "legacy-price-ids" in integration
    # Production still injects both inside the integration block with no billing gate.
    assert "STRIPE_BILLING_ENABLED" not in integration
    production_deploy = _read("infra/deploy.sh")
    assert "is required when Stripe billing is enabled" not in production_deploy


def test_staging_deploy_owns_and_revokes_exact_stripe_scope() -> None:
    deploy = _read("infra-staging/deploy.sh")
    common = _shell_array(deploy, "COMMON_SECRET_VARS")
    assert "STRIPE_SECRET_KEY" not in common
    assert "STRIPE_WEBHOOK_SECRET" not in common
    assert _shell_array(deploy, "BILLING_SECRET_VARS").count("STRIPE_SECRET_KEY") == 1
    assert (
        _shell_array(deploy, "BILLING_API_ONLY_SECRET_VARS").count(
            "STRIPE_WEBHOOK_SECRET"
        )
        == 1
    )
    assert 'WORKER_CONTAINER="cosmaneura-staging-worker"' in deploy
    assert 'billing_workload_for "$container_name"' in deploy
    assert 'container_secret_vars+=("${BILLING_SECRET_VARS[@]}")' in deploy
    assert 'container_secret_vars+=("${BILLING_API_ONLY_SECRET_VARS[@]}")' in deploy
    assert "STRIPE_SECRET_KEY" not in _shell_function(deploy, "run_migrations")
    assert "STRIPE_WEBHOOK_SECRET" not in _shell_function(deploy, "run_migrations")
    assert "--remove-env-vars" in deploy
    assert "remove_unowned_billing_secrets" in deploy
    assert "stripe-secret-key" in deploy
    assert "stripe-webhook-secret" in deploy
    assert "STAGING_WORKER_COMMAND=" in deploy
    assert "SCHEDULER_COMMAND=" in deploy
    assert "--beat --scheduler redbeat.RedBeatScheduler" not in deploy
    assert 'update_args+=(--args "$STAGING_WORKER_COMMAND")' in deploy
    assert 'update_args+=(--args "$SCHEDULER_COMMAND")' in deploy
    assert "Staging Stripe mode must remain explicitly false" in deploy
    assert "rk_test_" in deploy
    forced_false = next(
        line.split('"')[1].split()
        for line in _shell_function(deploy, "build_configuration_evidence").splitlines()
        if line.startswith("forced_false =")
    )
    assert "STRIPE_LIVE_MODE" in forced_false
    assert "STRIPE_INTEGRATION_ENABLED" not in forced_false
    assert "STRIPE_BILLING_ENABLED" not in forced_false


def test_staging_stripe_flags_are_never_inherited_from_the_operator_shell() -> None:
    # direnv exports only values that differ from its environment. An inherited
    # Stripe flag equal to the reviewed value would drop out of the export and
    # the deploy would fall back to false.
    recipes = _read("just/direnv.just")
    start = recipes.index("@direnv_export target")
    recipe = recipes[start : recipes.index("\n@", start + 1)]
    assert "env -i " in recipe
    assert "STRIPE_" not in recipe


def test_portal_configuration_is_resolved_only_with_the_integration() -> None:
    production = _read(".env.production.backend")
    assert (
        "export STRIPE_PORTAL_CONFIGURATION_ID=bpc_1UkYxgIP9zoRZ9Y9TEU8uY8a\n"
        in production
    )
    production_integration = production[
        production.index("STRIPE_BILLING_ITEM_ID is required") :
    ]
    production_integration = production_integration[
        production_integration.index("op_inject_source <<'EOF'") :
    ]
    production_integration = production_integration[
        : production_integration.index("\nEOF\n")
    ]
    assert "portal-configuration-id" not in production_integration
    assert "STRIPE_PORTAL_CONFIGURATION_ID" not in production_integration

    staging = _read(".env.staging.backend")
    assert staging.count("export STRIPE_PORTAL_CONFIGURATION_ID=\n") == 1
    staging_integration = staging[staging.index("STRIPE_BILLING_ITEM_ID is required") :]
    staging_integration = staging_integration[
        staging_integration.index("op_inject_source <<'EOF'") :
    ]
    staging_integration = staging_integration[: staging_integration.index("\nEOF\n")]
    assert (
        "export STRIPE_PORTAL_CONFIGURATION_ID="
        "'op://${OP_STAGING_VAULT_UID}/${STRIPE_BILLING_ITEM_ID}/portal-configuration-id'"
    ) in staging_integration


def test_portal_configuration_is_scoped_like_other_billing_settings() -> None:
    for path in ("infra/variables.tf", "infra-staging/variables.tf"):
        variables = _read(path)
        billing = _hcl_block(variables, 'variable "python_billing_public_vars"')
        public = _hcl_block(variables, 'variable "python_public_vars"')
        assert billing.count('"STRIPE_PORTAL_CONFIGURATION_ID"') == 1
        assert "STRIPE_PORTAL_CONFIGURATION_ID" not in public

    deploy = _read("infra-staging/deploy.sh")
    assert (
        _shell_array(deploy, "BILLING_PUBLIC_VARS").count(
            "STRIPE_PORTAL_CONFIGURATION_ID"
        )
        == 1
    )
    public = deploy[deploy.index("\nPUBLIC_VARS=(") :]
    assert "STRIPE_PORTAL_CONFIGURATION_ID" not in public[: public.index("\n)")]


def test_integration_requires_pinned_portal_configuration_shape() -> None:
    main = _read("infra/main.tf")
    assert 'startswith(local.stripe_portal_configuration_id_value, "bpc_")' in main
    assert "STRIPE_PORTAL_CONFIGURATION_ID: wrong prefix" in main

    deploy = _read("infra-staging/deploy.sh")
    assert '"STRIPE_PORTAL_CONFIGURATION_ID": ("bpc_",),' in deploy
    required = deploy[deploy.index("\tfor var in STRIPE_SECRET_KEY") :]
    assert "STRIPE_PORTAL_CONFIGURATION_ID" in required[: required.index("; do")]
    assert '"STRIPE_PORTAL_CONFIGURATION_ID:bpc_"' in deploy
