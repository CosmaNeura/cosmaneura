"""Machine-check John's Stripe billing turn-on card and live-user guarantees.

Synthetic data only. No env flips, no secrets as values, no PHI.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from app.models.practice import Practice

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "docs" / "billing-turn-on" / "source.yaml"
CARD = ROOT / "docs" / "billing-turn-on" / "CARD.md"
RENDERER = ROOT / "scripts" / "render_billing_turn_on_card.py"
APPLIES_PENDING_LINE = (
    "This card applies only once PR #1079 (checkout_required_at) is merged and "
    "deployed. Until then, do not start Stage B."
)
APPLIES_PRESENT_LINE = (
    "PR #1079 (checkout_required_at) is in this code. Confirm it is deployed to "
    "production before starting Stage B."
)
TRIAL_COMP_LINE = (
    "Practices on a trial or comp can no longer pay early; the Pay now button is "
    "hidden. Their access does not change."
)
SHIP_ORDER_LINE = (
    "PR #1079 ships its API and web changes together. If they are ever shipped "
    "separately, ship the API first."
)
PROD_ENV = ROOT / ".env.production.backend"
LIVE_USER_LINE = (
    "Existing users tonight: every current practice stays on emailed invoice; "
    "no card is asked for and no new step or wall appears."
)
SECRET_VALUE_PATTERNS = (
    re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]+\b"),
    re.compile(r"\brk_(?:live|test)_[A-Za-z0-9]+\b"),
    re.compile(r"\bwhsec_[A-Za-z0-9]+\b"),
)
NOW = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)


def _load_renderer() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "render_billing_turn_on_card", RENDERER
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _source() -> dict:
    data = yaml.safe_load(SOURCE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _app_python_text() -> str:
    """Application Python only — excludes turn-on docs/scripts that name the gap."""

    chunks: list[str] = []
    for path in (ROOT / "app").rglob("*.py"):
        chunks.append(path.read_text(encoding="utf-8"))
    return "\n".join(chunks)


def _repo_python_text() -> str:
    chunks: list[str] = [_app_python_text()]
    for path in (ROOT / "scripts").rglob("*.py"):
        # The card renderer names the missing marker on purpose; ignore it here.
        if path.name == "render_billing_turn_on_card.py":
            continue
        chunks.append(path.read_text(encoding="utf-8"))
    return "\n".join(chunks)


def test_rendered_card_matches_fresh_render():
    renderer = _load_renderer()
    expected = renderer.render_card(renderer.load_source(SOURCE))
    assert CARD.read_text(encoding="utf-8") == expected


def test_hand_edited_card_fails_drift_check(tmp_path: Path):
    renderer = _load_renderer()
    dirty = tmp_path / "CARD.md"
    dirty.write_text(
        CARD.read_text(encoding="utf-8") + "\n<!-- hand edit -->\n",
        encoding="utf-8",
    )
    assert renderer.main(["--check", "--out", str(dirty)]) == 1


def test_card_first_line_is_live_user_line_and_second_tracks_marker():
    """Line 1 is always the live-user line; line 2 tracks #1079's marker."""

    renderer = _load_renderer()
    source = _source()
    marker_present = renderer.checkout_marker_present(ROOT, source=source)
    body = CARD.read_text(encoding="utf-8").splitlines()
    assert body[0].startswith("# ")
    assert body[1] == ""
    assert body[2] == LIVE_USER_LINE
    assert body[3] == ""
    expected = APPLIES_PRESENT_LINE if marker_present else APPLIES_PENDING_LINE
    assert body[4] == expected
    assert " ".join(str(source["live_user_line"]).split()) == LIVE_USER_LINE
    assert renderer.card_first_line(source) == LIVE_USER_LINE
    assert renderer.card_applies_line(source, marker_present=False) == (
        APPLIES_PENDING_LINE
    )
    assert renderer.card_applies_line(source, marker_present=True) == (
        APPLIES_PRESENT_LINE
    )
    assert marker_present == ("checkout_required_at" in _app_python_text())
    # Either state renders the live-user line first.
    for state in (False, True):
        rendered = renderer.render_card(source, marker_present=state).splitlines()
        assert rendered[2] == LIVE_USER_LINE


