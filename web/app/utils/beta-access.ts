import { getDeploymentEnvironment } from "./deployment-environment"
import { isEmailInAllowlist } from "./email-allowlist"

// Base per-environment beta allowlist for features gated to specific accounts.
// Zoom retains this base cohort (plus staging-only synthetic accounts in
// zoom-feature.ts). Engagement and terminology share this gate.
//
// Staging and production have separate allowlists. Staging is detected from
// VITE_PYTHON_URL, NOT import.meta.env.MODE: deployed builds run
// `react-router build` with no --mode, so MODE is always "production" and
// isStaging() would never be true. The server mirrors the production list in
// app/services/zoom_webhooks.py.
//
// Cohorts are stored as one-way digests (see email-allowlist.ts), not plaintext
// addresses. Entry order is not significant. To add a pilot, hash the address
// with `python app/services/email_allowlist.py <address>` and add the digest.
//
// Production everyone-on: when VITE_BETA_PROD_OPEN_FOR_EVERYONE is unset or
// anything other than the literal "false", production stops reading the list
// and enables every account. Explicit "false" restores today's allowlist below
// (mixed-version safe: never shrinks access for list members). Staging is
// unchanged.
const STAGING_BETA_EMAIL_DIGESTS: ReadonlySet<string> = new Set([
  "b21241074e1ddca8896fb43acb80babc2450d8c1afdbade9252e16e394cb4e4d",
  "98b2d6355547e19446f010500cfb3df8ce41f89f7df64c885422a9cca7303971",
  "f33f302a32f1ab45181e26d4de1f8f3329442f8103b4b501d933c40097efb3ff",
  "7c1a5ab29792a625654ac2bae2094def383f87a41bd65a1fa4626f8bcbeb8f1a",
  "8c30a75e12fcab0ccc925975fdb8aa5b40580c8cbb245fd58a7d4f80a636f3aa",
])

const PROD_BETA_EMAIL_DIGESTS: ReadonlySet<string> = new Set([
  "f33f302a32f1ab45181e26d4de1f8f3329442f8103b4b501d933c40097efb3ff",
  "7c1a5ab29792a625654ac2bae2094def383f87a41bd65a1fa4626f8bcbeb8f1a",
  "8c30a75e12fcab0ccc925975fdb8aa5b40580c8cbb245fd58a7d4f80a636f3aa",
  "98b2d6355547e19446f010500cfb3df8ce41f89f7df64c885422a9cca7303971",
  "9a1675bfd52bedd60e858229bc8efe78551a526780314cd6f8154b7dfbfa401e",
  "65fd965be4c3534da982df0dd589c63ff59004f861ac55ca374e93f3a021fb0d",
  "272e4b5ae0c376675eed1d19485f9f1e7bec3f06ef1ed3207865912a57a5a9c2",
  "0f1ad6cbc35a88ac3002edeee4b89941a4cdbd1c34d6183f17ac3f0fdb39cfaa",
  "994e8ceafadb1f59525c512020e26e177ab4ffcd15ffe786b6c15caf855c95a2",
])

export function isBetaProdOpenForEveryone(): boolean {
  // Default ON. Only the literal string "false" restores today's list.
  return import.meta.env.VITE_BETA_PROD_OPEN_FOR_EVERYONE !== "false"
}

export function isBetaUserEnabled(email: string | null | undefined): boolean {
  if (!email) return false
  const environment = getDeploymentEnvironment()
  if (environment === "unknown") return false
  if (environment === "staging") {
    return isEmailInAllowlist(email, STAGING_BETA_EMAIL_DIGESTS)
  }
  if (environment === "production") {
    if (isBetaProdOpenForEveryone()) return true
    return isEmailInAllowlist(email, PROD_BETA_EMAIL_DIGESTS)
  }
  // Explicit local/dev targets keep the production beta cohort (legacy).
  return isEmailInAllowlist(email, PROD_BETA_EMAIL_DIGESTS)
}
