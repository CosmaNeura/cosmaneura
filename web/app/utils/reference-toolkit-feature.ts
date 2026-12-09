import { getDeploymentEnvironment } from "./deployment-environment"
import { isEmailInAllowlist } from "./email-allowlist"

// Per-environment allowlist for the provider reference toolkit (medication
// registry + resource panel, and the interaction/lab tools that build on it).
//
// This deliberately does NOT use the shared beta allowlist in beta-access.ts.
//
// Mirrors app/services/reference_toolkit_gate.py: staging has an explicit
// cohort; production is open for every account when the everyone-on latch is
// on (default); off restores today's production list (empty). Local is ungated.
// Keep the two lists in sync.
//
// Staging is detected from VITE_PYTHON_URL, NOT import.meta.env.MODE: deployed
// builds run `react-router build` with no --mode, so MODE is always
// "production" and a MODE check would never see staging.

// Cohorts are stored as one-way digests (see email-allowlist.ts), not
// plaintext addresses.
const STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS: ReadonlySet<string> = new Set([
  "98b2d6355547e19446f010500cfb3df8ce41f89f7df64c885422a9cca7303971",
  "f33f302a32f1ab45181e26d4de1f8f3329442f8103b4b501d933c40097efb3ff",
  "7c1a5ab29792a625654ac2bae2094def383f87a41bd65a1fa4626f8bcbeb8f1a",
  "8c30a75e12fcab0ccc925975fdb8aa5b40580c8cbb245fd58a7d4f80a636f3aa",
])

// Fallback when everyone-on is off. Empty today, so off means closed.
const PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS: ReadonlySet<string> =
  new Set<string>([])

export function isReferenceToolkitProdOpenForEveryone(): boolean {
  // Default ON. Only the literal string "false" restores today's empty list.
  return (
    import.meta.env.VITE_REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE !== "false"
  )
}

export function isReferenceToolkitEnabled(
  email: string | null | undefined,
): boolean {
  if (!email) return false

  const environment = getDeploymentEnvironment()

  if (environment === "staging") {
    return isEmailInAllowlist(email, STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS)
  }

  if (environment === "production") {
    if (isReferenceToolkitProdOpenForEveryone()) return true
    return isEmailInAllowlist(email, PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS)
  }

  // Only explicit local dev / test targets are ungated, matching the server.
  return environment === "local"
}

// Core's lab-entry/interpretation pilot has an independent release latch and
// its own cohort check. It must NOT inherit the toolkit everyone-on path:
// Labs stay closed while the toolkit is open for everyone unless this latch
// is on, and even then production uses today's empty explicit list only.
// The server mirrors this in app/services/reference_labs_gate.py.
export function isReferenceLabsEnabled(
  email: string | null | undefined,
): boolean {
  if (import.meta.env.VITE_REFERENCE_LABS_ENABLED !== "true") return false
  if (!email) return false

  const environment = getDeploymentEnvironment()

  if (environment === "staging") {
    return isEmailInAllowlist(email, STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS)
  }

  if (environment === "production") {
    return isEmailInAllowlist(email, PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS)
  }

  return environment === "local"
}
