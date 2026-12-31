# Stripe billing turn-on card

Existing users tonight: every current practice stays on emailed invoice; no card is asked for and no new step or wall appears.

PR #1079 (checkout_required_at) is in this code. Confirm it is deployed to production before starting Stage B.

Practices on a trial or comp can no longer pay early; the Pay now button is hidden. Their access does not change.

PR #1079 ships its API and web changes together. If they are ever shipped separately, ship the API first.

## How a production flag changes

Production flags are plain lines in .env.production.backend. A Terraform Production Plan run reads that file from master, and a Terraform Apply run pushes the new values to the API and worker Container Apps as a new revision. There is no vault toggle for these flags; 1Password holds only the Stripe item fields the file points at.

- `.env.production.backend:108` — `export STRIPE_INTEGRATION_ENABLED=true`
- `.env.production.backend:109` — `export STRIPE_BILLING_ENABLED=true`
- `.env.production.backend:110` — `export PUBLIC_ONBOARDING_ENABLED=true`
- `.env.production.backend:111` — `export STRIPE_BILLING_ITEM_ID=bhwmie2die72oewt57waje4kmy`
- `app/configuration/stripe.py:6` — `STRIPE_INTEGRATION_ENABLED = config(`
- `app/configuration/stripe.py:9` — `STRIPE_BILLING_ENABLED = config("STRIPE_BILLING_ENABLED", default=False, cast=bool)`
- `app/configuration/public_onboarding.py:8` — `PUBLIC_ONBOARDING_ENABLED = config(`
- `infra/main.tf:59` — `stripe_billing_enabled_text`
- `infra/variables.tf:521` — `program     = ["just", "direnv_export", ".env.production.backend"]`
- Plan: `.github/workflows/infra_production_plan_local.yml`
- Apply: `.github/workflows/infra_apply_local.yml` (inputs: `production_plan_run_id`, `production_plan_artifact_digest`)

## Preconditions

Preconditions checklist. Items marked John he checks himself in the Stripe dashboard and 1Password; no agent reads them. Items marked Team (CoS) the Chief of Staff checks.

- [ ] **pr_1079_merged_and_deployed** (Team): PR #1079 is merged to master (fee2b56a, 8 Dec 2026); confirm its release is live in production before Stage B
- [ ] **live_prices** (Team (CoS)): Live $89 public and $60 MCD prices exist and are the price-id and mcd-price-id fields (CoS verified the prices). The former $90 public price id belongs on legacy-price-ids so existing $90 subscribers keep working. Checkout and invoices always send an explicit price id and never use the product default.
- [ ] **onepassword_item** (John): One production 1Password item holds the fields secret-key, webhook-secret, account-id, price-id, mcd-price-id and legacy-price-ids (values never leave 1Password). The portal id is not a secret and lives in the env file instead
- [ ] **portal_saved** (John): Step 0. Save the customer portal in the Stripe dashboard at https://dashboard.stripe.com/settings/billing/portal (live mode), with login link off, customer information updates off, switching plans off, pausing off, and cancellation off or at period end only.
- [ ] **portal_id_checked** (Team (CoS)): Step 0b. CoS reads the live bpc_ id read-only with the Stripe connector and checks it against the settings the code requires (app/services/stripe_billing.py:3185-3272). The Build Lead puts that id in the Stage A flip PR as plain, non-secret config. John never pastes it.
- [ ] **webhook_endpoint** (John): The live Stripe webhook endpoint for the production API exists and its signing secret is the webhook-secret field
- [ ] **master_quiet** (Team): Nothing else merges to master between the Plan run and the Apply run (both admit only the exact master tip)

## John's steps (same three for each stage)

1. Merge the flip PR the CTO sends (Merge, then Confirm) - 2 clicks
1. Open Terraform Production Plan and press Run workflow, then the green Run workflow - 2 clicks
1. Open Terraform Apply, press Run workflow, fill the run id and digest from the Plan run summary, press the green Run workflow - 2 clicks plus 2 copies

## Stage A - integration on, billing still off

