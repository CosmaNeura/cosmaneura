import { afterEach, describe, expect, it, vi } from "vitest"

import {
  PROD_BETA,
  STAGING_BETA,
  STAGING_BETA_DIGESTS,
  onlyIn,
} from "../../test/allowlist-aliases"
import { isBetaUserEnabled } from "./beta-access"
import { isZoomEnabled } from "./zoom-feature"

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

// Staging and production have separate allowlists, so the environment must be
// detected reliably. import.meta.env.MODE is always "production" in deployed
// builds (react-router build with no --mode), so staging is detected from
// VITE_PYTHON_URL instead.
const STAGING_URL = "https://staging-app.cosmaneura.com/"
const PROD_URL = "https://app.cosmaneura.com/"
const LAB_EMAILS = [
  "scribe-lab-a+clerk_test@cosmaneura.com",
  "scribe-lab-b+clerk_test@cosmaneura.com",
]

const PROD_ONLY = onlyIn(PROD_BETA, STAGING_BETA_DIGESTS)

describe("isZoomEnabled", () => {
  afterEach(() => vi.unstubAllEnvs())

  describe("synthetic lab accounts", () => {
    it.each(LAB_EMAILS)("enables only Zoom on exact staging: %s", (email) => {
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      expect(isZoomEnabled(email)).toBe(true)
      expect(isZoomEnabled(` ${email.toUpperCase()} `)).toBe(true)
      expect(isBetaUserEnabled(email)).toBe(false)
    })

    it.each([
      PROD_URL,
      "http://staging-app.cosmaneura.com",
      "https://staging-app.cosmaneura.com.evil.invalid",
      "https://evil.invalid/staging-app.cosmaneura.com",
      "https://evil.invalid?origin=staging-app.cosmaneura.com",
      "https://staging-app.cosmaneura.com@evil.invalid",
      "https://user:pass@staging-app.cosmaneura.com",
      "https://staging-app.cosmaneura.com:8443",
      "https://staging-app.cosmaneura.com/unexpected",
      "https://staging-app.cosmaneura.com/?unexpected=1",
      "https://staging-app.cosmaneura.com/#unexpected",
      "//staging-app.cosmaneura.com",
      "staging-app.cosmaneura.com",
      "",
    ])("denies lab accounts for other or malformed origins: %s", (origin) => {
      vi.stubEnv("VITE_PYTHON_URL", origin)
      for (const email of LAB_EMAILS) expect(isZoomEnabled(email)).toBe(false)
    })

    it("does not admit another lab account or lookalike email", () => {
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      expect(isZoomEnabled("scribe-lab-c+clerk_test@cosmaneura.com")).toBe(
        false,
      )
      expect(isZoomEnabled(`${LAB_EMAILS[0]}.invalid`)).toBe(false)
    })
  })

  describe("staging — only the test account", () => {
    it("enables zoom-reviewer@", () => {
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      expect(isZoomEnabled("zoom-reviewer@cosmaneura.com")).toBe(true)
    })

    it("enables every member of the staging beta cohort", () => {
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      for (const alias of STAGING_BETA.keys()) {
        expect(isZoomEnabled(alias)).toBe(true)
      }
    })

    it("disables everyone else, including other prod-allowlisted users", () => {
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      for (const alias of PROD_ONLY) expect(isZoomEnabled(alias)).toBe(false)
      expect(isZoomEnabled("pilot-a@example.test")).toBe(false)
      expect(isZoomEnabled("stranger@example.com")).toBe(false)
    })
  })

  describe("production — only the explicit allowlist", () => {
    it("enables every allowlisted entry", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      for (const alias of PROD_BETA.keys()) {
        expect(isZoomEnabled(alias)).toBe(true)
      }
    })

    it("disables the staging test account", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      expect(isZoomEnabled("zoom-reviewer@cosmaneura.com")).toBe(false)
    })

    it("disables anyone not on the allowlist", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      expect(isZoomEnabled("random@example.test")).toBe(false)
      expect(isZoomEnabled("pilot-a@example.test")).toBe(false)
    })

    it("is case-insensitive", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      expect(isZoomEnabled(PROD_ONLY[0].toUpperCase())).toBe(true)
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      // Real digest path, no alias:
      expect(isZoomEnabled("ZOOM-REVIEWER@cosmaneura.com")).toBe(true)
    })
  })

  it("returns false for null or empty email", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    expect(isZoomEnabled(null)).toBe(false)
    expect(isZoomEnabled("")).toBe(false)
  })
})