def test_trial_comp_and_api_first_lines_are_on_card():
    card = CARD.read_text(encoding="utf-8").splitlines()
    assert TRIAL_COMP_LINE in card
    assert SHIP_ORDER_LINE in card
    assert "ship the API first" in SHIP_ORDER_LINE


def test_flag_mechanism_matches_production_env_and_workflows():
    """Card's file:line claims match .env.production.backend and infra."""

    source = _source()
    mechanism = source["mechanism"]
    for fact in mechanism["facts"]:
        lines = (ROOT / fact["file"]).read_text(encoding="utf-8").splitlines()
        assert fact["text"] in lines[fact["line"] - 1], fact
    env = PROD_ENV.read_text(encoding="utf-8").splitlines()
    assert "export STRIPE_INTEGRATION_ENABLED=true" in env
    assert "export STRIPE_BILLING_ENABLED=true" in env
    assert "export PUBLIC_ONBOARDING_ENABLED=true" in env
    assert "export STRIPE_BILLING_ITEM_ID=bhwmie2die72oewt57waje4kmy" in env
    by_name = {item["name"]: item for item in source["settings"]}
    assert by_name["STRIPE_INTEGRATION_ENABLED"]["before_turn_on"] is True
    assert by_name["STRIPE_BILLING_ENABLED"]["before_turn_on"] is True
    assert by_name["PUBLIC_ONBOARDING_ENABLED"]["before_turn_on"] is True
    assert by_name["STRIPE_INTEGRATION_ENABLED"]["changed_in_stage"] == "A"
    assert by_name["STRIPE_BILLING_ENABLED"]["changed_in_stage"] == "B"
    assert by_name["PUBLIC_ONBOARDING_ENABLED"]["changed_in_stage"] == "B"
    assert by_name["PUBLIC_ONBOARDING_ENABLED"]["prod_line"] == (
        ".env.production.backend:110"
    )
    stage_b = next(stage for stage in source["stages"] if stage["id"] == "B")
    pr_change = " ".join(str(stage_b["pr_change"]).split())
    assert "STRIPE_BILLING_ENABLED false -> true" in pr_change
    assert "PUBLIC_ONBOARDING_ENABLED false -> true" in pr_change
    variables = (ROOT / "infra/variables.tf").read_text(encoding="utf-8")
    assert '"just", "direnv_export", ".env.production.backend"' in variables
    billing_vars = variables[variables.index('variable "python_billing_public_vars"') :]
    billing_vars = billing_vars[: billing_vars.index("}\n}")]
    assert '"STRIPE_INTEGRATION_ENABLED"' in billing_vars
    assert '"STRIPE_BILLING_ENABLED"' in billing_vars
    assert '"PUBLIC_ONBOARDING_ENABLED"' in billing_vars
    plan = (ROOT / mechanism["plan_workflow"]).read_text(encoding="utf-8")
    apply = (ROOT / mechanism["apply_workflow"]).read_text(encoding="utf-8")
    assert "workflow_dispatch" in plan and "workflow_dispatch" in apply
    for name in mechanism["apply_inputs"]:
        assert f"{name}:" in apply
    card = CARD.read_text(encoding="utf-8")
    assert "vault/setting" not in card
    assert ".env.production.backend:109" in card
    assert ".env.production.backend:110" in card
    # Gap remains only while production config omits the flag.
    gaps = {gap["id"] for gap in source["gaps"]}
    assert ("PUBLIC_ONBOARDING_ENABLED" not in PROD_ENV.read_text()) == (
        "public_onboarding_not_wired_in_prod" in gaps
    )
    assert "public_onboarding_not_wired_in_prod" not in gaps


def test_setting_names_on_card_exist_in_code_or_are_pending():
    source = _source()
    code_text = _repo_python_text()
    app_text = _app_python_text()
    card = CARD.read_text(encoding="utf-8")
    for item in source["settings"]:
        name = item["name"]
        assert name in card, f"{name} must appear on the rendered card"
        if item["status"] == "present":
            assert name in (ROOT / item["code"]).read_text(encoding="utf-8"), name
            if item["code"].startswith("app/"):
                assert name in code_text, f"{name} must exist in app/ or scripts/"
        else:
            # Only #1079's marker may be pending; it is pending until in app/.
            assert item["status"] == "pending"
            assert name == "checkout_required_at"
            if name not in app_text:
                assert "**pending #1079**" in card


