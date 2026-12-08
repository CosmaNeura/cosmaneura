# Zoom meeting-bot test window: production allowlist cut and restore

Synthetic data only. This runbook authorizes no deploy by itself; a production
deploy still needs John's yes.

## What the cut does

`PROD_ZOOM_EMAILS` in `app/services/zoom_webhooks.py` is cut from 9 accounts to
one: the owner's existing entry (`john@cosmaneura.com`). In production, the
list is read through `zoom_bot_email_allowed` only. Its callers are the Zoom
meeting-bot paths:

- bot dispatch when a meeting starts (`_start_appointment_session`),
- the Zoom schedule page's capture toggle (`capture_available` in
  `GET /schedule`),
- arming and authorizing capture for a meeting
  (`app/services/zoom_capture_authorization.py`).

For the 8 other accounts, only the meeting bot goes away during the test
window. Uploads, notes and sign-in never read this list and stay untouched.
The frontend uses a separate beta list (`web/app/utils/beta-access.ts`) and is
not changed. Staging uses `STAGING_ZOOM_EMAILS`, which is not changed.

## Restore: put the exact original 9 back

Either way, the result is the original file, byte for byte. Both need a normal
PR and deploy.

1. From the repository root, apply the committed restore patch:

   ```sh
   git apply docs/ZOOM_BOT_ALLOWLIST_RESTORE.patch
   ```

2. Or edit `PROD_ZOOM_EMAILS` by hand to exactly this list and delete the
   `TEMPORARY test-window cut` comment above it. The list, in order:

<!-- original-9:start -->
- `dev@cosmaneura.com`
- `greg@mycatholicdoctor.com`
- `kathleen@mycatholicdoctor.com`
- `john@cosmaneura.com`
- `ortegaoscar14@gmail.com`
- `sweeman@fiathealth.org`
- `christa.thornberry@mycatholicdoctor.com`
- `maura.buete@mycatholicdoctor.com`
- `sherin.george@mycatholicdoctor.com`
<!-- original-9:end -->

   (`sweeman@...` and the three after it are the pilot cohort comment group.)

After restoring, delete `tests/offline/zoom_prod_allowlist_cut_test.py` and
`docs/ZOOM_BOT_ALLOWLIST_RESTORE.patch` in the same PR, since they pin the cut.
Then confirm `uv run pytest tests/authority_kernel/zoom_staging_cohort_test.py`
passes.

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
