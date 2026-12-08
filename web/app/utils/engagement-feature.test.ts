import { afterEach, describe, expect, it, vi } from "vitest"

import {
  PROD_BETA,
  STAGING_BETA,
  STAGING_BETA_DIGESTS,
  onlyIn,
} from "../../test/allowlist-aliases"
import { isEngagementEnabled } from "./engagement-feature"

// Real cohort members are reached through synthetic aliases (see
// test/allowlist-aliases.ts); every other address is hashed by the real code.
vi.mock("./email-allowlist", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./email-allowlist")>()
  const { aliasDigest } = await import("../../test/allowlist-aliases")
  return {
    ...actual,
    isEmailInAllowlist: (email: string, digests: ReadonlySet<string>) =>
      digests.has(aliasDigest(email) ?? actual.emailDigest(email)),
  }
})

// The engagement "personality" badge shares the beta allowlist with Zoom, so it
// must gate to exactly the same cohort per environment (see beta-access.ts).
const STAGING_URL = "https://staging-app.cosmaneura.com/"
const PROD_URL = "https://app.cosmaneura.com/"
const PROD_ONLY = onlyIn(PROD_BETA, STAGING_BETA_DIGESTS)

describe("isEngagementEnabled", () => {
  afterEach(() => vi.unstubAllEnvs())

  it("enables prod beta accounts in production", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    for (const alias of PROD_BETA.keys()) {
      expect(isEngagementEnabled(alias)).toBe(true)
    }
  })

  it("disables non-allowlisted doctors in production", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    expect(isEngagementEnabled("random@example.test")).toBe(false)
  })

  it("enables the test account and pilot cohort in staging", () => {
    vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
    expect(isEngagementEnabled("zoom-reviewer@cosmaneura.com")).toBe(true)
    for (const alias of STAGING_BETA.keys()) {
      expect(isEngagementEnabled(alias)).toBe(true)
    }
    for (const alias of PROD_ONLY)
      expect(isEngagementEnabled(alias)).toBe(false)
  })

  it("returns false for null or empty email", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    expect(isEngagementEnabled(null)).toBe(false)
    expect(isEngagementEnabled("")).toBe(false)
  })
})
