import { afterEach, describe, expect, it, vi } from "vitest"

import {
  PROD_BETA,
  STAGING_BETA,
  STAGING_BETA_DIGESTS,
  onlyIn,
} from "../../test/allowlist-aliases"
import { isBetaUserEnabled } from "./beta-access"
import {
  hasRememberedZoomConnection,
  isZoomEnabled,
  rememberZoomConnection,
  shouldShowZoomDisconnectedBanner,
  zoomHadConnectionStorageKey,
} from "./zoom-feature"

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

  describe("production — everyone-on by default", () => {
    it("enables every allowlisted entry and new accounts", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      for (const alias of PROD_BETA.keys()) {
        expect(isZoomEnabled(alias)).toBe(true)
      }
      expect(isZoomEnabled("new-signup@example.test")).toBe(true)
    })

    it("keeps staging reviewer and lab accounts out of production", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      expect(isZoomEnabled("zoom-reviewer@cosmaneura.com")).toBe(false)
      for (const email of LAB_EMAILS) expect(isZoomEnabled(email)).toBe(false)
    })

    it("is case-insensitive for ordinary accounts", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      expect(isZoomEnabled("NEW-SIGNUP@example.test")).toBe(true)
    })
  })

  describe("production — off switch restores today's allowlist", () => {
    it("enables every allowlisted entry only", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
      for (const alias of PROD_BETA.keys()) {
        expect(isZoomEnabled(alias)).toBe(true)
      }
    })

    it("disables the staging test account", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
      expect(isZoomEnabled("zoom-reviewer@cosmaneura.com")).toBe(false)
    })

    it("disables anyone not on the allowlist", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
      expect(isZoomEnabled("random@example.test")).toBe(false)
      expect(isZoomEnabled("pilot-a@example.test")).toBe(false)
    })

    it("never shrinks list-member access versus everyone-on", () => {
      vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
      for (const alias of PROD_BETA.keys()) {
        expect(isZoomEnabled(alias)).toBe(true)
      }
      vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", undefined)
      for (const alias of PROD_BETA.keys()) {
        expect(isZoomEnabled(alias)).toBe(true)
      }
    })
  })

  it("returns false for null or empty email", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    expect(isZoomEnabled(null)).toBe(false)
    expect(isZoomEnabled("")).toBe(false)
  })
})

describe("stored Zoom connection signal", () => {
  afterEach(() => {
    window.localStorage.clear()
  })

  it("remembers a prior connection and reads it back", () => {
    const doctorId = "doctor_testsignal0001"
    expect(hasRememberedZoomConnection(doctorId)).toBe(false)
    rememberZoomConnection(doctorId)
    expect(hasRememberedZoomConnection(doctorId)).toBe(true)
    expect(
      window.localStorage.getItem(zoomHadConnectionStorageKey(doctorId)),
    ).toBe("1")
  })

  it("does not treat another doctor id as connected", () => {
    rememberZoomConnection("doctor_a")
    expect(hasRememberedZoomConnection("doctor_b")).toBe(false)
  })

  it("drives the banner only from the stored signal", () => {
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: false,
        doctorId: "doctor_a",
      }),
    ).toBe(false)
    rememberZoomConnection("doctor_a")
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: false,
        doctorId: "doctor_a",
      }),
    ).toBe(true)
  })
})
