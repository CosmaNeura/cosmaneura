import { afterEach, describe, expect, it, vi } from "vitest"

import {
  PROD_BETA,
  PROD_BETA_DIGESTS,
  STAGING_BETA,
  STAGING_BETA_DIGESTS,
  onlyIn,
} from "../../test/allowlist-aliases"
import { isBetaProdOpenForEveryone, isBetaUserEnabled } from "./beta-access"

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
const PROD_ONLY = onlyIn(PROD_BETA, STAGING_BETA_DIGESTS)

describe("isBetaUserEnabled", () => {
  afterEach(() => vi.unstubAllEnvs())

  it("keeps the committed cohort sizes (5 staging, 9 production)", () => {
    expect(STAGING_BETA.size).toBe(5)
    expect(PROD_BETA.size).toBe(9)
    expect(PROD_ONLY.length).toBeGreaterThan(0)
  })

  describe("staging — only the test account", () => {
    it("enables zoom-reviewer@ through the real digest path", () => {
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      expect(isBetaUserEnabled("zoom-reviewer@cosmaneura.com")).toBe(true)
      expect(isBetaUserEnabled("Zoom-Reviewer@Cosmaneura.com")).toBe(true)
    })

    it("enables every member of the staging cohort", () => {
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      for (const alias of STAGING_BETA.keys()) {
        expect(isBetaUserEnabled(alias)).toBe(true)
      }
    })

    it("disables everyone else, including other prod-allowlisted users", () => {
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      for (const alias of PROD_ONLY)
        expect(isBetaUserEnabled(alias)).toBe(false)
      expect(isBetaUserEnabled("pilot-a@example.test")).toBe(false)
      expect(isBetaUserEnabled("stranger@example.com")).toBe(false)
    })
  })

  describe("production — everyone-on by default", () => {
    it("defaults the everyone-on latch on", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", undefined)
      expect(isBetaProdOpenForEveryone()).toBe(true)
    })

    it("enables every allowlisted entry and new accounts", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      for (const alias of PROD_BETA.keys()) {
        expect(isBetaUserEnabled(alias)).toBe(true)
      }
      expect(isBetaUserEnabled("new-signup@example.test")).toBe(true)
      expect(isBetaUserEnabled("pilot-a@example.test")).toBe(true)
    })

    it("still returns false for null or empty email", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      expect(isBetaUserEnabled(null)).toBe(false)
      expect(isBetaUserEnabled("")).toBe(false)
    })
  })

  describe("production — off switch restores today's allowlist", () => {
    it("enables every allowlisted entry only", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
      for (const alias of PROD_BETA.keys()) {
        expect(isBetaUserEnabled(alias)).toBe(true)
      }
    })

    it("disables the staging test account", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
      expect(isBetaUserEnabled("zoom-reviewer@cosmaneura.com")).toBe(false)
    })

    it("disables anyone not on the allowlist", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
      expect(isBetaUserEnabled("random@example.test")).toBe(false)
      expect(isBetaUserEnabled("pilot-a@example.test")).toBe(false)
    })

    it("does not let a digest be passed in place of an address", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
      expect(isBetaUserEnabled(PROD_BETA_DIGESTS[0])).toBe(false)
    })

    it("never shrinks access for list members versus everyone-on", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
      for (const alias of PROD_BETA.keys()) {
        expect(isBetaUserEnabled(alias)).toBe(true)
      }
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", undefined)
      for (const alias of PROD_BETA.keys()) {
        expect(isBetaUserEnabled(alias)).toBe(true)
      }
    })
  })

  it("returns false for null or empty email", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    expect(isBetaUserEnabled(null)).toBe(false)
    expect(isBetaUserEnabled("")).toBe(false)
  })

  it.each([
    "https://staging-app.cosmaneura.com.evil.invalid",
    "https://evil.invalid/staging-app.cosmaneura.com",
    "https://evil.invalid?origin=app.cosmaneura.com",
    "https://staging-app.cosmaneura.com@evil.invalid",
    "https://user:pass@staging-app.cosmaneura.com",
    "http://staging-app.cosmaneura.com",
    "https://app.cosmaneura.com:8443",
    "https://preview.example.invalid",
    "not a URL",
    "",
    undefined,
  ])("denies both cohorts for an untrusted target: %s", (url) => {
    vi.stubEnv("VITE_PYTHON_URL", url)
    expect(isBetaUserEnabled("zoom-reviewer@cosmaneura.com")).toBe(false)
    expect(isBetaUserEnabled(PROD_ONLY[0])).toBe(false)
  })

  it("preserves the production beta cohort in explicit local development", () => {
    vi.stubEnv("VITE_PYTHON_URL", "https://api.cosma.localhost/")
    expect(isBetaUserEnabled(PROD_ONLY[0])).toBe(true)
    expect(isBetaUserEnabled("zoom-reviewer@cosmaneura.com")).toBe(false)
  })
})
