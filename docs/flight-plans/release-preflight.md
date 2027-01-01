# Release preflight (read-only)

Tier 2: operator checklist before asking John to click
**Release verified candidate**. This flight plan adds a synthetic-tested,
read-only script only. It does not change live users, production config, or
release workflows.

## Outcome and boundaries

- Problem and measurable outcome: catch the known Release failures (missing
  staging provenance, preservation refusal, watched-path drift, Terraform-only
  Stripe price ids, missing secret *names*, Azure identity not ready for
  `database_url_cutover` reconcile, staging billing off) before John is asked
  to click.
- In scope: `scripts/release_preflight.py`, unit tests with fake `gh`/`az`,
  this note.
- Explicit non-goals: dispatching workflows, writing secrets, mutating Azure or
  Stripe, printing secret values or raw `az` stderr, changing the Release
  workflow, touching `LIVE_USERS`.
- Affected users/services: none at runtime. Operators run the script locally or
  from an approved read-only shell against staging/production control planes.

## How to run

```bash
python scripts/release_preflight.py \
  --candidate-sha <40-hex master SHA> \
  --staging-run-id <optional successful Deploy Staging Candidate run id> \
  --terraform-apply-run-id <successful Terraform Apply run id> \
  --recall-choice recall_callback_deferred_recall_off
```

Add `--json` for a machine-readable report. Exit `0` only when every check is
PASS (WARN is allowed). Exit `1` on any STOP.

## Checks

1. Successful `Deploy Staging Candidate` for the **same** candidate SHA; report
   run id and image digest from release artifacts.
2. Staging effective-configuration / preserved runtime still agree with the
   candidate (`docs/flight-plans/staging-runtime-preservation.md`,
   `infra-staging/deploy.sh` `verify_preserved_runtime`). STOP if the candidate
   changes staging runtime env/config preservation will refuse, or the config
   hash differs.
3. Watched production paths — same list as
   `scripts/release_verified_candidate_gate.py` (`paths = [...]` inside `main()`,
   read via `ast` so the gate file itself is never edited) — between the Apply
   run’s commit and the candidate.
   STOP with **Terraform Plan and Apply needed first** on drift. Also flag
   Terraform-delivered settings such as Stripe price ids (`infra/main.tf` env
   from variables / 1Password); Release only swaps the image.
4. Required secrets present **by name only** (GitHub `production` environment
   secrets and migration job secret names). Values are never read or printed.
5. Azure identity readiness for `infra/database_url_cutover.py` migration
   secret reconcile: `az account show`, subscription match, access-token
   success (token discarded), ARM secret-name read success.
6. Staging `STRIPE_BILLING_ENABLED` (public env only). WARN when off: live
   checkout cannot be tested on staging.

When all PASS, the script prints John’s ordered clicks: workflow name, branch
`master`, and each input value
(`github_hosted_fallback_authorized`, `candidate_sha`, `staging_run_id`,
`staging_image_digest`, `terraform_apply_run_id`, and exactly one Recall
attestation true).

## Safety

- Path `scripts/release_preflight.py` is intentionally **not** on the watched
  production path list, so landing this script never forces a Terraform
  re-Apply by itself.
- Synthetic fixtures only. No PHI.
