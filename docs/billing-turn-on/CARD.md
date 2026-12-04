# Stripe billing turn-on card

BLOCKED - do not turn on yet. Existing users tonight: no change. Until the checkout-marker PR merges, turning billing on would offer some existing trial practices an optional 'Add payment now' card prompt.

## What John's one click changes

John flips STRIPE_BILLING_ENABLED from false to true in the live environment vault/setting he already controls. Agents never do this.

- `STRIPE_BILLING_ENABLED`: `false` → `true` — stripe_billing_configured() can become true (when webhook secret, portal configuration, both current prices, and integration readiness are already satisfied), which enables new Checkout Sessions and, when PUBLIC_ONBOARDING_ENABLED is already true, registers the public onboarding capability router.

Does **not** change:

- STRIPE_INTEGRATION_ENABLED (stays true; keep webhooks and maintenance)
- PUBLIC_ONBOARDING_ENABLED (already true; composed readiness follows billing)
- STRIPE_PRICE_ID / STRIPE_MCD_PRICE_ID / STRIPE_LEGACY_PRICE_IDS values
- STRIPE_WEBHOOK_SECRET / STRIPE_SECRET_KEY values
- any Practice entitlement, exemption, trial, or invoice-lane row by itself
- bill-by-invoice history for practices already on send_invoice

## Prices ($60 MCD / $90 public)

- `STRIPE_PRICE_ID` → **$90** per clinician seat per month (public (direct and catholic via price_id_for_practice); 9000 cents; licensed monthly recurring per_unit)
- `STRIPE_MCD_PRICE_ID` → **$60** per clinician seat per month (mcd (origin_channel == "mcd" via price_id_for_practice); 6000 cents; licensed monthly recurring per_unit)
- `STRIPE_LEGACY_PRICE_IDS` → **$89** per clinician seat per month (already-bound subscriptions only (not new Checkout); 8900 cents; comma-separated legacy price IDs accepted for bound subs; new Checkout uses only the mapped current price)

## Settings and code names