- **PR change:** .env.production.backend:108 STRIPE_INTEGRATION_ENABLED false -> true, :111 STRIPE_BILLING_ITEM_ID empty -> the production item id, and :117 STRIPE_PORTAL_CONFIGURATION_ID empty -> the bpc_ id from step 0b (plain, non-secret), with the portal-configuration-id op:// line (:132) removed so 1Password cannot override it
- **Live users:** Existing practices keep access and stay on invoice; no card is asked for. Webhooks and seat counts start mirroring existing Stripe subscriptions, and practices that already pay by Stripe subscription get a working Manage billing link in place of the unavailable notice. Checkout stays off.
- **Undo:** Merge a revert of the Stage A PR, then run Plan and Apply again.

## Stage B - billing on

- **When:** After Stage A is live AND the Production Plan's drain/activation preflight reports ready (ready_for_acquisition true), the 24h5m wait is skipped; if the preflight does not report ready, the 24h5m wait is kept.
- **PR change:** .env.production.backend:109 STRIPE_BILLING_ENABLED false -> true and :110 PUBLIC_ONBOARDING_ENABLED false -> true
- **Live users:** Existing practices keep access and stay on invoice. Entitled existing practices see no Pay now button and the API refuses their Checkout. Invoice-lane and exempt practices are refused card Checkout. Only new public sign-ups are stamped for Checkout. Lapsed practices may use Checkout to return.
- **Undo:** Merge a revert of the Stage B PR (billing and public onboarding back to false), then run Plan and Apply again. Keep STRIPE_INTEGRATION_ENABLED true.

## Prices ($60 MCD / $89 public)

- `STRIPE_PRICE_ID` → **$89** per clinician seat per month (public (direct and catholic via price_id_for_practice); 8900 cents list; accepts 8900/9000; licensed monthly recurring per_unit)
- `STRIPE_MCD_PRICE_ID` → **$60** per clinician seat per month (mcd (origin_channel == "mcd" via price_id_for_practice); 6000 cents; licensed monthly recurring per_unit)
- `STRIPE_LEGACY_PRICE_IDS` → **$89** per clinician seat per month (already-bound subscriptions only (not new Checkout); 8900 cents list; accepts 8900/9000; comma-separated legacy price IDs accepted for bound subs at $89 or the former $90; new Checkout uses only the mapped current price)

## Settings and code names