def test_prices_map_mcd_60_public_89_monthly_per_seat():
    source = _source()
    by_setting = {row["setting"]: row for row in source["prices"]}
    public = by_setting["STRIPE_PRICE_ID"]
    mcd = by_setting["STRIPE_MCD_PRICE_ID"]
    legacy = by_setting["STRIPE_LEGACY_PRICE_IDS"]
    assert public["dollars"] == 89 and public["unit_amount_cents"] == 8900
    assert mcd["dollars"] == 60 and mcd["unit_amount_cents"] == 6000
    assert legacy["unit_amount_cents"] in {8900, 9000} or set(
        legacy.get("accepted_unit_amount_cents", [])
    ) == {8900, 9000}
    for row in (public, mcd):
        assert row["interval"] == "month"
        assert "clinician" in row["per"]
        assert row["currency"] == "usd"

    from app.services import stripe_billing

    assert stripe_billing.PUBLIC_PRICE_UNIT_AMOUNT == 8900
    assert stripe_billing.MCD_PRICE_UNIT_AMOUNT == 6000
    assert stripe_billing.PUBLIC_ACCEPTED_PRICE_UNIT_AMOUNTS == frozenset({8900, 9000})
    assert stripe_billing.LEGACY_PRICE_UNIT_AMOUNTS == frozenset({8900, 9000})
    assert stripe_billing.EXPECTED_PRICE_INTERVAL == "month"
    assert stripe_billing.EXPECTED_PRICE_CURRENCY == "usd"

    mcd_practice = cast(Practice, SimpleNamespace(origin_channel="mcd"))
    public_practice = cast(Practice, SimpleNamespace(origin_channel="direct"))
    # price_id_for_practice reads config; unit-amount helper is the durable map.
    assert stripe_billing.price_unit_amount_for_practice(mcd_practice) == 6000
    assert stripe_billing.price_unit_amount_for_practice(public_practice) == 8900

    tree = ast.parse((ROOT / "app/services/stripe_billing.py").read_text())
    fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "price_id_for_practice"
    )
    src = ast.get_source_segment(
        (ROOT / "app/services/stripe_billing.py").read_text(), fn
    )
    assert src is not None
    assert "STRIPE_MCD_PRICE_ID" in src and "STRIPE_PRICE_ID" in src
    assert 'origin_channel == "mcd"' in src


def test_secrets_appear_by_setting_name_only():
    source = _source()
    card = CARD.read_text(encoding="utf-8")
    for name in source["secrets_by_name_only"]:
        assert name in card
        assert name in {
            "STRIPE_WEBHOOK_SECRET",
            "STRIPE_SECRET_KEY",
        }
    for pattern in SECRET_VALUE_PATTERNS:
        assert pattern.search(card) is None, "card must not embed secret values"
    # YAML source also must not embed secret values.
    raw = SOURCE.read_text(encoding="utf-8")
    for pattern in SECRET_VALUE_PATTERNS:
        assert pattern.search(raw) is None


def _synthetic_practice(**overrides: Any) -> Practice:
    attrs = {
        "billing_exempt": False,
        "billing_exempt_until": None,
        "subscription_status": None,
        "trial_ends_at": None,
        "acquisition_source": "managed",
        "checkout_required_at": None,
        "stripe_subscription_id": None,
        "stripe_customer_id": None,
        "stripe_state_version": 0,
        "late_checkout_refused_at": None,
        "origin_channel": "direct",
        "negotiated_baa_required": False,
        "organization_id": None,
    }
    attrs.update(overrides)
    practice = SimpleNamespace(**attrs)
    for name in (
        "billing_exemption_active",
        "has_authoritative_stripe_subscription_binding",
        "entitled",
    ):
        setattr(practice, name, getattr(Practice, name).__get__(practice))
    return cast(Practice, practice)