- `STRIPE_INTEGRATION_ENABLED` (`app/configuration/stripe.py`) — gates authenticated Stripe maintenance, signature-ready webhooks, and portal readiness. Before: `True`; after click: `True`.
- `STRIPE_BILLING_ENABLED` (`app/configuration/stripe.py`) — acquisition kill switch; required for stripe_billing_configured() and new Checkout. **Changed by the one click.**
- `PUBLIC_ONBOARDING_ENABLED` (`app/configuration/public_onboarding.py`) — public self-serve lane flag; public_onboarding_configured() also requires stripe_billing_configured(). Before: `True`; after click: `True`. Composed readiness turns on with billing. The /public-onboarding/v1 router is registered only when PUBLIC_ONBOARDING_ENABLED and stripe_billing_configured() are both true.
- `STRIPE_PRICE_ID` (`app/configuration/stripe.py`) — public $90 per clinician per month price id.
- `STRIPE_MCD_PRICE_ID` (`app/configuration/stripe.py`) — MCD $60 per clinician per month price id.
- `STRIPE_LEGACY_PRICE_IDS` (`app/configuration/stripe.py`) — accepted bound-subscription legacy price ids (today's $89 class).
- `STRIPE_WEBHOOK_SECRET` (`app/configuration/stripe.py`) — webhook signing secret setting name only; required for stripe_webhook_configured().
- `STRIPE_SECRET_KEY` (`app/configuration/stripe.py`) — Stripe API secret key setting name only; never printed.
- `STRIPE_ACCOUNT_ID` (`app/configuration/stripe.py`) — expected Stripe account id for runtime and preflight verification.
- `STRIPE_PORTAL_CONFIGURATION_ID` (`app/configuration/stripe.py`) — pinned customer portal configuration (bpc_...); required for acquisition readiness.
- `STRIPE_LIVE_MODE` (`app/configuration/stripe.py`) — live vs test mode expectation for key and price checks.
- `STRIPE_API_VERSION` (`app/configuration/stripe.py`) — must equal SUPPORTED_STRIPE_API_VERSION for runtime readiness.
- `price_id_for_practice` (`app/services/stripe_billing.py`) — maps origin_channel mcd -> STRIPE_MCD_PRICE_ID; direct/catholic -> STRIPE_PRICE_ID.
- `bill-by-invoice` (`app/cli/__init__.py (command) / app/services/invoice_billing.py (bill_by_invoice)`) — operator emailed-invoice lane; defaults to dry-run; --no-dry-run creates send_invoice subscription.
- `checkout_required_at` — **missing** from code. requested cutover marker for practices that must take Checkout. Not present anywhere in the repository. There is no Practice field or setting of this name. Existing vs new Checkout duty is not stamped by a checkout_required_at timestamp today.

## Secrets (name only — never paste values)

- `STRIPE_WEBHOOK_SECRET`
- `STRIPE_SECRET_KEY`

## Pre-checks (before the click)

- **integration_on_billing_off:** STRIPE_INTEGRATION_ENABLED is true and STRIPE_BILLING_ENABLED is false
- **prices_distinct:** STRIPE_PRICE_ID and STRIPE_MCD_PRICE_ID are distinct price_ values for $90 and $60
- **legacy_inventory:** STRIPE_LEGACY_PRICE_IDS lists today's $89 class before any production repoint
- **webhook_secret_named:** STRIPE_WEBHOOK_SECRET is set (whsec_...) — reference by setting name only
- **portal_pinned:** STRIPE_PORTAL_CONFIGURATION_ID is a reviewed bpc_ configuration
- **public_onboarding_flag:** PUBLIC_ONBOARDING_ENABLED is already true if the public lane should open with billing
- **drain_preflight:** Run scripts/stripe_checkout_activation_preflight.py to dry-run/apply until ready_for_acquisition is true (see docs/stripe-billing-activation.md)
- **invoice_lane_for_current:** Current practices that should stay on emailed invoice already have an open invoice lane (bill-by-invoice --no-dry-run) and/or an active comp/pilot/paid path; do not rely on a checkout_required_at stamp (missing)

## The one click

John alone sets `STRIPE_BILLING_ENABLED` from `false` to `true` in the environment vault/setting he controls. Agents do not flip this flag, edit env files, Terraform/OpenTofu variables, or live settings.

## Post-checks (after the click)

- **billing_flag_true:** STRIPE_BILLING_ENABLED is true
- **integration_still_true:** STRIPE_INTEGRATION_ENABLED remains true
- **acquisition_ready:** stripe_billing_configured() is true in the running app
- **existing_access:** Existing entitled practices still pass entitlement / doctor_access gates
- **invoice_refuses_card_checkout:** Open invoice-lane practices raise StripeManagedBilling on create_checkout_session
- **new_public_needs_checkout:** New public_self_service practices still require Checkout for entitlement

## How to undo

Flip STRIPE_BILLING_ENABLED back to false first. Keep STRIPE_INTEGRATION_ENABLED true so webhooks, portal, and quantity reconciliation continue. Do not clear STRIPE_WEBHOOK_SECRET or STRIPE_SECRET_KEY as part of undo.

1. Set STRIPE_BILLING_ENABLED=false
1. Confirm stripe_billing_configured() is false and new Checkout creation refuses
1. Confirm STRIPE_INTEGRATION_ENABLED stays true
1. Re-run any operator invoice attention alerts; do not revoke existing access

## Gaps found in code (do not invent names)

- **checkout_required_at_missing** (blocking_for_full_live_user_claim): checkout_required_at does not exist in code. The turn-on cannot stamp "practices created after tonight must Checkout" on a Practice row.
- **entitled_trial_checkout_affordance** (blocking_for_full_live_user_claim): When billing is configured, PracticeJoinPanel.billingActionKind returns "checkout" for entitled practices that are not exempt, not pilot, and not already subscription-manageable. Those owners see an optional "Add payment now" control. That is a new step/affordance relative to billing-off. Backend create_checkout_session still refuses org/exempt/invoice-managed practices (StripeManagedBilling), but a plain managed trial without those protections can start Checkout after the flip.
- **public_onboarding_composed** (informational): public_onboarding_configured() requires stripe_billing_configured(). The public onboarding capability router is therefore dark while billing is off even if PUBLIC_ONBOARDING_ENABLED is already true; the one click opens that composed surface.

## Related

- `docs/stripe-billing-activation.md`
- `docs/stripe-billing-existing-user-trace.md`
- `scripts/stripe_checkout_activation_preflight.py`

<!-- Generated by scripts/render_billing_turn_on_card.py from docs/billing-turn-on/source.yaml. Do not hand-edit. -->
