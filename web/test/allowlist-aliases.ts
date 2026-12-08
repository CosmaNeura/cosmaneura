// Test-only synthetic aliases for the committed (hashed) pilot cohorts.
//
// The cohorts in app/utils/beta-access.ts and
// app/utils/reference-toolkit-feature.ts are stored as one-way digests, and the
// real addresses must not appear in tests. Each committed digest gets a
// synthetic example.test alias here, so gate tests can still exercise every
// cohort member. Tests route the alias through `isEmailInAllowlist` with
// `mockAllowlistWithAliases`; any other address is hashed normally.
import { readFileSync } from "node:fs"
import { join } from "node:path"

function committedDigests(file: string, name: string): string[] {
  // vitest runs from web/ (see vitest.config.ts).
  const source = readFileSync(join(process.cwd(), "app/utils", file), "utf8")
  const match = new RegExp(
    `const ${name}\\b[^=]*=\\s*new Set[^(]*\\(\\s*\\[([\\s\\S]*?)\\]`,
  ).exec(source)
  if (!match) throw new Error(`${name} not found in ${file}`)
  return [...match[1].matchAll(/"([0-9a-f]{64})"/g)].map((m) => m[1])
}

function aliases(prefix: string, digests: string[]): Map<string, string> {
  return new Map(
    digests.map((digest, i) => [`${prefix}-${i + 1}@example.test`, digest]),
  )
}

export const PROD_BETA_DIGESTS = committedDigests(
  "beta-access.ts",
  "PROD_BETA_EMAIL_DIGESTS",
)
export const STAGING_BETA_DIGESTS = committedDigests(
  "beta-access.ts",
  "STAGING_BETA_EMAIL_DIGESTS",
)
export const STAGING_TOOLKIT_DIGESTS = committedDigests(
  "reference-toolkit-feature.ts",
  "STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS",
)

export const PROD_BETA = aliases("prod-beta", PROD_BETA_DIGESTS)
export const STAGING_BETA = aliases("staging-beta", STAGING_BETA_DIGESTS)
export const STAGING_TOOLKIT = aliases(
  "staging-toolkit",
  STAGING_TOOLKIT_DIGESTS,
)

const ALL = new Map([...PROD_BETA, ...STAGING_BETA, ...STAGING_TOOLKIT])

/** Aliases whose digest is in `cohort` but not in `other`. */
export function onlyIn(cohort: Map<string, string>, other: string[]): string[] {
  return [...cohort].filter(([, d]) => !other.includes(d)).map(([a]) => a)
}

export function aliasDigest(email: string): string | undefined {
  return ALL.get(email.toLowerCase())
}
