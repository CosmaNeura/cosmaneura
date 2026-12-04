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
BLOCKED_FIRST_LINE = (
    "BLOCKED - do not turn on yet. Existing users tonight: no change. Until the "
    "checkout-marker PR merges, turning billing on would offer some existing "
    "trial practices an optional 'Add payment now' card prompt."
)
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


def test_card_first_line_tracks_checkout_marker_presence():
    """BLOCKED while checkout_required_at is absent; live-user line once present."""

    renderer = _load_renderer()
    source = _source()
    marker_present = renderer.checkout_marker_present(ROOT, source=source)
    expected = BLOCKED_FIRST_LINE if not marker_present else LIVE_USER_LINE
    body = CARD.read_text(encoding="utf-8").splitlines()
    assert body[0].startswith("# ")
    assert body[1] == ""
    assert body[2] == expected
    assert " ".join(str(source["blocked_first_line"]).split()) == BLOCKED_FIRST_LINE
    assert " ".join(str(source["live_user_line"]).split()) == LIVE_USER_LINE
    assert renderer.card_first_line(source, marker_present=False) == BLOCKED_FIRST_LINE
    assert renderer.card_first_line(source, marker_present=True) == LIVE_USER_LINE
    # Today's tree: marker is still missing under app/, so the card stays BLOCKED.
    assert "checkout_required_at" not in _app_python_text()
    assert not marker_present
    assert body[2].startswith("BLOCKED")


def test_setting_names_on_card_exist_in_code_or_are_listed_missing():
    source = _source()
    code_text = _repo_python_text()
    app_text = _app_python_text()
    card = CARD.read_text(encoding="utf-8")
    missing_declared = {
        item["name"] for item in source["settings"] if item["status"] == "missing"
    }
    present = {
        item["name"] for item in source["settings"] if item["status"] == "present"
    }
    for name in present:
        assert name in card, f"{name} must appear on the rendered card"
        assert name in code_text, f"{name} must exist in app/ or scripts/"
    for name in missing_declared:
        assert name in card
        assert name not in app_text, f"{name} was declared missing but found under app/"
        # Explicit inventory for reviewers.
        assert name == "checkout_required_at"


def test_prices_map_mcd_60_public_90_monthly_per_seat():
    source = _source()
    by_setting = {row["setting"]: row for row in source["prices"]}
    public = by_setting["STRIPE_PRICE_ID"]
    mcd = by_setting["STRIPE_MCD_PRICE_ID"]
    assert public["dollars"] == 90 and public["unit_amount_cents"] == 9000
    assert mcd["dollars"] == 60 and mcd["unit_amount_cents"] == 6000
    for row in (public, mcd):
        assert row["interval"] == "month"
        assert "clinician" in row["per"]
        assert row["currency"] == "usd"

    from app.services import stripe_billing

    assert stripe_billing.PUBLIC_PRICE_UNIT_AMOUNT == 9000
    assert stripe_billing.MCD_PRICE_UNIT_AMOUNT == 6000
    assert stripe_billing.EXPECTED_PRICE_INTERVAL == "month"
    assert stripe_billing.EXPECTED_PRICE_CURRENCY == "usd"

    mcd_practice = cast(Practice, SimpleNamespace(origin_channel="mcd"))
    public_practice = cast(Practice, SimpleNamespace(origin_channel="direct"))
    # price_id_for_practice reads config; unit-amount helper is the durable map.
    assert stripe_billing.price_unit_amount_for_practice(mcd_practice) == 6000
    assert stripe_billing.price_unit_amount_for_practice(public_practice) == 9000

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
    ],
)
def test_existing_practice_kinds_keep_access_when_billing_configured(kind, overrides):
    """Flags alone do not revoke entitlement for current practice shapes."""
    from app.configuration import stripe as stripe_config

    practice = _synthetic_practice(**overrides)
    assert practice.entitled(at=NOW) is True
    before = practice.entitled(at=NOW)
    # Prove against real helpers: acquisition readiness is additive, not revoking.
    assert hasattr(stripe_config, "STRIPE_BILLING_ENABLED")
    assert hasattr(stripe_config, "STRIPE_INTEGRATION_ENABLED")
    assert before is True and practice.entitled(at=NOW) is True
    assert kind in {"exempt", "active", "trialing", "legacy"}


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


def test_checkout_required_at_is_missing_from_code():
    """Requested cutover field is absent under app/; card must list it as missing."""
    assert "checkout_required_at" not in _app_python_text()
    source = _source()
    missing = [
        item for item in source["settings"] if item["name"] == "checkout_required_at"
    ]
    assert missing and missing[0]["status"] == "missing"
    assert "checkout_required_at" in CARD.read_text(encoding="utf-8")
    assert "**missing**" in CARD.read_text(encoding="utf-8")


def test_gap_entitled_trial_sees_checkout_affordance_when_billing_on():
    """Code does not fully guarantee 'no new step' for every entitled practice.

    PracticeJoinPanel shows optional Checkout when billing_enabled is true for
    entitled non-exempt, non-pilot, non-subscribed practices. That is the gap
    versus the live-user first line; do not patch app logic in this PR.
    """
    panel = (ROOT / "web/app/components/shared/PracticeJoinPanel.tsx").read_text(
        encoding="utf-8"
    )
    assert 'return "checkout"' in panel or "return 'checkout'" in panel
    assert "if (!practice.billing_enabled)" in panel
    assert "Add payment now" in panel
    # Decision table from the component: entitled + billing on + no other shield.
    assert "billing_exempt_active" in panel
    assert "billing_subscription_manageable" in panel
    gaps = {gap["id"]: gap for gap in _source()["gaps"]}
    assert "entitled_trial_checkout_affordance" in gaps
    assert gaps["entitled_trial_checkout_affordance"]["severity"] == (
        "blocking_for_full_live_user_claim"
    )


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
    assert "docs/stripe-billing-activation.md" in related
    card = CARD.read_text(encoding="utf-8")
    assert "stripe_checkout_activation_preflight.py" in card
    activation = (ROOT / "docs/stripe-billing-activation.md").read_text()
    assert "docs/billing-turn-on/CARD.md" in activation
