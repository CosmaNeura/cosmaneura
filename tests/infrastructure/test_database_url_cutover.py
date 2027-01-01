from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import textwrap
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any, Callable

import pytest

from infra import database_url_cutover as cutover

ROOT = Path(__file__).resolve().parents[2]

STRONG_PASSWORD = "Aa1!" * 8
VERIFIED_TLS_OPTIONS = (
    "sslmode=verify-full&sslrootcert=%2Fetc%2Fssl%2Fcerts%2Fca-certificates.crt"
)


def _workload_resource(secret_ref: str) -> dict[str, Any]:
    return {
        "properties": {
            "configuration": {
                "secrets": [
                    {"name": "database-url"},
                    {"name": "database-url-v2"},
                ]
            },
            "template": {
                "containers": [
                    {
                        "env": [
                            {"name": "OTHER", "value": "safe"},
                            {
                                "name": "DATABASE_URL",
                                "secretRef": secret_ref,
                            },
                        ],
                        "name": "only-container",
                    }
                ]
            },
        }
    }


def test_cutover_sequence_is_deliberate() -> None:
    assert [workload.label for workload in cutover.WORKLOADS] == [
        "worker",
        "scheduler",
        "api",
        "migration",
    ]


def test_database_url_must_be_scoped_application_login() -> None:
    cutover.validate_database_url(
        f"postgresql://cosmaneura_app:{STRONG_PASSWORD}@"
        "cosmaneura-prod-postgres.postgres.database.azure.com:5432/"
        f"production?{VERIFIED_TLS_OPTIONS}",
        expected_database="production",
        expected_login_role="cosmaneura_app",
        expected_host=cutover.PRODUCTION_DATABASE_HOST,
    )

    with pytest.raises(cutover.CutoverError, match="unexpected login"):
        cutover.validate_database_url(
            f"postgresql://server_admin:{STRONG_PASSWORD}@"
            "cosmaneura-prod-postgres.postgres.database.azure.com/"
            f"production?{VERIFIED_TLS_OPTIONS}",
            expected_database="production",
            expected_login_role="cosmaneura_app",
            expected_host=cutover.PRODUCTION_DATABASE_HOST,
        )

    with pytest.raises(cutover.CutoverError, match="unexpected host"):
        cutover.validate_database_url(
            f"postgresql://cosmaneura_app:{STRONG_PASSWORD}@"
            "different-server.postgres.database.azure.com/"
            f"production?{VERIFIED_TLS_OPTIONS}",
            expected_database="production",
            expected_login_role="cosmaneura_app",
            expected_host=cutover.PRODUCTION_DATABASE_HOST,
        )

    with pytest.raises(cutover.CutoverError, match="canonical verified TLS"):
        cutover.validate_database_url(
            f"postgresql://cosmaneura_app:{STRONG_PASSWORD}@"
            "cosmaneura-prod-postgres.postgres.database.azure.com/"
            f"production?{VERIFIED_TLS_OPTIONS}&options=-crole%3Dserver_admin",
            expected_database="production",
            expected_login_role="cosmaneura_app",
            expected_host=cutover.PRODUCTION_DATABASE_HOST,
        )

    with pytest.raises(cutover.CutoverError, match="invalid"):
        cutover.validate_database_url(
            f"postgresql://cosmaneura_app:{STRONG_PASSWORD}@"
            "cosmaneura-prod-postgres.postgres.database.azure.com:not-a-port/"
            f"production?{VERIFIED_TLS_OPTIONS}",
            expected_database="production",
            expected_login_role="cosmaneura_app",
            expected_host=cutover.PRODUCTION_DATABASE_HOST,
        )


@pytest.mark.parametrize(
    "options",
    [
        "sslmode=prefer",
        "sslmode=require",
        "sslmode=verify-ca&sslrootcert=%2Fetc%2Fssl%2Fcerts%2Fca-certificates.crt",
        "sslmode=verify-full",
        "sslmode=verify-full&sslrootcert=%2Ftmp%2Funtrusted.pem",
        (
            "sslmode=verify-full&"
            "sslrootcert=%2Fetc%2Fssl%2Fcerts%2Fca-certificates.crt&"
            "sslmode=require"
        ),
    ],
)
def test_database_url_rejects_noncanonical_tls_options(options: str) -> None:
    with pytest.raises(cutover.CutoverError, match="options"):
        cutover.validate_database_url(
            f"postgresql://cosmaneura_app:{STRONG_PASSWORD}@"
            "cosmaneura-prod-postgres.postgres.database.azure.com/"
            f"production?{options}",
            expected_database="production",
            expected_login_role="cosmaneura_app",
            expected_host=cutover.PRODUCTION_DATABASE_HOST,
        )


def test_database_url_is_read_only_from_env_or_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUTOVER_DATABASE_URL", raising=False)
    monkeypatch.setattr(cutover.sys, "stdin", io.StringIO("postgresql://safe\n"))
    assert (
        cutover.read_database_url(env_name="CUTOVER_DATABASE_URL", from_stdin=True)
        == "postgresql://safe"
    )


def test_migration_secret_bundle_is_strict_and_selector_bound() -> None:
    new_url = (
        f"postgresql://cosmaneura_app:{STRONG_PASSWORD}@"
        "cosmaneura-prod-postgres.postgres.database.azure.com/"
        f"production?{VERIFIED_TLS_OPTIONS}"
    )
    values = cutover.read_migration_secret_bundle(
        io.StringIO(json.dumps({"database-url-v2": new_url}))
    )
    cutover.validate_migration_secret_bundle(values, selected_secret="database-url-v2")

    with pytest.raises(cutover.CutoverError, match="fields"):
        cutover.read_migration_secret_bundle(
            io.StringIO(json.dumps({"database-url": "must-not-be-replaced"}))
        )
    with pytest.raises(cutover.CutoverError, match="unavailable"):
        cutover.validate_migration_secret_bundle({}, selected_secret="database-url-v2")


def test_az_subprocess_receives_no_database_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    new_secret = "postgresql://new-secret-must-not-reach-az"
    admin_secret = "postgresql://admin-secret-must-not-reach-az"
    monkeypatch.setenv("COSMANEURA_DATABASE_URL_V2", new_secret)
    monkeypatch.setenv("DATABASE_URL_V2", new_secret)
    monkeypatch.setenv("DATABASE_URL", admin_secret)

    class Result:
        returncode = 0
        stdout = "safe-output\n"
        stderr = ""

    def fake_run(command: list[str], **kwargs: Any) -> Result:
        assert all(new_secret not in argument for argument in command)
        assert all(admin_secret not in argument for argument in command)
        assert "COSMANEURA_DATABASE_URL_V2" not in kwargs["env"]
        assert "DATABASE_URL_V2" not in kwargs["env"]
        assert "DATABASE_URL" not in kwargs["env"]
        return Result()

    monkeypatch.setattr(cutover.subprocess, "run", fake_run)

    assert (
        cutover._run_az(
            ("account", "show"),
            failure_code=cutover.CutoverReason.AZ_ACCOUNT_SHOW_FAILED,
        )
        == "safe-output"
    )


def test_database_secret_reference_fails_closed() -> None:
    assert cutover.database_secret_reference(_workload_resource("database-url")) == (
        "database-url",
        "only-container",
    )
    duplicate = _workload_resource("database-url")
    duplicate["properties"]["template"]["containers"][0]["env"].append(
        {"name": "DATABASE_URL", "secretRef": "other"}
    )
    with pytest.raises(cutover.CutoverError) as caught:
        cutover.database_secret_reference(duplicate)
    assert caught.value.code == cutover.CutoverReason.WORKLOAD_TEMPLATE_INVALID


def test_status_secret_names_do_not_require_secret_values() -> None:
    assert cutover.configured_secret_names(_workload_resource("database-url")) == {
        "database-url",
        "database-url-v2",
    }