@pytest.mark.parametrize(
    "kind,overrides",
    [
        ("exempt", {"billing_exempt": True}),
        (
            "active",
            {
                "subscription_status": "active",
                "stripe_subscription_id": "sub_synthetic_live_user",
                "stripe_customer_id": "cus_synthetic_live_user",
                "stripe_state_version": 1,
            },
        ),
        (
            "trialing",
            {
                "subscription_status": "trialing",
                "trial_ends_at": NOW + timedelta(days=7),
                "stripe_subscription_id": "sub_synthetic_trial",
                "stripe_customer_id": "cus_synthetic_trial",
                "stripe_state_version": 1,
            },
        ),
        ("legacy", {"trial_ends_at": NOW + timedelta(days=14)}),
        (
            "managed_invoice",
            {
                "billing_exempt": True,
                "acquisition_source": "managed",
                "checkout_required_at": None,
            },
        ),
    ],
)
def test_existing_practice_kinds_keep_access_when_billing_configured(
    kind, overrides, monkeypatch
):
    """Stage B flags do not revoke entitlement or stamp existing practices."""
    from app.configuration import public_onboarding as public_onboarding_config
    from app.configuration import stripe as stripe_config

    monkeypatch.setattr(stripe_config, "STRIPE_INTEGRATION_ENABLED", True)
    monkeypatch.setattr(stripe_config, "STRIPE_BILLING_ENABLED", True)
    monkeypatch.setattr(public_onboarding_config, "PUBLIC_ONBOARDING_ENABLED", True)
    assert stripe_config.STRIPE_BILLING_ENABLED is True
    assert public_onboarding_config.PUBLIC_ONBOARDING_ENABLED is True

    practice = _synthetic_practice(**overrides)
    assert practice.checkout_required_at is None
    assert practice.entitled(at=NOW) is True
    before = practice.entitled(at=NOW)
    # Prove against real helpers: acquisition readiness is additive, not revoking.
    assert hasattr(stripe_config, "STRIPE_BILLING_ENABLED")
    assert hasattr(stripe_config, "STRIPE_INTEGRATION_ENABLED")
    assert hasattr(public_onboarding_config, "PUBLIC_ONBOARDING_ENABLED")
    assert before is True and practice.entitled(at=NOW) is True
    assert practice.checkout_required_at is None
    assert kind in {"exempt", "active", "trialing", "legacy", "managed_invoice"}


def test_invoice_and_exempt_paths_block_card_checkout_creation(monkeypatch):
    from app.services import stripe_billing

    exempt = _synthetic_practice(billing_exempt=True)
    with pytest.raises(stripe_billing.StripeManagedBilling):
        stripe_billing.create_checkout_session(
            exempt,
            customer_email="synthetic@example.invalid",
            success_url="https://example.invalid/ok",
            cancel_url="https://example.invalid/cancel",
            now=NOW,
        )

    practice = _synthetic_practice()
    monkeypatch.setattr(
        stripe_billing,
        "_invoice_checkout_is_managed",
        lambda session, row: True,
    )
    with pytest.raises(stripe_billing.StripeManagedBilling):
        stripe_billing.create_checkout_session(
            practice,
            customer_email="synthetic@example.invalid",
            success_url="https://example.invalid/ok",
            cancel_url="https://example.invalid/cancel",
            now=NOW,
        )


def test_public_self_service_without_binding_is_not_entitled():
    """Only post-turn-on public acquisition requires Checkout for entitlement."""
    practice = _synthetic_practice(
        acquisition_source="public_self_service",
        trial_ends_at=NOW + timedelta(days=14),
    )
    assert practice.entitled(at=NOW) is False


def test_checkout_required_at_card_state_matches_tree():
    """Pending on the card until #1079 lands under app/."""
    source = _source()
    marker = [
        item for item in source["settings"] if item["name"] == "checkout_required_at"
    ]
    assert marker
    expected_status = (
        "present" if "checkout_required_at" in _app_python_text() else "pending"
    )
    assert marker[0]["status"] == expected_status
    card = CARD.read_text(encoding="utf-8")
    assert "checkout_required_at" in card
    if "checkout_required_at" in _app_python_text():
        assert "**pending #1079**" not in card
        assert APPLIES_PRESENT_LINE in card
    else:
        assert "**pending #1079**" in card
        assert APPLIES_PENDING_LINE in card


def test_pay_now_hidden_for_entitled_unmarked_practices_once_1079_lands():
    """After #1079, entitled practices without the marker get no Checkout button."""
    panel = (ROOT / "web/app/components/shared/PracticeJoinPanel.tsx").read_text(
        encoding="utf-8"
    )
    assert "if (!practice.billing_enabled)" in panel
    if "checkout_required_at" in _app_python_text():
        assert "practice.checkout_required || !practice.entitled" in panel
    gaps = {gap["id"] for gap in _source()["gaps"]}
    assert "entitled_trial_checkout_affordance" not in gaps
    # Closed: Production Plan runs stage_b_preflight dry-run fail-closed on Stage B.
    assert "drain_preflight_needs_shell" not in gaps


