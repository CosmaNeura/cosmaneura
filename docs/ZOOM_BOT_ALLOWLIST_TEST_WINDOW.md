# Zoom meeting bot: production everyone-on and allowlist fallback

Synthetic data only. This runbook authorizes no deploy by itself; a production
deploy still needs John's yes.

## What production does now (CTO-45)

Production opens the Zoom meeting bot for every account when
`ZOOM_PROD_OPEN_FOR_EVERYONE` is on. That setting defaults to **true in code**,
so the cutover needs no Terraform Plan/Apply. The same single check,
`zoom_bot_email_allowed` in `app/services/zoom_webhooks.py`, is used by:

- bot dispatch when a meeting starts (`_start_appointment_session`),
- the Zoom schedule page's capture toggle (`capture_available` in
  `GET /schedule`),
- arming and authorizing capture for a meeting
  (`app/services/zoom_capture_authorization.py`).

Staging is unchanged: only `STAGING_ZOOM_EMAILS` (the dedicated reviewer and two
synthetic lab accounts). Those staging-only accounts stay out of production so
one real meeting never gets two bots. That exclusion is not a blocklist for
real users.

The web mirrors production everyone-on for Zoom, the engagement badge, and the
terminology picker via `web/app/utils/beta-access.ts` (default ON;
`VITE_BETA_PROD_OPEN_FOR_EVERYONE=false` restores today's web allowlist). The
medication reference toolkit has its own matching latch
(`REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE` /
`VITE_REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE`).

## Off switch: restore today's allowlist exactly

Set `ZOOM_PROD_OPEN_FOR_EVERYONE=false` (no code revert required). Production
then allows exactly:

- the built-in digest in `PROD_ZOOM_EMAIL_DIGESTS`, plus
- whatever is in `ZOOM_PROD_EXTRA_EMAIL_DIGESTS`

Unset extras keep only the built-in entry. Off never means "nobody."

The built-in and extra digest lists stay in the tree as that fallback. Do not
delete them while the off switch exists.

### Fallback cohort (synthetic placeholders)

The 9 production accounts, as synthetic placeholders (real addresses are not
in the repository): the owner is built in; the other 8 are the extras restore
value.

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

`ZOOM_PROD_EXTRA_EMAIL_DIGESTS` takes SHA-256 digests only, comma-separated,
never addresses. Matching trims and lowercases the address, then hashes with
`cosmaneura-allowlist-v1:` in front. Hash with
`python app/services/email_allowlist.py <address>`.

<!-- restore-value:start -->
```text
export ZOOM_PROD_EXTRA_EMAIL_DIGESTS=f33f302a32f1ab45181e26d4de1f8f3329442f8103b4b501d933c40097efb3ff,7c1a5ab29792a625654ac2bae2094def383f87a41bd65a1fa4626f8bcbeb8f1a,8c30a75e12fcab0ccc925975fdb8aa5b40580c8cbb245fd58a7d4f80a636f3aa,9a1675bfd52bedd60e858229bc8efe78551a526780314cd6f8154b7dfbfa401e,65fd965be4c3534da982df0dd589c63ff59004f861ac55ca374e93f3a021fb0d,272e4b5ae0c376675eed1d19485f9f1e7bec3f06ef1ed3207865912a57a5a9c2,0f1ad6cbc35a88ac3002edeee4b89941a4cdbd1c34d6183f17ac3f0fdb39cfaa,994e8ceafadb1f59525c512020e26e177ab4ffcd15ffe786b6c15caf855c95a2
```
<!-- restore-value:end -->

### Current extras wiring (CTO-24, still the fallback)

`.env.production.backend` may still set `ZOOM_PROD_EXTRA_EMAIL_DIGESTS` to 6 of
the 8 digests above: positions 2, 3, 5, 6, 7 and 8 of the restore value, in
that order. Positions 1 and 4 are held. With everyone-on default ON, those
extras are unused until the off switch is flipped. `tests/infrastructure/test_zoom_prod_extra_digests_deployment.py`
still pins the extras name wiring.

## Rollback

1. **Off switch (no revert):** set `ZOOM_PROD_OPEN_FOR_EVERYONE=false` (and the
   GitHub Actions variable `VITE_BETA_PROD_OPEN_FOR_EVERYONE=false` before the next Release if
   the UI must also fall back). Backend and web ship together on Release (see
   `.github/workflows/release_verified_candidate.yml`).
   For the reference toolkit, use `VITE_REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE=false`.
   Each web setting takes effect when the rebuilt website is released.
2. **Full revert:** revert the everyone-on commit(s). The allowlist lists and
   extras setting remain; behavior returns to the pre-CTO-45 cut.

## What does not change

Uploads, notes, sign-in, Labs (`REFERENCE_LABS_ENABLED`), Stripe/billing,
Scribe, and Recall bot time limits are out of scope. No `automatic_leave` and
no Recall config changes land with this cut.

The "Zoom not connected" banner (`ZoomConnectionAlert`) shows only when
`GET /settings` reports `zoom_had_connection` after Zoom rejected the stored refresh token
and the server cleared both credentials, and
`zoom_connected` is false. `invalid_grant` (marketplace uninstall) and
intentional disconnect delete the row, so those accounts get no banner.
Temporary Zoom errors preserve credentials for the next refresh. Onboarding keeps
"Skip for now".

## Synthetic appointments for the staging test doctor

`scripts/seed_staging_zoom_test_appointments.py` adds one fake patient and three
fake upcoming appointments to the existing staging test doctor
(`zoom-reviewer@cosmaneura.com`). It is a dry run unless `--apply` is given,
refuses anything that does not positively say staging, refuses a
production-looking database, and is safe to rerun. Environment, as in
`docs/testing/STAGING_MANUAL_QA.md`: `PYTHON_ENV=staging`,
`AUTO_MIGRATE_ON_STARTUP=false`, `STAGING_SEED_SYNTHETIC_ONLY=yes`, and the
normal `DATABASE_URL` injected privately. The seed refuses any `DATABASE_URL`
whose query is not exactly `sslmode=verify-full` plus an absolute `sslrootcert`
CA bundle (`sslmode=require` does not check the server certificate). For the
staging database, `scripts/staging_deployment_database_tls.py` rewrites the
normal URL to that form on stdout without printing it anywhere else.

```sh
python scripts/seed_staging_zoom_test_appointments.py \
  --database-host VERIFIED_STAGING_HOST --database-name VERIFIED_STAGING_DATABASE
python scripts/seed_staging_zoom_test_appointments.py --apply \
  --database-host VERIFIED_STAGING_HOST --database-name VERIFIED_STAGING_DATABASE
```