def test_revision_verification_rejects_a_concurrent_latest_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workload = cutover.WORKLOADS[0]
    resource = _workload_resource("database-url-v2")
    resource["properties"]["latestRevisionName"] = f"{workload.name}--concurrent-update"
    monkeypatch.setattr(
        cutover,
        "show_workload",
        lambda *args, **kwargs: resource,
    )
    moments = iter((0.0, 1.0, 31.0))
    monkeypatch.setattr(cutover.time, "monotonic", lambda: next(moments))
    monkeypatch.setattr(cutover.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        cutover,
        "_run_az",
        lambda arguments: (_ for _ in ()).throw(
            AssertionError("wrong revision must not be inspected")
        ),
    )

    with pytest.raises(cutover.CutoverError, match="timed out"):
        cutover.verify_revision(
            workload,
            subscription_id="00000000-0000-0000-0000-000000000000",
            resource_group="cosmaneura-prod",
            expected_secret="database-url-v2",
            expected_revision_name=f"{workload.name}--requested-cutover",
            timeout_seconds=30,
        )


def test_reference_update_skips_already_selected_nonrevisioned_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = cutover.WORKLOADS[-1]
    assert not migration.revisioned
    resource = _workload_resource("database-url")
    calls: list[tuple[str, ...]] = []

    def fake_run(arguments: tuple[str, ...] | list[str], *, failure_code: str) -> str:
        assert failure_code in cutover.CutoverReason.all()
        calls.append(tuple(arguments))
        return json.dumps(resource)

    monkeypatch.setattr(cutover, "_run_az", fake_run)

    assert (
        cutover.update_database_reference(
            migration,
            subscription_id="00000000-0000-0000-0000-000000000000",
            resource_group="cosmaneura-prod",
            secret_name="database-url",
            revision_suffix="unused",
        )
        is None
    )
    assert len(calls) == 1
    assert "show" in calls[0]
    assert "update" not in calls[0]


def test_reference_update_requires_selected_secret_on_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = cutover.WORKLOADS[-1]
    resource = _workload_resource("database-url")
    resource["properties"]["configuration"]["secrets"] = [{"name": "database-url-v2"}]
    calls: list[tuple[str, ...]] = []

    def fake_run(arguments: tuple[str, ...] | list[str], *, failure_code: str) -> str:
        assert failure_code in cutover.CutoverReason.all()
        calls.append(tuple(arguments))
        return json.dumps(resource)

    monkeypatch.setattr(cutover, "_run_az", fake_run)

    with pytest.raises(cutover.CutoverError, match="selected database secret"):
        cutover.update_database_reference(
            migration,
            subscription_id="00000000-0000-0000-0000-000000000000",
            resource_group="cosmaneura-prod",
            secret_name="database-url",
            revision_suffix="unused",
        )
    assert len(calls) == 1
    assert "update" not in calls[0]


def test_all_workload_cli_calls_pin_the_confirmed_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subscription = "00000000-0000-0000-0000-000000000000"
    workload = cutover.WORKLOADS[0]
    revision_suffix = "d2-test-jm-n"
    revision_name = f"{workload.name}--{revision_suffix}"
    resource = _workload_resource("database-url-v2")
    resource["properties"]["latestRevisionName"] = revision_name
    calls: list[tuple[str, ...]] = []

    def fake_run(arguments: tuple[str, ...] | list[str], *, failure_code: str) -> str:
        assert failure_code in cutover.CutoverReason.all()
        call = tuple(arguments)
        calls.append(call)
        if "revision" in call:
            return json.dumps(
                {
                    "properties": {
                        "healthState": "Healthy",
                        "provisioningState": "Provisioned",
                        "runningState": "Running",
                    }
                }
            )
        if "show" in call:
            return json.dumps(resource)
        return ""

    monkeypatch.setattr(cutover, "_run_az", fake_run)
    assert (
        cutover.update_database_reference(
            workload,
            subscription_id=subscription,
            resource_group="cosmaneura-prod",
            secret_name="database-url-v2",
            revision_suffix=revision_suffix,
        )
        == revision_name
    )
    cutover.verify_revision(
        workload,
        subscription_id=subscription,
        resource_group="cosmaneura-prod",
        expected_secret="database-url-v2",
        expected_revision_name=revision_name,
        timeout_seconds=30,
    )

    assert calls
    assert all(
        "--subscription" in call
        and call[call.index("--subscription") + 1] == subscription
        for call in calls
    )


class FakeResponse:
    def __init__(self, payload: dict[str, Any] | str) -> None:
        self.payload = (
            payload.encode()
            if isinstance(payload, str)
            else json.dumps(payload).encode()
        )

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.payload


def test_arm_secret_upsert_preserves_old_and_unrelated_secrets() -> None:
    new_value = "postgresql://credential-only-in-request-body"
    responses = iter(
        (
            {"etag": '"safe-etag"'},
            {
                "value": [
                    {"name": "database-url", "value": "old-value"},
                    {"name": "unrelated", "value": "keep-value"},
                ]
            },
            {},
            {
                "value": [
                    {"name": "database-url", "value": "old-value"},
                    {"name": "unrelated", "value": "keep-value"},
                    {"name": "database-url-v2", "value": new_value},
                ]
            },
        )
    )
    requests: list[Any] = []

    def opener(request: Any, *, timeout: int) -> FakeResponse:
        assert timeout == 120
        requests.append(request)
        return FakeResponse(next(responses))

    arm = cutover.ArmClient("opaque-token", opener=opener)
    arm.upsert_versioned_secret(
        "/subscriptions/test/resourceGroups/test/providers/Microsoft.App/"
        "containerApps/test",
        old_name="database-url",
        new_name="database-url-v2",
        new_value=new_value,
    )

    assert [request.method for request in requests] == ["GET", "POST", "PATCH", "POST"]
    assert all(new_value not in request.full_url for request in requests)
    patch_body = json.loads(requests[2].data)
    assert patch_body["properties"]["configuration"]["secrets"] == [
        {"name": "database-url", "value": "old-value"},
        {"name": "unrelated", "value": "keep-value"},
        {"name": "database-url-v2", "value": new_value},
    ]


def test_arm_reconcile_updates_named_values_and_preserves_unrelated() -> None:
    replacements = {
        "database-url-v2": "application-value",
    }
    responses = iter(
        (
            {"etag": '"safe-etag"'},
            {
                "value": [
                    {"name": "database-url", "value": "old-rollback-value"},
                    {"name": "unrelated", "value": "keep-value"},
                ]
            },
            {},
            {
                "value": [
                    {"name": "database-url", "value": "old-rollback-value"},
                    {"name": "unrelated", "value": "keep-value"},
                    {
                        "name": "database-url-v2",
                        "value": replacements["database-url-v2"],
                    },
                ]
            },
        )
    )
    requests: list[Any] = []

    def opener(request: Any, *, timeout: int) -> FakeResponse:
        requests.append(request)
        return FakeResponse(next(responses))

    arm = cutover.ArmClient("opaque-token", opener=opener)
    arm.reconcile_secret_values(
        "/subscriptions/test/resourceGroups/test/providers/Microsoft.App/jobs/test",
        replacements=replacements,
        required_names={"database-url"},
    )

    assert [request.method for request in requests] == ["GET", "POST", "PATCH", "POST"]
    patch_body = json.loads(requests[2].data)
    assert patch_body["properties"]["configuration"]["secrets"] == [
        {"name": "database-url", "value": "old-rollback-value"},
        {"name": "unrelated", "value": "keep-value"},
        {"name": "database-url-v2", "value": replacements["database-url-v2"]},
    ]


