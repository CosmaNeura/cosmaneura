"""ACCOUNT_SELF_DELETE_ENABLED: staging ON + production API-only ON wiring."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLAG = "ACCOUNT_SELF_DELETE_ENABLED"


def _read(path: str) -> str:
    return (ROOT / path).read_text()


def _shell_array(source: str, name: str) -> list[str]:
    start = source.index(f"\n{name}=(") + 1
    end = source.index("\n)", start)
    body = source[start:end]
    return [
        token
        for line in body.splitlines()
        for token in line.replace("(", " ").replace(")", " ").split()
        if token and not token.startswith("#")
    ]


def _hcl_default_list(variables: str, name: str) -> str:
    block = variables.split(f'variable "{name}" {{', 1)[1]
    return block.split("validation {", 1)[0] if "validation {" in block else block


def test_account_self_delete_is_on_in_staging_non_secret_config_only() -> None:
    staging = _read(".env.staging.backend")
    assert f"export {FLAG}=true" in staging

    shared = _read(".env.shared")
    assert FLAG not in shared


def test_account_self_delete_is_on_in_production_non_secret_config() -> None:
    production = _read(".env.production.backend")
    assert f"export {FLAG}=true" in production


def test_account_self_delete_is_api_only_public_runtime_staging() -> None:
    deploy = _read("infra-staging/deploy.sh")
    assert FLAG in _shell_array(deploy, "ACCOUNT_SELF_DELETE_API_ONLY_PUBLIC_VARS")
    assert FLAG not in _shell_array(deploy, "PUBLIC_VARS")
    assert (
        'container_public_vars+=("${ACCOUNT_SELF_DELETE_API_ONLY_PUBLIC_VARS[@]}")'
        in deploy
    )


def test_account_self_delete_is_api_only_public_runtime_production() -> None:
    variables = _read("infra/variables.tf")
    api_only_public = _hcl_default_list(variables, "python_api_only_public_vars")
    public = _hcl_default_list(variables, "python_public_vars")
    billing_public = _hcl_default_list(variables, "python_billing_public_vars")
    assert api_only_public.count(f'"{FLAG}"') == 1
    assert f'"{FLAG}"' not in public
    assert f'"{FLAG}"' not in billing_public

    main = _read("infra/main.tf")
    app = main.split('resource "azurerm_container_app" "app" {', 1)[1].split(
        '\nresource "', 1
    )[0]
    worker = main.split('resource "azurerm_container_app" "worker" {', 1)[1].split(
        '\nresource "', 1
    )[0]
    scheduler = main.split('resource "azurerm_container_app" "scheduler" {', 1)[
        1
    ].split('\nresource "', 1)[0]
    assert "for_each = var.python_api_only_public_vars" in app
    assert "python_api_only_public_vars" not in worker
    assert "python_api_only_public_vars" not in scheduler
