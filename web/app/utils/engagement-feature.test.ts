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

const STAGING_URL = "https://staging-app.cosmaneura.com/"
const PROD_URL = "https://app.cosmaneura.com/"
const PROD_ONLY = onlyIn(PROD_BETA, STAGING_BETA_DIGESTS)

describe("isEngagementEnabled", () => {
  afterEach(() => vi.unstubAllEnvs())

  it("enables every production account by default (everyone-on)", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    for (const alias of PROD_BETA.keys()) {
      expect(isEngagementEnabled(alias)).toBe(true)
    }
    expect(isEngagementEnabled("new-signup@example.test")).toBe(true)
  })

  it("restores today's allowlist when the off switch is set", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
    for (const alias of PROD_BETA.keys()) {
      expect(isEngagementEnabled(alias)).toBe(true)
    }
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
