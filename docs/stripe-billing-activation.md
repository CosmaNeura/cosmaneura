# Stripe billing activation

Founder turn-on card (generated, machine-checked): [`docs/billing-turn-on/CARD.md`](billing-turn-on/CARD.md). Source of truth: [`docs/billing-turn-on/source.yaml`](billing-turn-on/source.yaml). Agents never flip a production flag: each flip is a one-line `.env.production.backend` PR that John merges, then he runs Terraform Production Plan and Terraform Apply.

There are two current per-clinician monthly prices: public $90 (`STRIPE_PRICE_ID`) and MCD $60 (`STRIPE_MCD_PRICE_ID`). Both must be distinct, USD, licensed monthly recurring per-unit prices in the configured account and mode. Acquisition readiness requires both. Prices are not checked at boot: every Stripe sync, Checkout, seat-sync and invoice operation verifies both first and fails closed for billing only, so a Stripe outage or wrong vault value never stops the app or clinical access. The founder-verified `origin_channel == "mcd"` selects MCD; direct and catholic select public through `price_id_for_practice`. Users cannot select a tier. Quantity is the active clinician seat count. Frozen Checkout retries preserve that tier mapping. `STRIPE_LEGACY_PRICE_IDS` is also read at runtime. Already-bound subscriptions accept either current price or listed $89 legacy prices; a wrong current tier, or an accepted price whose amount or shape drifted, alerts operators without revocation. New Checkout uses only the mapped current price.

**Human prerequisites, outside F1.** Staging: create test-mode $90 and $60 prices and point the staging vault price-id and mcd-price-id fields at them; create the legacy-price-ids vault field (empty is fine until a repoint). Production, before `STRIPE_INTEGRATION_ENABLED` is set to true: create the live $90 public and $60 MCD prices, put today's $89 price ID in the production legacy-price-ids field, then repoint production price-id to the $90 price and set mcd-price-id, in that order. Until then, because today's price-id still points at $89, the runtime price check raises without revocation and the worker applies no fresh Stripe state; the explicit bound-price alert log is not reached on that $89-as-current path; the webhook enqueue step can still mark a bound, non-exempt practice pending_verification on a signed non-entitling or contract-invalid payload; and a practice already past-due may stay paused until the repoint. F1 adds references only; it does not create prices, edit vault items, repoint settings or authorize deployment.

The operator `bill-by-invoice --practice-id … --operator-ref … --reason …` defaults to dry-run. An explicit `--no-dry-run` creates an independent invoice-only Stripe customer and send_invoice subscription, due in 30 days by default (`--days-until-due`). It refuses a non-entitled practice, bound Core subscription, open Checkout, or existing nonterminal invoice operation. It never changes a comp or the Practice Stripe/access fields. Failed payments and seat-sync errors alert operators without blocking access. Reserved operation keys remain in the invoice row on ambiguous failures and must be reconciled before another invoice attempt; there is no resume or void command yet, so reconciling is a manual operator step (follow-up).

This is the required gate for changing `STRIPE_BILLING_ENABLED` from `false`
to `true`. It addresses two properties that the flag itself cannot provide:

- the acquisition flag stops creation of new Checkout Sessions, but an already
  issued Stripe-hosted URL can still complete until Stripe expires it; and
- Stripe retains POST idempotency results for at least 24 hours. The
  `card-required-v1` application release uses a new idempotency namespace, but
  the drain remains required so no pre-change cardless URL survives activation.

Do not describe `STRIPE_BILLING_ENABLED=false` as a hard stop. The integration
and webhook must remain enabled for subscription maintenance, and existing
hosted sessions remain usable until they complete or expire.

## Customer portal configuration

Every customer portal session Core creates names a pinned portal
configuration, `STRIPE_PORTAL_CONFIGURATION_ID` (`bpc_...`, the
`portal-configuration-id` field of the Stripe 1Password item). The pin covers
only Core-created sessions. Stripe still applies the account-default
configuration to portal entry points Core does not control: the no-code
customer portal login link and portal links in Stripe's customer emails. A
Dashboard edit that let customers change their seat quantity or plan there
would bypass Core's seat billing, where an added seat creates a part-month
proration for the next invoice and a removed seat earns no credit.

Before each portal session, the backend retrieves the configuration and
refuses to open the portal unless:

- it has the configured `id` and the deployment's `livemode`;
- `active` is `true`;
- `login_page.enabled` is `false`, so the pinned configuration is never a
  standing no-code entry point;
- `features` names only `customer_update`, `invoice_history`,
  `payment_method_update`, `subscription_cancel`, `subscription_pause`, and
  `subscription_update`,
  each as an object. A feature Stripe adds later is refused until it has been
  reviewed and added to the allowlist in `app/services/stripe_billing.py`;
- optional `features.subscription_pause`, when returned, has `enabled: false`
  exactly. Missing, null, numeric, string, or enabled values inside a returned
  pause feature are refused; omission of the entire feature remains compatible;
- `features.subscription_update` is present with `enabled: false`, so quantity
  and plan changes happen only through Core;
