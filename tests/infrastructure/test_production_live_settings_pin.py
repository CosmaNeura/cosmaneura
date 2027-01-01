"""Drift guard for the T-CORE-PIN production live settings pin.

Uses the names-only live fixture (no values) and asserts Terraform still
projects every live name, keeps the reviewed false flags, and keeps the
pinned JSON/timeout contracts parseable. No tautologies.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INFRA = ROOT / "infra"
PIN_TF = INFRA / "production_live_settings.tf"
MAIN_TF = INFRA / "main.tf"
ACTIVATION_TF = INFRA / "scribe_activation_rollout.tf"
CANCELLATION_TF = INFRA / "scribe_cancellation_rollout.tf"
NATIVE_TF = INFRA / "scribe_native_rollout.tf"
BUNDLE_TF = INFRA / "scribe_core_bundle.tf"
SESSION_PREP_TF = INFRA / "session_prep_rollout.tf"
CORE_CAB_TF = INFRA / "core_cab_runtime.tf"
VARIABLES_TF = INFRA / "variables.tf"
SESSION_PREP_TFVARS = INFRA / "session-prep.production.tfvars"
PRODUCTION_PLAN_WORKFLOW = (
    ROOT / ".github" / "workflows" / "infra_production_plan_local.yml"
)
SECRETLESS = INFRA / "tests" / "secretless_plan.tftest.hcl"
NAMES_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "production_live_env_names.json"
)

LIVE_ACTIVATION_PRACTICE_REFS = (
    "practice_01m0mg457ee8yv9bjcsna486rw,"
    "practice_01m0n3ttp2f3qajvy80m2ysd5v,"
    "practice_01m0n4s5xve23vx0cn34gebv8j,"
    "practice_01m4xph6ykep2syf90mc9xqfs0,"
    "practice_01m6f26q7eegeadc5w29cbbphm,"
    "practice_01m9v9nsc6fgxrgv0t1sdcv8y1,"
    "practice_01m9x3dzrcfd1b96rapebe8vd2,"
    "practice_01ma0ceew0e6hvdq6vrjej845n"
)

FALSE_NATIVE_FLAGS = (
    "capture_long_visits_enabled",
    "capture_recovery_enabled",
    "capture_source_enabled",
    "capture_working_transcripts_enabled",
    "combined_session_preparation_enabled",
    "encounter_creation_enabled",
    "encounter_prep_enabled",
    "zoom_durable_capture_bindings_enabled",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _names_fixture() -> dict[str, list[str]]:
    payload = json.loads(NAMES_FIXTURE.read_text(encoding="utf-8"))
    assert set(payload) == {"app", "worker", "scheduler"}
    for container, names in payload.items():
        assert names == sorted(names), f"{container} names must be sorted"
        assert names == sorted(set(names)), f"{container} names must be unique"
    return payload


def _hcl_object_block(source: str, name: str) -> str:
    """Return the RHS of `name = ...`, including merge()/ternary object locals."""
    match = re.search(rf"(?m)^\s*{re.escape(name)}\s*=\s*", source)
    assert match is not None, f"missing object assignment for {name}"
    start = match.end()
    depth_brace = depth_paren = depth_bracket = 0
    started = False
    for index, char in enumerate(source[start:], start=start):
        if char == "{":
            depth_brace += 1
            started = True
        elif char == "}":
            depth_brace -= 1
        elif char == "(":
            depth_paren += 1
            started = True
        elif char == ")":
            depth_paren -= 1
        elif char == "[":
            depth_bracket += 1
            started = True
        elif char == "]":
            depth_bracket -= 1
        if started and depth_brace == 0 and depth_paren == 0 and depth_bracket == 0:
            return source[start : index + 1]
    raise AssertionError(f"unclosed object for {name}")


def _assignment_value(block: str, key: str) -> str:
    match = re.search(rf"(?m)^\s*{re.escape(key)}\s*=\s*(.+?)\s*$", block)
    assert match is not None, f"missing assignment {key}"
    return match.group(1).strip()


def _default_string_list(variable_name: str) -> set[str]:
    source = _read(VARIABLES_TF)
    match = re.search(
        rf'variable "{re.escape(variable_name)}"\s*\{{.*?default\s*=\s*\[(.*?)\]',
        source,
        flags=re.S,
    )
    assert match is not None, f"missing default list for {variable_name}"
    return set(re.findall(r'"([A-Z0-9_]+)"', match.group(1)))


def _container_blocks() -> dict[str, str]:
    main = _read(MAIN_TF)
    app = main[main.index('resource "azurerm_container_app" "app"') :]
    app = app[: app.index('resource "azurerm_container_app" "scheduler"')]
    scheduler = main[main.index('resource "azurerm_container_app" "scheduler"') :]
    scheduler = scheduler[
        : scheduler.index('resource "azurerm_container_app" "worker"')
    ]
    worker = main[main.index('resource "azurerm_container_app" "worker"') :]
    return {"app": app, "worker": worker, "scheduler": scheduler}


def _env_tokens(source: str) -> set[str]:
    return set(re.findall(r"\b([A-Z][A-Z0-9_]{2,})\b", source))


def _projected_names(container: str) -> set[str]:
    blocks = _container_blocks()
    body = blocks[container]
    projected: set[str] = set(re.findall(r'name\s*=\s*"([A-Z0-9_]+)"', body))

    local_sources = {
        "scribe_native_api_public_values": NATIVE_TF,
        "zoom_durable_public_values": NATIVE_TF,
        "scribe_bundle_api_values": BUNDLE_TF,
        "scribe_bundle_worker_values": BUNDLE_TF,
        "scribe_bundle_scheduler_values": BUNDLE_TF,
        "scribe_activation_api_public_values": ACTIVATION_TF,
        "scribe_cancellation_api_public_values": CANCELLATION_TF,
        "scribe_cancellation_shared_public_values": CANCELLATION_TF,
        "scribe_workflow_client_api_public_values": CANCELLATION_TF,
        "session_prep_shared_public_values": SESSION_PREP_TF,
        "session_prep_authority_runtime_public_values": SESSION_PREP_TF,
        "session_prep_api_public_values": SESSION_PREP_TF,
        "core_cab_public_values": CORE_CAB_TF,
        "core_cab_public_defaults": CORE_CAB_TF,
    }

    for local_name, path in local_sources.items():
        if f"local.{local_name}" not in body:
            continue
        file_source = _read(path)
        projected |= _env_tokens(_hcl_object_block(file_source, local_name))
        # Keys for the for-expression local live on the defaults object.
        if local_name == "core_cab_public_values":
            projected |= _env_tokens(
                _hcl_object_block(file_source, "core_cab_public_defaults")
            )
        # API cancellation merge starts from the shared ledger local.
        if local_name == "scribe_cancellation_api_public_values":
            projected |= _env_tokens(
                _hcl_object_block(
                    file_source, "scribe_cancellation_shared_public_values"
                )
            )

    if "var.python_public_vars" in body:
        projected |= _default_string_list("python_public_vars")
    if "var.python_billing_public_vars" in body:
        projected |= _default_string_list("python_billing_public_vars")
    if "var.python_api_only_public_vars" in body:
        projected |= _default_string_list("python_api_only_public_vars")
    if "var.python_secret_vars" in body:
        projected |= _default_string_list("python_secret_vars")
    if "var.python_api_only_secret_vars" in body:
        projected |= _default_string_list("python_api_only_secret_vars")
    if "var.python_billing_secret_vars" in body:
        projected |= _default_string_list("python_billing_secret_vars")
    if "var.python_billing_api_only_secret_vars" in body:
        projected |= _default_string_list("python_billing_api_only_secret_vars")

    return projected


def test_fixture_names_are_projected_per_container() -> None:
    fixture = _names_fixture()
    for container, names in fixture.items():
        projected = _projected_names(container)
        missing = sorted(set(names) - projected)
        assert missing == [], f"{container} missing Terraform projections: {missing}"


def test_pin_defaults_on_and_secretless_disables_it() -> None:
    pin = _read(PIN_TF)
    secretless = _read(SECRETLESS)
    assert 'variable "use_production_live_settings_pin"' in pin
    assert "default     = true" in pin
    assert "use_production_live_settings_pin = false" in secretless
    assert "production_live_effective_settings_valid" in pin
    assert "production_live_pin_inputs_remain_default" in pin


def test_false_native_flags_stay_off_including_capture_recovery() -> None:
    capture = _hcl_object_block(
        _read(PIN_TF), "production_live_scribe_native_production_rollout"
    )
    for flag in FALSE_NATIVE_FLAGS:
        assert _assignment_value(capture, flag) == "false", flag
    assert _assignment_value(capture, "capture_enabled") == "true"
    assert _assignment_value(capture, "capture_notes_enabled") == "true"


def test_pinned_json_blobs_and_timeout_parse() -> None:
    source = _read(PIN_TF)
    bundle = _hcl_object_block(source, "production_live_scribe_core_bundle")

    api = json.loads(json.loads(_assignment_value(bundle, "api_configuration_json")))
    receiver = json.loads(
        json.loads(_assignment_value(bundle, "receiver_configuration_json"))
    )
    speech = json.loads(
        json.loads(_assignment_value(bundle, "speech_configuration_json"))
    )
    translation = json.loads(
        json.loads(_assignment_value(bundle, "translation_configuration_json"))
    )

    assert api["schema_version"] == 1 and api["enabled"] is True
    assert receiver["authority_backend"] == "core-provider-context-v1"
    assert receiver["enabled"] is True
    assert speech["schema_version"] == 1 and speech["enabled"] is True
    assert translation["schema_version"] == 1 and translation["enabled"] is True
    assert (
        _assignment_value(source, "production_live_scribe_service_timeout_seconds")
        == "60"
    )


def test_worker_only_and_shared_bundle_names_match_fixture() -> None:
    fixture = _names_fixture()
    worker_only = sorted(
        set(fixture["worker"]) - set(fixture["app"]) - set(fixture["scheduler"])
    )
    assert worker_only == [
        "AZURE_DEID_AUTH_MODE",
        "AZURE_DEID_MANAGED_IDENTITY_CLIENT_ID",
        "SCRIBE_BUNDLE_SPEECH_CONFIGURATION_JSON",
        "SCRIBE_BUNDLE_TRANSLATION_CONFIGURATION_JSON",
    ]
    assert "SCRIBE_BUNDLE_CAPTURED_WORKER_ENABLED" in fixture["worker"]
    assert "SCRIBE_BUNDLE_CAPTURED_WORKER_ENABLED" in fixture["scheduler"]
    assert "SCRIBE_BUNDLE_CAPTURED_WORKER_ENABLED" not in fixture["app"]


def test_staging_untouched() -> None:
    assert not (ROOT / "infra-staging" / "production_live_settings.tf").exists()
    assert "use_production_live_settings_pin" not in _read(
        ROOT / "infra-staging" / "variables.tf"
    )


def test_automatic_activation_pin_matches_live_api_only_cohort() -> None:
    pin = _read(PIN_TF)
    activation = _read(ACTIVATION_TF)
    main = _read(MAIN_TF)
    secretless = _read(SECRETLESS)
    fixture = _names_fixture()

    live = _hcl_object_block(
        pin, "production_live_scribe_automatic_activation_production_rollout"
    )
    assert _assignment_value(live, "enabled") == "true"
    assert (
        _assignment_value(live, "practice_refs")
        == f'"{LIVE_ACTIVATION_PRACTICE_REFS}"'
    )
    assert len(LIVE_ACTIVATION_PRACTICE_REFS.split(",")) == 8
    assert " " not in LIVE_ACTIVATION_PRACTICE_REFS

    assert re.search(
        r"default\s*=\s*\{\s*enabled\s*=\s*false\s*practice_refs\s*=\s*\"\"\s*\}",
        activation,
        flags=re.S,
    )
    assert "SCRIBE_AUTOMATIC_ACTIVATION_ENABLED" in activation
    assert "SCRIBE_ACTIVATION_PRACTICE_REFS" in activation
    assert "scribe_activation_api_public_values" in main

    assert "SCRIBE_AUTOMATIC_ACTIVATION_ENABLED" in fixture["app"]
    assert "SCRIBE_ACTIVATION_PRACTICE_REFS" in fixture["app"]
    for container in ("worker", "scheduler"):
        assert "SCRIBE_AUTOMATIC_ACTIVATION_ENABLED" not in fixture[container]
        assert "SCRIBE_ACTIVATION_PRACTICE_REFS" not in fixture[container]

    worker = _container_blocks()["worker"]
    scheduler = _container_blocks()["scheduler"]
    assert "scribe_activation_api_public_values" not in worker
    assert "scribe_activation_api_public_values" not in scheduler

    assert (
        'entry.name == "SCRIBE_AUTOMATIC_ACTIVATION_ENABLED"]) == "false"'
        in secretless
    )
    assert 'entry.name == "SCRIBE_ACTIVATION_PRACTICE_REFS"]) == ""' in secretless
    assert LIVE_ACTIVATION_PRACTICE_REFS in secretless


def test_production_plan_reads_pin_not_tfvars_for_activation() -> None:
    """Terraform Production Plan only -var-files Session Prep; activation is pin-owned."""
    workflow = _read(PRODUCTION_PLAN_WORKFLOW)
    tfvars = _read(SESSION_PREP_TFVARS)
    pin = _read(PIN_TF)

    assert 'TF_CLI_ARGS_plan: "-var-file=session-prep.production.tfvars"' in workflow
    assert "session_prep_production_rollout" in tfvars
    assert "SCRIBE_AUTOMATIC_ACTIVATION_ENABLED" not in tfvars
    assert "SCRIBE_ACTIVATION_PRACTICE_REFS" not in tfvars
    assert "scribe_automatic_activation_production_rollout" not in tfvars
    assert "use_production_live_settings_pin" in pin
    assert "default     = true" in pin
    assert "production_live_scribe_automatic_activation_production_rollout" in pin
    assert f'practice_refs = "{LIVE_ACTIVATION_PRACTICE_REFS}"' in pin
