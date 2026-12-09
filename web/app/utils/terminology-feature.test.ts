import { afterEach, describe, expect, it, vi } from "vitest"

import { PROD_BETA, STAGING_BETA } from "../../test/allowlist-aliases"
import { isTerminologyEnabled } from "./terminology-feature"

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

describe("isTerminologyEnabled", () => {
  afterEach(() => vi.unstubAllEnvs())

  it("opens the picker for every production account by default", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    for (const alias of PROD_BETA.keys()) {
      expect(isTerminologyEnabled(alias)).toBe(true)
    }
    expect(isTerminologyEnabled("new-signup@example.test")).toBe(true)
  })

  it("falls back to today's allowlist when everyone-on is off", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
    for (const alias of PROD_BETA.keys()) {
      expect(isTerminologyEnabled(alias)).toBe(true)
    }
    expect(isTerminologyEnabled("random@example.test")).toBe(false)
  })

  it("keeps staging on today's cohort", () => {
    vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
    for (const alias of STAGING_BETA.keys()) {
      expect(isTerminologyEnabled(alias)).toBe(true)
    }
    expect(isTerminologyEnabled("stranger@example.com")).toBe(false)
  })
})