- `features.subscription_cancel` is present with either `enabled: false` or
  `mode: at_period_end`; and
- `features.customer_update` is present with `enabled: false`.

The reviewed configuration also keeps `payment_method_update` and
`invoice_history` enabled and cancellation with `proration_behavior: none`.
A refused configuration, including a configuration id Stripe does not find
(deleted, mistyped, or from another account), returns the same "Billing is not
configured in this environment." response as a missing integration and logs
an error. The practice status reports `billing_management_enabled: false`
while the setting is absent or malformed.

Acquisition readiness requires the setting: `STRIPE_BILLING_ENABLED=true` has
no effect until `STRIPE_PORTAL_CONFIGURATION_ID` is a `bpc_` value. Webhook
ingest and quantity reconciliation do not depend on it, so the dormant
integration-on, acquisition-off state keeps mirroring existing subscriptions
even when the portal is unavailable. Deployment configuration requires the
value whenever `STRIPE_INTEGRATION_ENABLED=true`.

If `STRIPE_SECRET_KEY` is a restricted key (`rk_...`), it needs Customer
portal: Read for the configuration check and Customer portal: Write to create
sessions, in addition to the permissions Core's other Stripe calls need
(account, prices, Checkout Sessions, customers, and subscriptions).

Operator steps, in this order:

1. Create the reviewed configuration in Stripe and record its `bpc_` id in the
   `portal-configuration-id` field of the environment's Stripe 1Password item.
   Do this before setting `STRIPE_INTEGRATION_ENABLED=true` in any
   environment; deployment checks refuse the integration without it.
2. Keep the account-default portal configuration in the same safe shape as the
   pinned one, or never save an account default at all.
3. Keep the no-code customer portal login link disabled.
4. Turn off customer portal links in Stripe's customer emails.

Edit the pinned configuration in Stripe rather than the account default. After
any change, confirm the properties above before relying on the portal.

## Dark deploy and drain

1. Deploy the card-required release with `STRIPE_INTEGRATION_ENABLED=true` and
   `STRIPE_BILLING_ENABLED=false`. Do not change either environment directly as
   part of the code deployment.
2. Confirm every prior revision has stopped serving. Record the later of that
   time and the time acquisition was disabled as `DRAIN_STARTED_AT` in UTC.
   When preparing the Stage B flip PR, also set non-secret
   `STRIPE_DRAIN_STARTED_AT` in `.env.production.backend` to that same ISO-8601
   UTC timestamp (for example `2026-08-24T12:00:00Z`). Do not put the value in
   this activation-automation PR; it ships with the billing-on flip. The
   production Plan reads that reviewed config value and fails closed unless it
   is at least 24 hours and 5 minutes before Plan time.
3. Wait at least 24 hours and 5 minutes. Twenty-four hours is Stripe's maximum
   Checkout Session lifetime; the extra five minutes is the rollout safety
   buffer. A browser with an old URL may still complete during this interval,
   so keep webhooks and reconciliation running.
4. Inventory every price that could have been used to create a CosmaNeura
   Checkout URL. Compare the current backend `STRIPE_PRICE_ID` with the retired
   Cloudflare Pages value and the Stripe dashboard. Put every different older
   value in comma-separated `STRIPE_LEGACY_PRICE_IDS`; an empty value is valid
   only after confirming the current price was the sole historical price.
5. Audit completed retired-website Checkout Sessions in Stripe before
   activation. That legacy flow had no practice reference or metadata, so a
   completed subscription cannot be assigned to a practice automatically.
   Reconcile any such subscriptions before accepting new purchases, and record
   the query time, result count, and disposition in the change record.
6. Run the full-account preflight with the expected Stripe account and complete
   price inventory. The command paginates every open Checkout Session. It
   recognizes CosmaNeura sessions by a valid `practice_` reference or any exact
   inventoried price, including the retired website's direct Checkout links.
   It never prints raw session or practice identifiers.

### Production Plan Stage B gate

Stage B is decided from the OpenTofu plan JSON only: the API app
(`azurerm_container_app.app`) `STRIPE_BILLING_ENABLED` moves from not-true
(absent or false) in before to true in after. On that flip, Plan runs
`scripts/stripe_checkout_activation_preflight.py` in **dry-run only** through
`ops/production-checks/stage_b_preflight.py`. Reviewed `.env.production.backend`
must agree with the plan after value or Plan fails closed. Later plans that keep
billing true in both before and after skip the preflight so routine Plans and
hotfixes are not blocked. Stripe secrets resolve only through the existing
plan-step `OP_SERVICE_ACCOUNT_TOKEN` →
`secrets.OP_PRODUCTION_SERVICE_ACCOUNT_TOKEN` path and the integration-on
`op://` block in `.env.production.backend`. No extra operator click, no
`--apply`, and no session expiration. On a Stage B flip, Plan fails closed with
a clear `::error::` unless `ready_for_acquisition` is true and
`STRIPE_DRAIN_STARTED_AT` is old enough. Unreadable plan JSON, a missing API app
resource or billing attribute, or an `.env`/plan mismatch also fails closed.