- `STRIPE_INTEGRATION_ENABLED` (`app/configuration/stripe.py`) — gates authenticated Stripe maintenance, signature-ready webhooks, and portal readiness. Production line: `.env.production.backend:108`. Production today: `True`. **Changed in Stage A.**
- `STRIPE_BILLING_ENABLED` (`app/configuration/stripe.py`) — acquisition kill switch; required for stripe_billing_configured() and new Checkout. Production line: `.env.production.backend:109`. Production today: `True`. **Changed in Stage B.**
- `STRIPE_BILLING_ITEM_ID` (`.env.production.backend`) — id of the production Stripe 1Password item; required when the integration is on. It is an item id, not a secret value. Production line: `.env.production.backend:111`. Production today: `bhwmie2die72oewt57waje4kmy`. **Changed in Stage A.**
- `PUBLIC_ONBOARDING_ENABLED` (`app/configuration/public_onboarding.py`) — public self-serve lane flag; public_onboarding_configured() also requires stripe_billing_configured(). Production line: `.env.production.backend:110`. Production today: `True`. **Changed in Stage B.** Wired through infra like STRIPE_BILLING_ENABLED and flipped true with it in Stage B. While it is false, create_practice never stamps checkout_required_at and the /public-onboarding/v1 router stays off. Existing managed and invoice practices stay unstamped forever.
- `STRIPE_PRICE_ID` (`app/configuration/stripe.py`) — public $89 per clinician per month price id.
- `STRIPE_MCD_PRICE_ID` (`app/configuration/stripe.py`) — MCD $60 per clinician per month price id.
- `STRIPE_LEGACY_PRICE_IDS` (`app/configuration/stripe.py`) — accepted bound-subscription legacy price ids ($89 and former $90).
- `STRIPE_WEBHOOK_SECRET` (`app/configuration/stripe.py`) — webhook signing secret setting name only; required for stripe_webhook_configured().
- `STRIPE_SECRET_KEY` (`app/configuration/stripe.py`) — Stripe API secret key setting name only; never printed.
- `STRIPE_ACCOUNT_ID` (`app/configuration/stripe.py`) — expected Stripe account id for runtime and preflight verification.
- `STRIPE_PORTAL_CONFIGURATION_ID` (`app/configuration/stripe.py`) — pinned customer portal configuration (bpc_...); required for acquisition readiness. The code never uses the account default portal implicitly. It requires a bpc_ id, checks its safe shape, and passes it on every portal session. Infra refuses the integration without it.
- `STRIPE_LIVE_MODE` (`app/configuration/stripe.py`) — live vs test mode expectation for key and price checks (already true in production).
- `STRIPE_API_VERSION` (`app/configuration/stripe.py`) — must equal SUPPORTED_STRIPE_API_VERSION for runtime readiness.
- `price_id_for_practice` (`app/services/stripe_billing.py`) — maps origin_channel mcd -> STRIPE_MCD_PRICE_ID; direct/catholic -> STRIPE_PRICE_ID. Checkout always sends line_items[0][price] from this function and invoices send items[0][price]; nothing reads a product default price. A missing or equal price id refuses Checkout before any Stripe call.
- `bill-by-invoice` (`app/cli/__init__.py`) — operator emailed-invoice lane; defaults to dry-run; --no-dry-run creates send_invoice subscription.
- `checkout_required_at` (`app/models/practice.py`) — create-time Checkout marker added by PR #1079. Added by PR #1079 (merged to master 8 Dec 2026). Existing practices stay NULL forever (no backfill), so entitled existing practices are refused new Checkout (409) and see no Pay now button. Lapsed practices may still use Checkout to come back.

## Secrets (name only — never paste values)

- `STRIPE_WEBHOOK_SECRET`
- `STRIPE_SECRET_KEY`

## Post-checks

- **billing_flag_true:** STRIPE_BILLING_ENABLED is true (Stage B)
- **public_onboarding_flag_true:** PUBLIC_ONBOARDING_ENABLED is true (Stage B)
- **integration_still_true:** STRIPE_INTEGRATION_ENABLED remains true
- **acquisition_ready:** stripe_billing_configured() is true in the running app
- **existing_access:** Existing entitled practices still pass entitlement / doctor_access gates
- **no_pay_now_for_existing:** Entitled existing practices (checkout_required_at NULL) see no Pay now button and Checkout returns 409
- **invoice_refuses_card_checkout:** Open invoice-lane practices raise StripeManagedBilling on create_checkout_session
- **only_new_public_signups_stamped:** create_practice stamps checkout_required_at only while public_onboarding_configured() is true; existing managed/invoice rows stay NULL

## Gaps found in code (do not invent names)

- **apply_needs_two_copies** (informational): Terraform Apply requires the Plan run id and attestation digest as typed inputs (required, no default, no lookup). Both are shown on the Plan run summary. A scoped ticket (Apply resolves the Plan run for the same master commit) removes the copy; until it ships the copy step stays.
- **portal_id_fail_closed** (informational): A missing or non-bpc_ id fails closed. The Plan refuses (infra/main.tf:75, enforced at :858 and :1302), and the app reports portal and billing not ready (app/configuration/stripe.py:86-106), so no Checkout. Wrong portal settings are caught only when a portal session opens (app/services/stripe_billing.py:3185-3272, :3279), which refuses the session. Neither the Plan nor the readiness flags check the settings, so step 0b is the settings check before Stage A.

## Related

- `docs/stripe-billing-activation.md`
- `docs/stripe-billing-existing-user-trace.md`
- `scripts/stripe_checkout_activation_preflight.py`
- `ops/production-checks/stage_b_preflight.py`
- `.github/workflows/infra_production_plan_local.yml`
- `.github/workflows/infra_apply_local.yml`

<!-- Generated by scripts/render_billing_turn_on_card.py from docs/billing-turn-on/source.yaml. Do not hand-edit. -->