def test_bill_by_invoice_command_and_helper_are_named_on_card():
    card = CARD.read_text(encoding="utf-8")
    assert "bill-by-invoice" in card
    assert "bill_by_invoice" in (ROOT / "app/services/invoice_billing.py").read_text()
    cli = (ROOT / "app/cli/__init__.py").read_text()
    assert '@app.command("bill-by-invoice")' in cli


def test_preflight_script_and_activation_doc_are_linked():
    source = _source()
    related = source["meta"]["related_docs"]
    assert "scripts/stripe_checkout_activation_preflight.py" in related
    assert "ops/production-checks/stage_b_preflight.py" in related
    assert "docs/stripe-billing-activation.md" in related
    card = CARD.read_text(encoding="utf-8")
    assert "stripe_checkout_activation_preflight.py" in card
    assert "stage_b_preflight.py" in card
    activation = (ROOT / "docs/stripe-billing-activation.md").read_text()
    assert "docs/billing-turn-on/CARD.md" in activation


def test_stage_b_when_and_drain_gap_closed_against_plan_gate():
    """Gap closed: Plan runs dry-run Stage B preflight; card When matches source."""
    source = _source()
    stage_b = next(stage for stage in source["stages"] if stage["id"] == "B")
    when = " ".join(str(stage_b["after"]).split())
    assert "Production Plan's drain/activation preflight reports ready" in when
    assert "ready_for_acquisition true" in when
    assert "24h5m wait is skipped" in when
    assert "if the preflight does not report ready, the 24h5m wait is kept" in when
    gaps = {gap["id"] for gap in source["gaps"]}
    assert "drain_preflight_needs_shell" not in gaps
    card = CARD.read_text(encoding="utf-8")
    assert when in card
    assert "drain_preflight_needs_shell" not in card
    plan_workflow = (
        ROOT / ".github/workflows/infra_production_plan_local.yml"
    ).read_text(encoding="utf-8")
    assert "Stage B Stripe checkout drain preflight" in plan_workflow
    assert "ops/production-checks/stage_b_preflight.py" in plan_workflow
    assert (
        "--apply"
        not in plan_workflow.split("Stage B Stripe checkout drain preflight")[1].split(
            "\n      - name:"
        )[0]
    )
    wrapper = (ROOT / "ops/production-checks/stage_b_preflight.py").read_text(
        encoding="utf-8"
    )
    assert "ready_for_acquisition" in wrapper
    assert "build_dry_run_command" in wrapper
    assert 'if "--apply" in command:' in wrapper
    preflight = (ROOT / "scripts/stripe_checkout_activation_preflight.py").read_text(
        encoding="utf-8"
    )
    # Dry-run path returns before any expire POST; apply is the only writer.
    assert "if not apply:\n        return initial_evidence" in preflight
    assert "_expire_session" in preflight
    assert 'f"/checkout/sessions/{session_id}/expire"' in preflight


def test_preconditions_are_a_john_checklist_agents_never_read():
    source = _source()
    card = CARD.read_text(encoding="utf-8")
    assert "no agent reads them" in card
    by_id = {item["id"]: item for item in source["preconditions"]}
    for item_id in ("onepassword_item", "webhook_endpoint", "portal_saved"):
        assert by_id[item_id]["who"] == "john"
        assert f"- [ ] **{item_id}** (John):" in card
    assert by_id["live_prices"]["who"] == "cos"
    assert "- [ ] **live_prices** (Team (CoS)):" in card
    assert by_id["portal_id_checked"]["who"] == "cos"
    assert "- [ ] **portal_id_checked** (Team (CoS)):" in card
    assert "T3" not in card
    env = PROD_ENV.read_text(encoding="utf-8").splitlines()
    # Stage A pins the portal id as plain config; PUBLIC_ONBOARDING shifts the line.
    assert env[116] == (
        "export STRIPE_PORTAL_CONFIGURATION_ID=bpc_1UkYxgIP9zoRZ9Y9TEU8uY8a"
    )
    assert not any(
        "portal-configuration-id" in line
        for line in env
        if line.startswith("export STRIPE_PORTAL_CONFIGURATION_ID=")
    )
    assert ".env.production.backend:108" in card and ":117" in card
    main_tf = (ROOT / "infra/main.tf").read_text(encoding="utf-8")
    assert "STRIPE_PORTAL_CONFIGURATION_ID" in main_tf
    assert 'startswith(local.stripe_portal_configuration_id_value, "bpc_")' in main_tf
    assert "https://dashboard.stripe.com/settings/billing/portal" in card
    assert "portal_pinned" not in by_id
    assert all(item["who"] in {"john", "team", "cos"} for item in by_id.values())
    # Guard against YAML treating " #1079" as a comment and truncating text.
    assert "PR #1079 is merged to master" in card
    assert "added by PR #1079." in card