```sh
STRIPE_SECRET_KEY='...' \
STRIPE_ACCOUNT_ID='acct_...' \
STRIPE_PRICE_ID='price_...' \
STRIPE_MCD_PRICE_ID='price_...' \
STRIPE_LEGACY_PRICE_IDS='price_old_1,price_old_2' \
python scripts/stripe_checkout_activation_preflight.py \
  --operator-ref '<deployment-ticket-or-change-id>' \
  --drain-started-at "$DRAIN_STARTED_AT" \
  --live-mode \
  --confirm-acquisition-disabled \
  --confirm-old-code-stopped \
  --confirm-price-inventory-complete
```

Omit `--live-mode` for staging/test mode. Store the single JSON output line in
the deployment change record. It is the audit evidence: account/mode checks,
full pagination count, drain timestamps, aggregate classifications, a digest of
the open identifiers, the verified Stripe account/current-and-legacy price
inventory, all three operator confirmations, and the canonical plan digest.

If eligible open sessions remain, review the dry-run evidence and apply that
exact plan:

```sh
STRIPE_SECRET_KEY='...' \
STRIPE_ACCOUNT_ID='acct_...' \
STRIPE_PRICE_ID='price_...' \
STRIPE_MCD_PRICE_ID='price_...' \
STRIPE_LEGACY_PRICE_IDS='price_old_1,price_old_2' \
python scripts/stripe_checkout_activation_preflight.py \
  --operator-ref '<same-deployment-ticket-or-change-id>' \
  --drain-started-at "$DRAIN_STARTED_AT" \
  --live-mode \
  --confirm-acquisition-disabled \
  --confirm-old-code-stopped \
  --confirm-price-inventory-complete \
  --apply \
  --confirm-plan-sha256 '<dry-run-plan-sha256>'
```

Apply expires only open, subscription-mode sessions using an inventoried price,
the expected Stripe mode, a lifetime no longer than 24 hours, and no attached
subscription. An exact inventoried price is sufficient regardless of reference
shape because the retired website flow did not set a practice reference. Each
expiration has a deterministic idempotency key. Anything recognized by a valid
practice reference or inventoried price but failing another invariant blocks the
command and must be reconciled before activation; it is never expired by guess.
After applying, the command performs another full-account scan.

Activation is allowed only when the final evidence has all of:

- `account_verified: true`
- `stripe_account_id` and `checkout_price_ids` exactly match the reviewed
  production inventory
- `acquisition_disabled_confirmed: true`
- `old_code_stopped_confirmed: true`
- `price_inventory_confirmed: true`
- `drain_satisfied: true`
- `eligible_cosmaneura_open_sessions: 0`
- `ambiguous_cosmaneura_open_sessions: 0`
- `ready_for_acquisition: true`
- process exit status `0`

Only then enable acquisition. Keep the integration/webhook flag enabled during
rollback; switch off acquisition first so existing subscriptions, portal flows,
and webhook state continue to reconcile.

## Runtime recovery after activation

Every new request and retrieved open session must report
`payment_method_collection=always`. A cached legacy session is expired remotely
before its local attempt is rotated. If expiration races with completion, the
completed subscription is retrieved and bound instead of starting another.
If the expiration result is ambiguous, no local state is cleared and no second
session is created.

An unusual legacy session may already reference an `incomplete` subscription.
After the session is authoritatively expired, CosmaNeura binds that subscription,
clears the dead hosted-session cache, and returns a retryable conflict. It does
not cancel a possibly billable Stripe object or create a second subscription.
Once Stripe reports `incomplete_expired` or another terminal status, the next
attempt can safely create a card-required replacement.

### Frozen request without a cached Session

If Core froze a Checkout request but lost the provider response, do not clear
the request or create a new attempt manually. First retain a PHI-free copy of
the Stripe Checkout Session inventory used for the decision and hash it. Then
preview the bounded recovery action:

```sh
python -m app.cli reconcile-stripe-checkout \
  --practice-id 'practice_...' \
  --operator-ref '<incident-or-change-id>' \
  --reason '<reason for recovery>' \
  --evidence-reference '<retained-evidence-reference>' \
  --evidence-sha256 '<64-character-sha256>'
```

The command verifies the configured Stripe account, mode, and price; searches
at most ten 100-item pages beginning five minutes before the frozen request;
and refuses partial, duplicate, or conflicting practice matches. Preview mode
does not mutate Core or Stripe.

After checking the preview, repeat the same command with `--apply`. An exact
open Session is bound and expired; a completion race is bound to its
authoritative subscription; and an expired Session is resolved before Core
rotates the attempt. Every applied action writes append-only operator evidence.

If the result is `no_matching_session`, keep
`STRIPE_BILLING_ENABLED=false`, wait until the frozen request is at least 24
hours old, and add both `--apply` and `--confirm-absent`. This is the only path
that may attest the provider Session absent and rotate the attempt without a
remote Session id. The integration/webhook flag must remain enabled throughout
recovery.
