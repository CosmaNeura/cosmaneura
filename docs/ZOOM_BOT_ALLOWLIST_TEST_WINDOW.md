# Zoom meeting-bot test window: production allowlist cut and restore

Synthetic data only. This runbook authorizes no deploy by itself; a production
deploy still needs John's yes.

## What the cut does

Production allows the Zoom meeting bot for exactly one account: the owner's
built-in entry, `PROD_ZOOM_EMAIL_DIGESTS` in `app/services/zoom_webhooks.py`
(stored as a one-way digest; pilot addresses are not committed in plaintext).
Extra production accounts come only from the configuration setting
`ZOOM_PROD_EXTRA_EMAIL_DIGESTS` (`app/configuration/zoom.py`), whose default is
empty. Unset means exactly one account, as during the test window.

The list is read through `zoom_bot_email_allowed` only. Its callers are the Zoom
meeting-bot paths:

- bot dispatch when a meeting starts (`_start_appointment_session`),
- the Zoom schedule page's capture toggle (`capture_available` in
  `GET /schedule`),
- arming and authorizing capture for a meeting
  (`app/services/zoom_capture_authorization.py`).

For the 8 other accounts, only the meeting bot is off during the test window.
Uploads, notes and sign-in never read this list and stay untouched. The
frontend uses a separate beta list (`web/app/utils/beta-access.ts`); its
cohort is unchanged (it is only stored as digests now). Staging uses `STAGING_ZOOM_EMAILS`, which is not changed.

## Restore: put the 8 other accounts back (a config change, no code patch)

The 9 production accounts, as synthetic placeholders (the real addresses are not
in the repository): the owner is built in, the other 8 are restored by config.

<!-- original-9:start -->
- `pilot-owner@example.test`
- `pilot-a@example.test`
- `pilot-b@example.test`
- `pilot-c@example.test`
- `pilot-d@example.test`
- `pilot-e@example.test`
- `pilot-f@example.test`
- `pilot-g@example.test`
- `pilot-h@example.test`
<!-- original-9:end -->

The setting takes SHA-256 digests only, comma-separated, never addresses. Bad
input (for example an address) stops startup with a clear error instead of being
ignored. Matching is unchanged: the address is trimmed and lowercased, then
hashed with `cosmaneura-allowlist-v1:` in front. To restore the 8 accounts, add this line (it needs the `export`, like every other line in `.env.production.backend`; without it the value is not exported to Terraform):

<!-- restore-value:start -->
```text
export ZOOM_PROD_EXTRA_EMAIL_DIGESTS=f33f302a32f1ab45181e26d4de1f8f3329442f8103b4b501d933c40097efb3ff,7c1a5ab29792a625654ac2bae2094def383f87a41bd65a1fa4626f8bcbeb8f1a,8c30a75e12fcab0ccc925975fdb8aa5b40580c8cbb245fd58a7d4f80a636f3aa,9a1675bfd52bedd60e858229bc8efe78551a526780314cd6f8154b7dfbfa401e,65fd965be4c3534da982df0dd589c63ff59004f861ac55ca374e93f3a021fb0d,272e4b5ae0c376675eed1d19485f9f1e7bec3f06ef1ed3207865912a57a5a9c2,0f1ad6cbc35a88ac3002edeee4b89941a4cdbd1c34d6183f17ac3f0fdb39cfaa,994e8ceafadb1f59525c512020e26e177ab4ffcd15ffe786b6c15caf855c95a2
```
<!-- restore-value:end -->

These are the 8 entries of `PROD_BETA_EMAIL_DIGESTS` in
`web/app/utils/beta-access.ts` other than the owner's built-in digest. To add
or remove one account, hash its address with
`python app/services/email_allowlist.py <address>` and edit the list.

### Current state (CTO-24)

`.env.production.backend` sets `ZOOM_PROD_EXTRA_EMAIL_DIGESTS` to 6 of the 8
digests above: positions 2, 3, 5, 6, 7 and 8 of the restore value, in that
order. Positions 1 and 4 are held until the CTO decides on them; to add one
later, append its digest from the restore value above. The restore value itself
stays the full list of 8. `tests/infrastructure/test_zoom_prod_extra_digests_deployment.py`
pins this. Production changes only after the merge and a reviewed Terraform
Production Plan then Apply.

### Where John sets it

Core production config reaches the app through `.env.production.backend`
(read by `infra/deploy.sh` via `just direnv_export`) and the Terraform
`python_public_vars` name list in `infra/variables.tf`, then the production
Terraform Plan and Apply workflows. `ZOOM_PROD_EXTRA_EMAIL_DIGESTS` is read by
the app today but is deliberately not in either place yet, so nothing in
production changes until it is added. Restoring therefore takes one small infra
PR plus the normal reviewed Plan then Apply (each needs John's yes):

1. Add the `export` line above to `.env.production.backend`.
2. Add `"ZOOM_PROD_EXTRA_EMAIL_DIGESTS"` to `python_public_vars` in
   `infra/variables.tf`, and add the name to the `app`, `worker` and
   `scheduler` lists in `tests/infrastructure/fixtures/production_live_env_names.json`
   (these pin the live variable names).
3. Add `ZOOM_PROD_EXTRA_EMAIL_DIGESTS = ""` next to `ZOOM_WATCHDOG_ENABLED` in
   both stubbed secret maps in `infra/tests/secretless_plan.tftest.hcl`
   (otherwise `tofu test` fails on the missing key). Run `tofu test` and
   `uv run pytest tests/infrastructure` before Plan.
4. Merge, then run the production Terraform Plan, review it, and Apply.

To go back to one account, remove the value (or the line) and Plan/Apply again.
After restoring for good, delete `tests/offline/zoom_prod_allowlist_cut_test.py`
and update the "cut" tests in
`tests/authority_kernel/zoom_staging_cohort_test.py`, since they pin the cut.

The old `docs/ZOOM_BOT_ALLOWLIST_RESTORE.patch` is deleted: it restored the
accounts by editing code, which is no longer how the restore works.

## Synthetic appointments for the staging test doctor

`scripts/seed_staging_zoom_test_appointments.py` adds one fake patient and three
fake upcoming appointments to the existing staging test doctor
(`zoom-reviewer@cosmaneura.com`). It is a dry run unless `--apply` is given,
refuses anything that does not positively say staging, refuses a
production-looking database, and is safe to rerun. Environment, as in
`docs/testing/STAGING_MANUAL_QA.md`: `PYTHON_ENV=staging`,
`AUTO_MIGRATE_ON_STARTUP=false`, `STAGING_SEED_SYNTHETIC_ONLY=yes`, and the
normal `DATABASE_URL` injected privately.

```sh
python scripts/seed_staging_zoom_test_appointments.py \
  --database-host VERIFIED_STAGING_HOST --database-name VERIFIED_STAGING_DATABASE
python scripts/seed_staging_zoom_test_appointments.py --apply \
  --database-host VERIFIED_STAGING_HOST --database-name VERIFIED_STAGING_DATABASE
```