def test_apply_copy_step_stays_on_card_while_inputs_are_required():
    """Honest card: the copy step stays until Apply resolves the Plan run itself."""
    apply = (ROOT / ".github/workflows/infra_apply_local.yml").read_text(
        encoding="utf-8"
    )
    block = apply[apply.index("production_plan_run_id:") :]
    block = block[: block.index("permissions:")]
    card = CARD.read_text(encoding="utf-8")
    if "required: true" in block:
        assert "2 copies" in card
        assert "apply_needs_two_copies" in card


def test_checkout_sends_explicit_price_and_never_product_default():
    """Checkout and invoices always pass an explicit configured price id."""
    billing = (ROOT / "app/services/stripe_billing.py").read_text(encoding="utf-8")
    invoices = (ROOT / "app/services/invoice_billing.py").read_text(encoding="utf-8")
    assert '"line_items[0][price]": price_id_for_practice(practice)' in billing
    assert '"items[0][price]": price_id' in invoices
    for text in (billing, invoices):
        assert "default_price" not in text
        assert "price_data" not in text


@pytest.mark.parametrize(
    "public,mcd",
    [
        ("", "price_synthetic_mcd"),
        ("price_synthetic_public", ""),
        ("price_synthetic_same", "price_synthetic_same"),
    ],
)
def test_checkout_fails_closed_when_a_price_id_is_missing(monkeypatch, public, mcd):
    """No price id (or one price for both tiers) refuses before any Stripe call."""
    from app.configuration import stripe as stripe_config
    from app.services import stripe_billing

    for name, value in {
        "STRIPE_INTEGRATION_ENABLED": True,
        "STRIPE_BILLING_ENABLED": True,
        "STRIPE_SECRET_KEY": "sk_test_" + "synthetic",
        "STRIPE_LIVE_MODE": False,
        "STRIPE_ACCOUNT_ID": "acct_synthetic",
        "STRIPE_WEBHOOK_SECRET": "whsec_" + "synthetic",
        "STRIPE_PORTAL_CONFIGURATION_ID": "bpc_synthetic",
        "STRIPE_API_VERSION": stripe_config.SUPPORTED_STRIPE_API_VERSION,
        "STRIPE_PRICE_ID": public,
        "STRIPE_MCD_PRICE_ID": mcd,
    }.items():
        monkeypatch.setattr(stripe_config, name, value)
    calls: list[tuple] = []
    monkeypatch.setattr(
        stripe_billing, "_request", lambda *args, **kwargs: calls.append(args)
    )
    # Synthetic plain trial: not managed, no stored binding, no open session.
    monkeypatch.setattr(
        stripe_billing, "_public_checkout_is_managed", lambda *a, **k: False
    )
    monkeypatch.setattr(
        stripe_billing, "_invoice_checkout_is_managed", lambda *a: False
    )
    monkeypatch.setattr(
        stripe_billing, "_has_core_subscription_projection", lambda p: False
    )
    with pytest.raises(
        (stripe_billing.StripeNotConfigured, stripe_billing.StripeStateInvalid)
    ):
        stripe_billing.create_checkout_session(
            _synthetic_practice(
                id="practice_synthetic", stripe_checkout_session_id=None
            ),
            customer_email="synthetic@example.invalid",
            success_url="https://example.invalid/ok",
            cancel_url="https://example.invalid/cancel",
            now=NOW,
        )
    assert calls == []
    with pytest.raises(stripe_billing.StripeStateInvalid):
        stripe_billing._validate_runtime_price(require_active=True)
    assert calls == []