def test_arm_reconcile_required_only_needs_no_etag_or_mutation() -> None:
    requests: list[Any] = []

    def opener(request: Any, *, timeout: int) -> FakeResponse:
        requests.append(request)
        return FakeResponse(
            {
                "value": [
                    {"name": "database-url", "value": "old-rollback-value"},
                    {"name": "unrelated", "value": "keep-value"},
                ]
            }
        )

    arm = cutover.ArmClient("opaque-token", opener=opener)
    arm.reconcile_secret_values(
        "/subscriptions/test/resourceGroups/test/providers/Microsoft.App/jobs/test",
        replacements={},
        required_names={"database-url"},
    )

    assert [request.method for request in requests] == ["POST"]
    assert "/listSecrets?" in requests[0].full_url


def test_arm_reconcile_required_only_fails_when_rollback_secret_is_missing() -> None:
    requests: list[Any] = []

    def opener(request: Any, *, timeout: int) -> FakeResponse:
        requests.append(request)
        return FakeResponse({"value": [{"name": "unrelated", "value": "keep-value"}]})

    arm = cutover.ArmClient("opaque-token", opener=opener)
    with pytest.raises(cutover.CutoverError, match="rollback secret is missing"):
        arm.reconcile_secret_values(
            "/subscriptions/test/resourceGroups/test/providers/Microsoft.App/jobs/test",
            replacements={},
            required_names={"database-url"},
        )

    assert [request.method for request in requests] == ["POST"]


def test_arm_reconcile_mutation_still_requires_etag() -> None:
    requests: list[Any] = []

    def opener(request: Any, *, timeout: int) -> FakeResponse:
        requests.append(request)
        return FakeResponse({"etag": None})

    arm = cutover.ArmClient("opaque-token", opener=opener)
    with pytest.raises(cutover.CutoverError, match="ETag is missing"):
        arm.reconcile_secret_values(
            "/subscriptions/test/resourceGroups/test/providers/Microsoft.App/jobs/test",
            replacements={"database-url-v2": "application-value"},
            required_names={"database-url"},
        )

    assert [request.method for request in requests] == ["GET"]


class FakeArm:
    def __init__(self) -> None:
        self.upserts: list[tuple[str, str, str, str]] = []
        self.reconciliations: list[tuple[str, dict[str, str], set[str]]] = []

    def upsert_versioned_secret(
        self,
        resource_id: str,
        *,
        old_name: str,
        new_name: str,
        new_value: str,
    ) -> None:
        self.upserts.append((resource_id, old_name, new_name, new_value))

    def list_secrets(self, resource_id: str) -> list[dict[str, str]]:
        return [{"name": "database-url"}, {"name": "database-url-v2"}]

    def reconcile_secret_values(
        self,
        resource_id: str,
        *,
        replacements: dict[str, str],
        required_names: set[str] | None = None,
    ) -> None:
        self.reconciliations.append(
            (resource_id, replacements, required_names or set())
        )


def test_operator_installs_secret_without_subprocess_arguments() -> None:
    arm = FakeArm()
    operator = cutover.CutoverOperator(
        arm=arm,  # type: ignore[arg-type]
        subscription_id="00000000-0000-0000-0000-000000000000",
        resource_group="cosmaneura-prod",
        old_secret_name="database-url",
        new_secret_name="database-url-v2",
        timeout_seconds=300,
    )
    secret_value = "postgresql://credential-that-must-not-be-an-argv"

    operator.install_versioned_secret(secret_value)

    assert len(arm.upserts) == len(cutover.WORKLOADS)
    assert all(item[3] == secret_value for item in arm.upserts)


def test_migration_reconcile_passes_only_secret_names_to_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arm = FakeArm()
    operator = cutover.CutoverOperator(
        arm=arm,  # type: ignore[arg-type]
        subscription_id="00000000-0000-0000-0000-000000000000",
        resource_group="cosmaneura-prod",
        old_secret_name="database-url",
        new_secret_name="database-url-v2",
        timeout_seconds=300,
    )
    values = {
        "database-url-v2": "postgresql://new-secret",
    }
    calls: list[tuple[str, str]] = []

    def update(workload: cutover.Workload, **kwargs: Any) -> None:
        serialized = json.dumps(kwargs)
        assert values["database-url-v2"] not in serialized
        calls.append((workload.label, kwargs["secret_name"]))
        return None

    monkeypatch.setattr(cutover, "update_database_reference", update)
    monkeypatch.setattr(cutover, "verify_revision", lambda *args, **kwargs: None)

    operator.reconcile_migration_job(values, selected_secret="database-url-v2")

    assert "database-url" not in values
    assert calls == [("migration", "database-url-v2")]
    assert arm.reconciliations[0][1] == values
    assert arm.reconciliations[0][2] == {"database-url"}


def test_migration_reconcile_refuses_to_replace_old_rollback_value() -> None:
    arm = FakeArm()
    operator = cutover.CutoverOperator(
        arm=arm,  # type: ignore[arg-type]
        subscription_id="00000000-0000-0000-0000-000000000000",
        resource_group="cosmaneura-prod",
        old_secret_name="database-url",
        new_secret_name="database-url-v2",
        timeout_seconds=300,
    )

    with pytest.raises(cutover.CutoverError, match="rollback secret"):
        operator.reconcile_migration_job(
            {"database-url": "postgresql://different-old-value"},
            selected_secret="database-url",
        )

    assert arm.reconciliations == []


def test_apply_rolls_back_completed_steps_in_reverse_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator = cutover.CutoverOperator(
        arm=FakeArm(),  # type: ignore[arg-type]
        subscription_id="00000000-0000-0000-0000-000000000000",
        resource_group="cosmaneura-prod",
        old_secret_name="database-url",
        new_secret_name="database-url-v2",
        timeout_seconds=300,
    )
    monkeypatch.setattr(operator, "preflight_old_state", lambda: None)
    monkeypatch.setattr(operator, "install_versioned_secret", lambda value: None)
    calls: list[tuple[str, str]] = []

    def switch(workload: cutover.Workload, secret_name: str) -> None:
        calls.append((workload.label, secret_name))
        if workload.label == "scheduler" and secret_name == "database-url-v2":
            raise cutover.CutoverError(
                cutover.CutoverReason.REVISION_FAILED, "synthetic failure"
            )

    monkeypatch.setattr(operator, "_switch", switch)

    with pytest.raises(cutover.CutoverError) as caught:
        operator.apply("opaque-secret")
    assert caught.value.code == cutover.CutoverReason.CUTOVER_ROLLED_BACK
    assert caught.value.cause == cutover.CutoverReason.REVISION_FAILED

    assert calls == [
        ("worker", "database-url-v2"),
        ("scheduler", "database-url-v2"),
        ("scheduler", "database-url"),
        ("worker", "database-url"),
    ]


def test_explicit_rollback_attempts_every_workload_after_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator = cutover.CutoverOperator(
        arm=FakeArm(),  # type: ignore[arg-type]
        subscription_id="00000000-0000-0000-0000-000000000000",
        resource_group="cosmaneura-prod",
        old_secret_name="database-url",
        new_secret_name="database-url-v2",
        timeout_seconds=300,
    )
    monkeypatch.setattr(
        operator,
        "status",
        lambda: [
            {"state": "new", "workload": workload.label}
            for workload in cutover.WORKLOADS
        ],
    )
    calls: list[str] = []

    def switch(workload: cutover.Workload, secret_name: str) -> None:
        assert secret_name == "database-url"
        calls.append(workload.label)
        if workload.label == "scheduler":
            raise cutover.CutoverError(
                cutover.CutoverReason.REVISION_FAILED,
                "synthetic rollback failure",
            )

    monkeypatch.setattr(operator, "_switch", switch)

    with pytest.raises(cutover.CutoverError) as caught:
        operator.rollback()
    assert caught.value.code == cutover.CutoverReason.ROLLBACK_INCOMPLETE
    assert caught.value.cause == cutover.CutoverReason.REVISION_FAILED

    assert calls == ["migration", "api", "scheduler", "worker"]


