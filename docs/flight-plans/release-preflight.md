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
  workflow, touching `LIVE_USERS`, editing watched paths such as
  `scripts/release_verified_candidate_gate.py`.
- Affected users/services: none at runtime. Operators run the script locally or
  from an approved read-only shell against staging/production control planes
  only after review.

## How to run

```bash
python scripts/release_preflight.py \
  --candidate-sha <40-hex current origin/master HEAD> \
  --staging-run-id <optional successful Deploy Staging Candidate run id> \
  --terraform-apply-run-id <successful Terraform Apply run id> \
  --recall-choice recall_callback_deferred_recall_off
```

`--recall-choice` is required. Add `--json` for a machine-readable report.
Exit `0` only when every check is PASS. Exit `1` on any STOP. Passing
`--expect-terraform-setting-change` always STOPs with Plan and Apply first.

## Checks

0. `candidate_sha` equals current `origin/master` HEAD (read-only).
1. Successful `Deploy Staging Candidate` for the same candidate SHA; reuse
   `scripts/verify_release_verified_candidate.py` admission checks (JohnClem
   actors, required jobs, publication/release artifacts + SHA256SUMS,
   `source_sha`, `release_contract_result`, smoke healthcheck,
   `deployment_outcome`). Report run id and image digest.
2. Staging effective-configuration fingerprint from the **latest successful**
   staging deploy's `release.json` (`expected_sha256` vs `observed_sha256`).
   Missing/empty/unverifiable sources STOP with `config_hash_unverifiable`.
   Baseline for runtime path drift is that staging run's `source_sha`, not the
   Apply commit. Never PASS without a real comparison; do not rely on an unset
   app env var.
3. Watched production paths — same list as the **candidate's**
   `scripts/release_verified_candidate_gate.py` (`git show <candidate>:…`,
   `paths = [...]` via AST). Apply must be a successful `workflow_dispatch` on
   master whose commit is an ancestor of the candidate. STOP with Terraform
   Plan and Apply needed first on drift. Always note that Stripe price ids and
   other Terraform-delivered settings reach production only via Terraform
   Plan/Apply, never via Release.
4. Required secrets present **by name only**. `AZURE_CLIENT_ID`,
   `AZURE_TENANT_ID`, and `AZURE_SUBSCRIPTION_ID` may be an environment var,
   environment secret, repo var, or repo secret (`vars.X || secrets.X`).
5. Azure identity readiness: `az account show`, subscription match, and
   `get-access-token --query expiresOn` (token value never enters stdout).
   No ARM `listSecrets`.
6. Staging `STRIPE_BILLING_ENABLED` (public env only). Off is STOP (never WARN).

When all PASS, the script prints John’s ordered clicks with unquoted values.

## Safety

- Path `scripts/release_preflight.py` is intentionally **not** on the watched
  production path list, so landing this script never forces a Terraform
  re-Apply by itself.
- Synthetic fixtures only. No PHI. Nobody runs this script until it passes
  review; LIVE_USERS unchanged.
