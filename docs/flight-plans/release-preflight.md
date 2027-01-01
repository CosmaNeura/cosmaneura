# Release preflight (read-only)

Tier 2 checklist before John clicks **Release verified candidate**. Synthetic-tested
read-only script only — no live user, workflow, or gate changes.

## Boundaries

Catch known Release failures (staging provenance, preservation/config hash,
watched-path drift, Terraform-only settings, secret *names*, Azure identity,
staging billing) before Release. In scope: `scripts/release_preflight.py`, tests,
this note. Non-goals: dispatch, secret writes, Azure/Stripe mutation, secret values
or raw `az` stderr, Release workflow edits, `release_verified_candidate_gate.py`.

## How to run

```bash
python scripts/release_preflight.py \
  --candidate-sha <40-hex current origin/master HEAD> \
  --staging-run-id <optional successful Deploy Staging Candidate run id> \
  --terraform-apply-run-id <successful Terraform Apply run id> \
  --recall-choice recall_callback_deferred_recall_off
```

`--recall-choice` required. `--json` for machine report. Exit 0 only if all PASS;
`--expect-terraform-setting-change` always STOP (Plan and Apply first).

## Checks

0. `candidate_sha` == `origin/master` HEAD.
1. Successful Deploy Staging Candidate; reuses `verify_release_verified_candidate.py`
   (JohnClem, jobs, artifacts, smoke).
2. Latest successful staging `release.json`: `expected_sha256` vs `observed_sha256`;
   unverifiable → `config_hash_unverifiable`. Baseline `source_sha` for runtime paths.
3. Watched paths from candidate gate (`git show` + AST). Successful master
   `workflow_dispatch` Apply ancestor of candidate; drift → Plan/Apply first.
   Always print Terraform-delivered settings notice.
4. Secret **names** only; `AZURE_*` from env/repo var or secret.
5. `az account show`, subscription match, `get-access-token --query expiresOn` (no
   `listSecrets`, token not in stdout).
6. Staging `STRIPE_BILLING_ENABLED` true (STOP if off).

PASS prints John’s ordered clicks (unquoted values). `release_preflight.py` is not a
watched path. Synthetic fixtures only; no PHI.