def test_default_main_is_read_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subscription = "00000000-0000-0000-0000-000000000000"
    monkeypatch.setattr(cutover, "azure_account_subscription", lambda: subscription)
    monkeypatch.setattr(
        cutover.ArmClient,
        "from_azure_cli",
        classmethod(lambda cls: FakeArm()),
    )
    monkeypatch.setattr(
        cutover.CutoverOperator,
        "status",
        lambda self: [{"state": "old", "workload": "worker"}],
    )
    monkeypatch.setattr(
        cutover,
        "read_database_url",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("secret read")),
    )

    assert cutover.main(["--subscription-id", subscription]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["mode"] == "dry-run"
    assert output["result"] == "planned"


def test_mutation_requires_exact_scope_confirmation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subscription = "00000000-0000-0000-0000-000000000000"
    monkeypatch.setattr(
        cutover,
        "azure_account_subscription",
        lambda: (_ for _ in ()).throw(AssertionError("Azure called")),
    )

    assert cutover.main(["--subscription-id", subscription, "--apply"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == "cutover_failed reason=confirmation_mismatch"


def test_apply_requires_operational_acknowledgements(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subscription = "00000000-0000-0000-0000-000000000000"
    monkeypatch.setattr(
        cutover,
        "azure_account_subscription",
        lambda: (_ for _ in ()).throw(AssertionError("Azure called")),
    )

    assert (
        cutover.main(
            [
                "--subscription-id",
                subscription,
                "--apply",
                "--confirm-subscription",
                subscription,
                "--confirm-resource-group",
                "cosmaneura-prod",
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == (
        "cutover_failed reason=operational_acknowledgement_missing"
    )


def _raise_os_error(*args: Any, **kwargs: Any) -> Any:
    raise OSError("synthetic az missing")


def _failed_az_result(*args: Any, **kwargs: Any) -> Any:
    class Result:
        returncode = 1
        stdout = "postgresql://leak-url-must-not-appear"
        stderr = "SYNTHETIC-SECRET-canary-123 password=SuperLeakPass!"

    return Result()


def _subscription() -> str:
    return "00000000-0000-0000-0000-000000000000"


def _confirm_args() -> list[str]:
    subscription = _subscription()
    return [
        "--subscription-id",
        subscription,
        "--confirm-subscription",
        subscription,
        "--confirm-resource-group",
        "cosmaneura-prod",
    ]


def _az_json_result(payload: Any) -> Any:
    class Result:
        returncode = 0
        stdout = json.dumps(payload)
        stderr = ""

    return Result()


def test_arm_read_connection_reset_maps_to_arm_read_failed() -> None:
    class ResetResponse:
        def __enter__(self) -> ResetResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            raise ConnectionResetError("synthetic connection reset")

    arm = cutover.ArmClient("opaque-token", opener=lambda *a, **k: ResetResponse())
    with pytest.raises(cutover.CutoverError) as caught:
        arm.request(
            "PATCH",
            "/subscriptions/test/resourceGroups/test/providers/Microsoft.App/"
            "containerApps/test",
            body={"properties": {}},
        )
    assert caught.value.code == cutover.CutoverReason.ARM_READ_FAILED


def test_main_guard_codes_emit_stderr_reason_lines(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = [
        ([], cutover.CutoverReason.SUBSCRIPTION_MISSING, 2),
        (
            [
                "--subscription-id",
                _subscription(),
                "--old-secret-name",
                "database-url",
                "--new-secret-name",
                "database-url",
            ],
            cutover.CutoverReason.SECRET_NAMES_NOT_DISTINCT,
            2,
        ),
        (
            ["--subscription-id", _subscription(), "--timeout-seconds", "1"],
            cutover.CutoverReason.TIMEOUT_INVALID,
            2,
        ),
        (
            ["--subscription-id", _subscription(), "--rollback"],
            cutover.CutoverReason.CONFIRMATION_MISMATCH,
            2,
        ),
        (
            [*_confirm_args(), "--apply"],
            cutover.CutoverReason.OPERATIONAL_ACKNOWLEDGEMENT_MISSING,
            2,
        ),
    ]
    for argv, expected, rc in cases:
        monkeypatch.delenv("AZURE_SUBSCRIPTION_ID", raising=False)
        assert cutover.main(argv) == rc
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.strip() == f"cutover_failed reason={expected}"


def test_main_token_failed_and_bundle_invalid(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cutover, "azure_account_subscription", lambda: _subscription())
    monkeypatch.setattr(cutover.subprocess, "run", _failed_az_result)
    assert cutover.main([*_confirm_args(), "--rollback"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == (
        f"cutover_failed reason={cutover.CutoverReason.TOKEN_FAILED}"
    )
    assert "SYNTHETIC-SECRET-canary-123" not in captured.err

    monkeypatch.setattr(cutover.sys, "stdin", io.StringIO("{not-json"))
    assert cutover.main([*_confirm_args(), "--reconcile-migration-secrets-stdin"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == (
        f"cutover_failed reason={cutover.CutoverReason.BUNDLE_INVALID}"
    )


def test_main_unclassified_for_unexpected_exceptions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cutover,
        "azure_account_subscription",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert cutover.main(["--subscription-id", _subscription()]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == "cutover_failed reason=unclassified"
    assert "boom" not in captured.err


def test_main_argparse_errors_emit_unclassified(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cutover.main(["--subscription-id", "not-a-uuid"]) == 2
    captured = capsys.readouterr()
    assert "cutover_failed reason=unclassified" in captured.err.splitlines()
    assert "not-a-uuid" not in [
        line for line in captured.err.splitlines() if line.startswith("cutover_failed")
    ]


def test_apply_emits_rolled_back_with_cause(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = (
        f"postgresql://cosmaneura_app:{STRONG_PASSWORD}@"
        f"{cutover.PRODUCTION_DATABASE_HOST}/production?{VERIFIED_TLS_OPTIONS}"
    )
    monkeypatch.setenv("COSMANEURA_DATABASE_URL_V2", url)
    monkeypatch.setattr(cutover, "azure_account_subscription", lambda: _subscription())
    monkeypatch.setattr(
        cutover.ArmClient, "from_azure_cli", classmethod(lambda cls: FakeArm())
    )
    monkeypatch.setattr(cutover, "verify_database_login", lambda *a, **k: None)

    def apply(self: Any, database_url: str) -> None:
        raise cutover.CutoverError(
            cutover.CutoverReason.CUTOVER_ROLLED_BACK,
            "cutover failed and was rolled back",
            cause=cutover.CutoverReason.REVISION_FAILED,
        )

    monkeypatch.setattr(cutover.CutoverOperator, "apply", apply)
    assert (
        cutover.main(
            [
                *_confirm_args(),
                "--apply",
                "--acknowledge-startup-alembic",
                "--acknowledge-no-infra-apply-window",
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == (
        "cutover_failed reason=cutover_rolled_back cause=revision_failed"
    )
    assert STRONG_PASSWORD not in captured.err
    assert url not in captured.err


CANARY = "SYNTHETIC-SECRET-canary-123"
CANARY_PASSWORD = "SYNTHETIC-PW-canary"
CANARY_URL = f"postgresql://app:{CANARY_PASSWORD}@host/db"


def test_arm_httperror_canary_never_leaks(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = io.BytesIO(f"error body {CANARY}".encode())

    def opener(request: Any, *, timeout: int) -> Any:
        raise urllib.error.HTTPError(
            url="https://management.azure.com/synthetic",
            code=500,
            msg="server error",
            hdrs=Message(),
            fp=body,
        )

    arm = cutover.ArmClient("opaque-token", opener=opener)
    with pytest.raises(cutover.CutoverError) as caught:
        arm.request("GET", "/subscriptions/test")
    assert caught.value.code == cutover.CutoverReason.ARM_READ_FAILED
    cutover.emit_cutover_failure(caught.value)
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert CANARY not in combined
    assert combined.strip() == "cutover_failed reason=arm_read_failed"


def test_list_secrets_canary_payload_never_leaks(
    capsys: pytest.CaptureFixture[str],
) -> None:
    responses = iter(
        (
            {"etag": '"e"'},
            {
                "value": [
                    {"name": "database-url", "value": f"old-{CANARY}"},
                    {"name": "database-url", "value": f"dup-{CANARY}"},
                ]
            },
        )
    )

    def opener(request: Any, *, timeout: int) -> FakeResponse:
        return FakeResponse(next(responses))

    arm = cutover.ArmClient("opaque-token", opener=opener)
    with pytest.raises(cutover.CutoverError) as caught:
        arm.upsert_versioned_secret(
            "/subscriptions/test/resourceGroups/test/providers/Microsoft.App/"
            "containerApps/test",
            old_name="database-url",
            new_name="database-url-v2",
            new_value="postgresql://synthetic",
        )
    assert caught.value.code == cutover.CutoverReason.DUPLICATE_SECRET_NAMES
    cutover.emit_cutover_failure(caught.value)
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert CANARY not in combined
    assert combined.strip() == "cutover_failed reason=duplicate_secret_names"


def test_stdin_bundle_canary_url_never_leaks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cutover.sys, "stdin", io.StringIO(json.dumps({"database-url-v2": CANARY_URL}))
    )
    assert cutover.main([*_confirm_args(), "--reconcile-migration-secrets-stdin"]) == 1
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert captured.err.strip() == (
        f"cutover_failed reason={cutover.CutoverReason.VERSIONED_URL_INVALID}"
    )
    assert CANARY not in combined
    assert CANARY_URL not in combined
    assert CANARY_PASSWORD not in combined
    assert "postgresql://" not in combined


def _shell_function_block(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    depth = 0
    for offset, character in enumerate(source[start:], start=start):
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return source[start : offset + 1]
    raise AssertionError(f"unterminated function: {name}")


@pytest.mark.parametrize(
    "mode",
    [
        "one_reason",
        "noise_then_reason",
        "canary_and_reason",
        "no_reason",
        "reversed_redirect_guard",
    ],
)
def test_deploy_sh_cutover_block_behaviour(tmp_path: Path, mode: str) -> None:
    deploy = (ROOT / "infra" / "deploy.sh").read_text(encoding="utf-8")
    function = _shell_function_block(deploy, "reconcile_migration_database_secrets")
    assert "2>&1 >/dev/null" in function
    assert ">/dev/null 2>&1" not in function.replace("2>&1 >/dev/null", "")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python_stub = bin_dir / "python"
    jq_stub = bin_dir / "jq"
    if mode == "one_reason":
        python_body = textwrap.dedent(
            """\
            #!/bin/bash
            echo "cutover_failed reason=bundle_invalid" >&2
            exit 2
            """
        )
    elif mode == "noise_then_reason":
        python_body = textwrap.dedent(
            """\
            #!/bin/bash
            echo "az: raw diagnostic noise" >&2
            echo "cutover_failed reason=arm_read_failed" >&2
            exit 2
            """
        )
    elif mode == "canary_and_reason":
        python_body = textwrap.dedent(
            f"""\
            #!/bin/bash
            echo "{CANARY}" >&2
            echo "postgresql://app:{CANARY_PASSWORD}@host/db" >&2
            echo "cutover_failed reason=token_failed" >&2
            exit 2
            """
        )
    elif mode == "no_reason":
        python_body = textwrap.dedent(
            """\
            #!/bin/bash
            echo "raw az failure without reason line" >&2
            exit 2
            """
        )
    else:
        python_body = textwrap.dedent(
            f"""\
            #!/bin/bash
            echo "cutover_failed reason=bundle_invalid" >&2
            echo "{CANARY}" 
            exit 2
            """
        )
    python_stub.write_text(python_body, encoding="utf-8")
    python_stub.chmod(0o755)
    jq_stub.write_text("#!/bin/bash\ncat >/dev/null\necho '{{}}'\n", encoding="utf-8")
    jq_stub.chmod(0o755)

    if mode == "reversed_redirect_guard":
        # Prove the behavioural harness fails closed when capture order is reversed.
        function = function.replace("2>&1 >/dev/null", ">/dev/null 2>&1", 1)

    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        ENV_JSON='{{"DATABASE_URL_V2_ENABLED":"false"}}'
        SCRIPT_DIR="{tmp_path}"
        AZURE_SUBSCRIPTION_ID="{_subscription()}"
        RESOURCE_GROUP="cosmaneura-prod"
        DATABASE_SECRET_NAME="database-url"
        {function}
        reconcile_migration_database_secrets
        """
    )
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"},
        check=False,
    )
    combined = result.stdout + result.stderr
    assert result.returncode != 0
    assert "Failed to reconcile migration database secrets." in result.stdout
    assert CANARY not in combined
    assert CANARY_PASSWORD not in combined
    assert CANARY_URL not in combined

    if mode == "one_reason":
        assert "cutover_failed reason=bundle_invalid" in result.stdout.splitlines()
        assert result.stdout.strip().endswith("cutover_failed reason=bundle_invalid")
    elif mode == "noise_then_reason":
        assert "az: raw diagnostic noise" not in combined
        assert result.stdout.strip().endswith("cutover_failed reason=arm_read_failed")
    elif mode == "canary_and_reason":
        assert result.stdout.strip().endswith("cutover_failed reason=token_failed")
    elif mode == "no_reason":
        assert "cutover_failed reason=unclassified exit=2" in result.stdout.splitlines()
    else:
        # Reversed redirect discards stderr; fallback must appear and reason must not.
        assert "cutover_failed reason=unclassified exit=2" in result.stdout.splitlines()
        assert "cutover_failed reason=bundle_invalid" not in result.stdout
        assert ">/dev/null 2>&1" in function


def test_every_closed_reason_code_is_reachable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    observed: dict[str, str] = {}

    def record(code: str) -> None:
        observed[code] = code

    # Direct raises / helpers covering the closed set.
    triggers: list[tuple[str, Callable[[], object]]] = []

    def add(code: str, fn: Callable[[], object]) -> None:
        triggers.append((code, fn))

    add(
        cutover.CutoverReason.AZ_ACCOUNT_SHOW_FAILED,
        lambda: (
            monkeypatch.setattr(cutover.subprocess, "run", _failed_az_result),
            cutover.azure_account_subscription(),
        ),
    )
    add(cutover.CutoverReason.TOKEN_EMPTY, lambda: cutover.ArmClient(""))
    add(
        cutover.CutoverReason.TOKEN_FAILED,
        lambda: (
            monkeypatch.setattr(cutover.subprocess, "run", _failed_az_result),
            cutover.ArmClient.from_azure_cli(),
        ),
    )
    add(
        cutover.CutoverReason.ARM_READ_FAILED,
        lambda: cutover.ArmClient(
            "t", opener=lambda *a, **k: (_ for _ in ()).throw(TimeoutError())
        ).request("GET", "/subscriptions/x"),
    )
    add(
        cutover.CutoverReason.ARM_WRITE_FAILED,
        lambda: cutover.ArmClient(
            "t", opener=lambda *a, **k: (_ for _ in ()).throw(TimeoutError())
        ).request("PATCH", "/subscriptions/x", body={"properties": {}}),
    )
    add(
        cutover.CutoverReason.ARM_RESPONSE_INVALID,
        lambda: cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse("not-json")
        ).request("GET", "/subscriptions/x"),
    )
    add(
        cutover.CutoverReason.BUNDLE_INVALID,
        lambda: cutover.read_migration_secret_bundle(io.StringIO("{bad")),
    )
    add(
        cutover.CutoverReason.SELECTED_SECRET_INVALID,
        lambda: cutover.validate_migration_secret_bundle({}, selected_secret="nope"),
    )
    add(
        cutover.CutoverReason.SELECTED_SECRET_UNAVAILABLE,
        lambda: cutover.validate_migration_secret_bundle(
            {}, selected_secret="database-url-v2"
        ),
    )
    add(
        cutover.CutoverReason.VERSIONED_URL_INVALID,
        lambda: cutover.validate_database_url(
            "not-a-url",
            expected_database="production",
            expected_login_role="cosmaneura_app",
            expected_host=cutover.PRODUCTION_DATABASE_HOST,
        ),
    )
    add(
        cutover.CutoverReason.VERSIONED_URL_MISSING,
        lambda: cutover.read_database_url(env_name="MISSING_URL", from_stdin=False),
    )

    def source_invalid() -> None:
        monkeypatch.setenv("BOTH_URL", "x")
        cutover.read_database_url(env_name="BOTH_URL", from_stdin=True)

    add(cutover.CutoverReason.VERSIONED_URL_SOURCE_INVALID, source_invalid)

    add(
        cutover.CutoverReason.DATABASE_VERIFY_TARGET_INVALID,
        lambda: cutover.verify_database_login(
            "postgresql://x",
            expected_database="wrong",
            expected_login_role="cosmaneura_app",
            expected_owner_role="cosmaneura_app_owner",
            schema="public",
        ),
    )

    def psycopg_unavailable() -> None:
        import builtins

        real_import = builtins.__import__

        def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "psycopg":
                raise ImportError("synthetic")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        cutover.verify_database_login(
            "postgresql://x",
            expected_database="production",
            expected_login_role="cosmaneura_app",
            expected_owner_role="cosmaneura_app_owner",
            schema="public",
        )

    add(cutover.CutoverReason.PSYCOPG_UNAVAILABLE, psycopg_unavailable)

    def database_verify_failed() -> None:
        import types

        fake = types.ModuleType("psycopg")

        class PsycopgError(Exception):
            pass

        setattr(fake, "Error", PsycopgError)

        def connect(*a: Any, **k: Any) -> Any:
            raise PsycopgError("synthetic")

        setattr(fake, "connect", connect)
        monkeypatch.setitem(__import__("sys").modules, "psycopg", fake)
        cutover.verify_database_login(
            "postgresql://x",
            expected_database="production",
            expected_login_role="cosmaneura_app",
            expected_owner_role="cosmaneura_app_owner",
            schema="public",
        )

    add(cutover.CutoverReason.DATABASE_VERIFY_FAILED, database_verify_failed)

    add(
        cutover.CutoverReason.WORKLOAD_SHOW_FAILED,
        lambda: (
            monkeypatch.setattr(cutover.subprocess, "run", _failed_az_result),
            cutover.show_workload(
                cutover.WORKLOADS[0],
                subscription_id=_subscription(),
                resource_group="cosmaneura-prod",
            ),
        ),
    )

    def workload_json_invalid() -> None:
        class Result:
            returncode = 0
            stdout = "not-json"
            stderr = ""

        monkeypatch.setattr(cutover.subprocess, "run", lambda *a, **k: Result())
        cutover.show_workload(
            cutover.WORKLOADS[0],
            subscription_id=_subscription(),
            resource_group="cosmaneura-prod",
        )

    add(cutover.CutoverReason.WORKLOAD_JSON_INVALID, workload_json_invalid)
    add(
        cutover.CutoverReason.WORKLOAD_TEMPLATE_INVALID,
        lambda: cutover.database_secret_reference({"properties": {"template": {}}}),
    )
    add(
        cutover.CutoverReason.WORKLOAD_SECRET_CONFIG_INVALID,
        lambda: cutover.configured_secret_names({"properties": {}}),
    )

    def selected_secret_missing() -> None:
        resource = _workload_resource("database-url")
        resource["properties"]["configuration"]["secrets"] = [{"name": "other"}]
        monkeypatch.setattr(cutover, "show_workload", lambda *a, **k: resource)
        cutover.update_database_reference(
            cutover.WORKLOADS[0],
            subscription_id=_subscription(),
            resource_group="cosmaneura-prod",
            secret_name="database-url",
            revision_suffix="suffix",
        )

    add(cutover.CutoverReason.SELECTED_SECRET_MISSING, selected_secret_missing)

    def workload_update_failed() -> None:
        monkeypatch.setattr(
            cutover, "show_workload", lambda *a, **k: _workload_resource("database-url")
        )
        monkeypatch.setattr(cutover.subprocess, "run", _failed_az_result)
        cutover.update_database_reference(
            cutover.WORKLOADS[0],
            subscription_id=_subscription(),
            resource_group="cosmaneura-prod",
            secret_name="database-url-v2",
            revision_suffix="suffix",
        )

    add(cutover.CutoverReason.WORKLOAD_UPDATE_FAILED, workload_update_failed)

    def revision_missing() -> None:
        resource = _workload_resource("database-url")
        resource["properties"].pop("latestRevisionName", None)
        monkeypatch.setattr(cutover, "show_workload", lambda *a, **k: resource)
        cutover.update_database_reference(
            cutover.WORKLOADS[0],
            subscription_id=_subscription(),
            resource_group="cosmaneura-prod",
            secret_name="database-url",
            revision_suffix="suffix",
        )

    add(cutover.CutoverReason.REVISION_MISSING, revision_missing)

    def revision_show_failed() -> None:
        resource = _workload_resource("database-url-v2")
        resource["properties"]["latestRevisionName"] = "rev"
        monkeypatch.setattr(cutover, "show_workload", lambda *a, **k: resource)
        monkeypatch.setattr(cutover.subprocess, "run", _failed_az_result)
        monkeypatch.setattr(cutover.time, "monotonic", lambda: 0.0)
        cutover.verify_revision(
            cutover.WORKLOADS[0],
            subscription_id=_subscription(),
            resource_group="cosmaneura-prod",
            expected_secret="database-url-v2",
            expected_revision_name="rev",
            timeout_seconds=300,
        )

    add(cutover.CutoverReason.REVISION_SHOW_FAILED, revision_show_failed)

    def revision_json_invalid() -> None:
        resource = _workload_resource("database-url-v2")
        resource["properties"]["latestRevisionName"] = "rev"

        class Result:
            returncode = 0
            stdout = "not-json"
            stderr = ""

        monkeypatch.setattr(cutover, "show_workload", lambda *a, **k: resource)
        monkeypatch.setattr(cutover.subprocess, "run", lambda *a, **k: Result())
        monkeypatch.setattr(cutover.time, "monotonic", lambda: 0.0)
        cutover.verify_revision(
            cutover.WORKLOADS[0],
            subscription_id=_subscription(),
            resource_group="cosmaneura-prod",
            expected_secret="database-url-v2",
            expected_revision_name="rev",
            timeout_seconds=300,
        )

    add(cutover.CutoverReason.REVISION_JSON_INVALID, revision_json_invalid)

    def revision_failed() -> None:
        resource = _workload_resource("database-url-v2")
        resource["properties"]["latestRevisionName"] = "rev"
        monkeypatch.setattr(cutover, "show_workload", lambda *a, **k: resource)
        monkeypatch.setattr(
            cutover.subprocess,
            "run",
            lambda *a, **k: _az_json_result(
                {
                    "properties": {
                        "provisioningState": "Failed",
                        "runningState": "Failed",
                    }
                }
            ),
        )
        monkeypatch.setattr(cutover.time, "monotonic", lambda: 0.0)
        cutover.verify_revision(
            cutover.WORKLOADS[0],
            subscription_id=_subscription(),
            resource_group="cosmaneura-prod",
            expected_secret="database-url-v2",
            expected_revision_name="rev",
            timeout_seconds=300,
        )

    add(cutover.CutoverReason.REVISION_FAILED, revision_failed)

    def workload_verify_timeout() -> None:
        resource = _workload_resource("other")
        monkeypatch.setattr(cutover, "show_workload", lambda *a, **k: resource)
        moments = iter((0.0, 1.0, 10.0))
        monkeypatch.setattr(cutover.time, "monotonic", lambda: next(moments))
        monkeypatch.setattr(cutover.time, "sleep", lambda s: None)
        cutover.verify_revision(
            cutover.WORKLOADS[0],
            subscription_id=_subscription(),
            resource_group="cosmaneura-prod",
            expected_secret="database-url-v2",
            expected_revision_name="rev",
            timeout_seconds=5,
        )

    add(cutover.CutoverReason.WORKLOAD_VERIFY_TIMEOUT, workload_verify_timeout)

    # ARM shape codes
    def etag_missing() -> None:
        arm = cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse({"etag": None})
        )
        arm.upsert_versioned_secret(
            "/subscriptions/t/resourceGroups/t/providers/Microsoft.App/containerApps/t",
            old_name="database-url",
            new_name="database-url-v2",
            new_value="postgresql://synthetic",
        )

    add(cutover.CutoverReason.ETAG_MISSING, etag_missing)

    def duplicate_secret_names() -> None:
        responses = iter(
            (
                {"etag": '"e"'},
                {
                    "value": [
                        {"name": "database-url", "value": "a"},
                        {"name": "database-url", "value": "b"},
                    ]
                },
            )
        )
        arm = cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse(next(responses))
        )
        arm.upsert_versioned_secret(
            "/subscriptions/t/resourceGroups/t/providers/Microsoft.App/containerApps/t",
            old_name="database-url",
            new_name="database-url-v2",
            new_value="postgresql://synthetic",
        )

    add(cutover.CutoverReason.DUPLICATE_SECRET_NAMES, duplicate_secret_names)

    def rollback_secret_missing() -> None:
        responses = iter(
            ({"etag": '"e"'}, {"value": [{"name": "other", "value": "x"}]})
        )
        arm = cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse(next(responses))
        )
        arm.upsert_versioned_secret(
            "/subscriptions/t/resourceGroups/t/providers/Microsoft.App/containerApps/t",
            old_name="database-url",
            new_name="database-url-v2",
            new_value="postgresql://synthetic",
        )

    add(cutover.CutoverReason.ROLLBACK_SECRET_MISSING, rollback_secret_missing)

    def versioned_secret_conflict() -> None:
        responses = iter(
            (
                {"etag": '"e"'},
                {
                    "value": [
                        {"name": "database-url", "value": "old"},
                        {"name": "database-url-v2", "value": "different"},
                    ]
                },
            )
        )
        arm = cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse(next(responses))
        )
        arm.upsert_versioned_secret(
            "/subscriptions/t/resourceGroups/t/providers/Microsoft.App/containerApps/t",
            old_name="database-url",
            new_name="database-url-v2",
            new_value="postgresql://synthetic",
        )

    add(cutover.CutoverReason.VERSIONED_SECRET_CONFLICT, versioned_secret_conflict)

    def upsert_verify_timeout() -> None:
        responses = iter(
            (
                {"etag": '"e"'},
                {"value": [{"name": "database-url", "value": "old"}]},
                {},
                {"value": [{"name": "database-url", "value": "old"}]},
                {"value": [{"name": "database-url", "value": "old"}]},
            )
        )
        arm = cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse(next(responses))
        )
        moments = iter((0.0, 1.0, 61.0))
        monkeypatch.setattr(cutover.time, "monotonic", lambda: next(moments))
        monkeypatch.setattr(cutover.time, "sleep", lambda s: None)
        arm.upsert_versioned_secret(
            "/subscriptions/t/resourceGroups/t/providers/Microsoft.App/containerApps/t",
            old_name="database-url",
            new_name="database-url-v2",
            new_value="postgresql://synthetic-new",
        )

    add(cutover.CutoverReason.UPSERT_VERIFY_TIMEOUT, upsert_verify_timeout)

    add(
        cutover.CutoverReason.RECONCILE_EMPTY,
        lambda: cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse({})
        ).reconcile_secret_values("/x", replacements={}, required_names=set()),
    )
    add(
        cutover.CutoverReason.RECONCILE_INVALID,
        lambda: cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse({})
        ).reconcile_secret_values(
            "/x", replacements={"BAD NAME": "x"}, required_names={"database-url"}
        ),
    )
    add(
        cutover.CutoverReason.ROLLBACK_SECRET_PROTECTED,
        lambda: cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse({})
        ).reconcile_secret_values(
            "/x", replacements={"database-url": "x"}, required_names={"database-url"}
        ),
    )

    def non_value_secret() -> None:
        responses = iter(
            (
                {"etag": '"e"'},
                {
                    "value": [
                        {"name": "database-url", "value": "old"},
                        {"name": "database-url-v2", "keyVaultUrl": "https://kv"},
                    ]
                },
            )
        )
        arm = cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse(next(responses))
        )
        arm.reconcile_secret_values(
            "/x",
            replacements={"database-url-v2": "new"},
            required_names={"database-url"},
        )

    add(cutover.CutoverReason.NON_VALUE_SECRET, non_value_secret)

    def reconcile_timeout() -> None:
        responses = iter(
            (
                {"etag": '"e"'},
                {"value": [{"name": "database-url", "value": "old"}]},
                {},
                {"value": [{"name": "database-url", "value": "old"}]},
                {"value": [{"name": "database-url", "value": "old"}]},
            )
        )
        arm = cutover.ArmClient(
            "t", opener=lambda *a, **k: FakeResponse(next(responses))
        )
        moments = iter((0.0, 1.0, 61.0))
        monkeypatch.setattr(cutover.time, "monotonic", lambda: next(moments))
        monkeypatch.setattr(cutover.time, "sleep", lambda s: None)
        arm.reconcile_secret_values(
            "/x",
            replacements={"database-url-v2": "application-value"},
            required_names={"database-url"},
        )

    add(cutover.CutoverReason.RECONCILE_TIMEOUT, reconcile_timeout)

    operator = cutover.CutoverOperator(
        arm=FakeArm(),  # type: ignore[arg-type]
        subscription_id=_subscription(),
        resource_group="cosmaneura-prod",
        old_secret_name="database-url",
        new_secret_name="database-url-v2",
        timeout_seconds=300,
    )

    def preflight_state_invalid() -> None:
        monkeypatch.setattr(
            operator,
            "status",
            lambda: [{"state": "new", "workload": "worker"}]
            + [
                {"state": "old", "workload": workload.label}
                for workload in cutover.WORKLOADS[1:]
            ],
        )
        operator.preflight_old_state()

    add(cutover.CutoverReason.PREFLIGHT_STATE_INVALID, preflight_state_invalid)

    def migration_workload_invalid() -> None:
        bad = cutover.Workload(
            label="migration",
            name="x",
            resource_type="jobs",
            cli_group=("containerapp", "job"),
            revisioned=True,
        )
        monkeypatch.setattr(
            cutover,
            "WORKLOADS",
            tuple(cutover.WORKLOADS[:-1]) + (bad,),
        )
        operator.reconcile_migration_job({}, selected_secret="database-url")

    add(cutover.CutoverReason.MIGRATION_WORKLOAD_INVALID, migration_workload_invalid)
    add(
        cutover.CutoverReason.UNKNOWN_SECRET,
        lambda: operator._switch(cutover.WORKLOADS[0], "unknown-secret"),
    )

    def cutover_rolled_back() -> None:
        monkeypatch.setattr(operator, "preflight_old_state", lambda: None)
        monkeypatch.setattr(operator, "install_versioned_secret", lambda v: None)

        def switch(workload: cutover.Workload, secret_name: str) -> None:
            if secret_name == "database-url-v2":
                raise cutover.CutoverError(
                    cutover.CutoverReason.REVISION_FAILED, "synthetic"
                )

        monkeypatch.setattr(operator, "_switch", switch)
        operator.apply("opaque")

    add(cutover.CutoverReason.CUTOVER_ROLLED_BACK, cutover_rolled_back)

    def cutover_rollback_incomplete() -> None:
        monkeypatch.setattr(operator, "preflight_old_state", lambda: None)
        monkeypatch.setattr(operator, "install_versioned_secret", lambda v: None)

        def switch(workload: cutover.Workload, secret_name: str) -> None:
            raise cutover.CutoverError(
                cutover.CutoverReason.REVISION_FAILED, "synthetic"
            )

        monkeypatch.setattr(operator, "_switch", switch)
        operator.apply("opaque")

    add(cutover.CutoverReason.CUTOVER_ROLLBACK_INCOMPLETE, cutover_rollback_incomplete)

    def rollback_state_invalid() -> None:
        monkeypatch.setattr(
            operator,
            "status",
            lambda: [
                {"state": "unexpected", "workload": workload.label}
                for workload in cutover.WORKLOADS
            ],
        )
        operator.rollback()

    add(cutover.CutoverReason.ROLLBACK_STATE_INVALID, rollback_state_invalid)

    def rollback_incomplete() -> None:
        monkeypatch.setattr(
            operator,
            "status",
            lambda: [
                {"state": "new", "workload": workload.label}
                for workload in cutover.WORKLOADS
            ],
        )

        def switch(workload: cutover.Workload, secret_name: str) -> None:
            raise cutover.CutoverError(
                cutover.CutoverReason.REVISION_FAILED, "synthetic"
            )

        monkeypatch.setattr(operator, "_switch", switch)
        operator.rollback()

    add(cutover.CutoverReason.ROLLBACK_INCOMPLETE, rollback_incomplete)

    for expected, trigger in triggers:
        try:
            with pytest.raises(cutover.CutoverError) as caught:
                trigger()
            assert caught.value.code == expected, (
                f"expected {expected}, got {caught.value.code}"
            )
            record(expected)
        finally:
            monkeypatch.undo()

    # Main-emitted codes (including guards and unclassified).
    monkeypatch.delenv("AZURE_SUBSCRIPTION_ID", raising=False)
    assert cutover.main([]) == 2
    assert (
        capsys.readouterr().err.strip() == "cutover_failed reason=subscription_missing"
    )
    record(cutover.CutoverReason.SUBSCRIPTION_MISSING)

    assert (
        cutover.main(
            [
                "--subscription-id",
                _subscription(),
                "--old-secret-name",
                "database-url",
                "--new-secret-name",
                "database-url",
            ]
        )
        == 2
    )
    assert (
        capsys.readouterr().err.strip()
        == "cutover_failed reason=secret_names_not_distinct"
    )
    record(cutover.CutoverReason.SECRET_NAMES_NOT_DISTINCT)

    assert (
        cutover.main(["--subscription-id", _subscription(), "--timeout-seconds", "1"])
        == 2
    )
    assert capsys.readouterr().err.strip() == "cutover_failed reason=timeout_invalid"
    record(cutover.CutoverReason.TIMEOUT_INVALID)

    assert cutover.main(["--subscription-id", _subscription(), "--rollback"]) == 2
    assert (
        capsys.readouterr().err.strip() == "cutover_failed reason=confirmation_mismatch"
    )
    record(cutover.CutoverReason.CONFIRMATION_MISMATCH)

    assert cutover.main([*_confirm_args(), "--apply"]) == 2
    assert (
        capsys.readouterr().err.strip()
        == "cutover_failed reason=operational_acknowledgement_missing"
    )
    record(cutover.CutoverReason.OPERATIONAL_ACKNOWLEDGEMENT_MISSING)

    monkeypatch.setattr(
        cutover,
        "azure_account_subscription",
        lambda: "11111111-1111-1111-1111-111111111111",
    )
    assert cutover.main(["--subscription-id", _subscription()]) == 1
    assert (
        capsys.readouterr().err.strip() == "cutover_failed reason=subscription_mismatch"
    )
    record(cutover.CutoverReason.SUBSCRIPTION_MISMATCH)

    monkeypatch.setattr(
        cutover,
        "azure_account_subscription",
        lambda: (_ for _ in ()).throw(RuntimeError("x")),
    )
    assert cutover.main(["--subscription-id", _subscription()]) == 1
    assert capsys.readouterr().err.strip() == "cutover_failed reason=unclassified"
    record(cutover.CutoverReason.UNCLASSIFIED)

    monkeypatch.setattr(cutover, "azure_account_subscription", lambda: _subscription())

    def missing_bundle(stream: Any) -> dict[str, str] | None:
        return None

    monkeypatch.setattr(cutover, "read_migration_secret_bundle", missing_bundle)
    monkeypatch.setattr(
        cutover, "validate_migration_secret_bundle", lambda *a, **k: None
    )
    monkeypatch.setattr(
        cutover.ArmClient, "from_azure_cli", classmethod(lambda cls: FakeArm())
    )
    assert cutover.main([*_confirm_args(), "--reconcile-migration-secrets-stdin"]) == 1
    assert (
        capsys.readouterr().err.strip()
        == "cutover_failed reason=migration_secrets_not_loaded"
    )
    record(cutover.CutoverReason.MIGRATION_SECRETS_NOT_LOADED)

    def missing_url(**kwargs: Any) -> str | None:
        return None

    monkeypatch.setattr(cutover, "read_database_url", missing_url)
    monkeypatch.setattr(cutover, "validate_database_url", lambda *a, **k: None)
    monkeypatch.setattr(cutover, "verify_database_login", lambda *a, **k: None)
    assert (
        cutover.main(
            [
                *_confirm_args(),
                "--apply",
                "--acknowledge-startup-alembic",
                "--acknowledge-no-infra-apply-window",
            ]
        )
        == 1
    )
    assert (
        capsys.readouterr().err.strip()
        == "cutover_failed reason=versioned_url_not_loaded"
    )
    record(cutover.CutoverReason.VERSIONED_URL_NOT_LOADED)

    missing = cutover.CutoverReason.all() - set(observed)
    assert missing == set(), f"untested cutover reason codes: {sorted(missing)}"


def test_every_cutover_error_requires_closed_reason_code() -> None:
    codes = cutover.CutoverReason.all()
    assert codes
    for code in sorted(codes):
        error = cutover.CutoverError(code)
        assert error.code == code
        assert error.cause is None
    with pytest.raises(ValueError, match="unknown cutover reason code"):
        cutover.CutoverError("not_in_closed_set")
    with pytest.raises(ValueError, match="unknown cutover cause code"):
        cutover.CutoverError(
            cutover.CutoverReason.CUTOVER_ROLLED_BACK, cause="not_in_closed_set"
        )


def test_source_raises_only_closed_cutover_reason_codes() -> None:
    source = Path(cutover.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    closed = cutover.CutoverReason.all()
    seen: set[str] = set()

    def _record(node: ast.AST) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            raise AssertionError(
                "CutoverError must not take a string-literal reason code"
            )
        if (
            isinstance(node, ast.Attribute)
            and getattr(node.value, "id", None) == "CutoverReason"
        ):
            code = getattr(cutover.CutoverReason, node.attr)
            assert code in closed
            seen.add(code)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            call_name = getattr(node.func, "id", None) or getattr(
                node.func, "attr", None
            )
            if call_name == "CutoverError" and node.args:
                first = node.args[0]
                if isinstance(first, ast.Name) and first.id == "failure_code":
                    continue
                _record(first)
            for keyword in node.keywords:
                if keyword.arg == "failure_code":
                    _record(keyword.value)
    assert seen
    assert {
        cutover.CutoverReason.AZ_ACCOUNT_SHOW_FAILED,
        cutover.CutoverReason.SUBSCRIPTION_MISMATCH,
        cutover.CutoverReason.TOKEN_FAILED,
        cutover.CutoverReason.TOKEN_EMPTY,
        cutover.CutoverReason.UNCLASSIFIED,
    } <= seen


def test_docs_mention_stderr_reason_line() -> None:
    docs = (ROOT / "docs" / "POSTGRES_APPLICATION_ROLE_CUTOVER.md").read_text(
        encoding="utf-8"
    )
    assert "cutover_failed reason=<code>" in docs
    assert "stderr" in docs
