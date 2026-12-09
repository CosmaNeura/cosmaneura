import { afterEach, describe, expect, it, vi } from "vitest"

import {
  PROD_BETA,
  STAGING_TOOLKIT,
  STAGING_TOOLKIT_DIGESTS,
  onlyIn,
} from "../../test/allowlist-aliases"
import {
  isReferenceLabsEnabled,
  isReferenceToolkitEnabled,
  isReferenceToolkitProdOpenForEveryone,
} from "./reference-toolkit-feature"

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
const LOCAL_URL = "https://api.cosma.localhost/"
const TOOLKIT = [...STAGING_TOOLKIT.keys()]
const MEMBER = TOOLKIT[0]
const BETA_NOT_TOOLKIT = onlyIn(PROD_BETA, STAGING_TOOLKIT_DIGESTS)

describe("isReferenceToolkitEnabled", () => {
  afterEach(() => vi.unstubAllEnvs())

  it("enables every member of the 4-entry pilot cohort on staging", () => {
    vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
    expect(TOOLKIT).toHaveLength(4)
    for (const alias of TOOLKIT) {
      expect(isReferenceToolkitEnabled(alias)).toBe(true)
    }
  })

  it("disables everyone else on staging", () => {
    vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
    expect(isReferenceToolkitEnabled("stranger@example.com")).toBe(false)
    expect(isReferenceToolkitEnabled("pilot-a@example.test")).toBe(false)
  })

  it("matches emails case-insensitively", () => {
    vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
    expect(isReferenceToolkitEnabled(MEMBER.toUpperCase())).toBe(true)
  })

  it("opens production to every account by default", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    expect(isReferenceToolkitProdOpenForEveryone()).toBe(true)
    for (const alias of TOOLKIT) {
      expect(isReferenceToolkitEnabled(alias)).toBe(true)
    }
    expect(isReferenceToolkitEnabled("stranger@example.com")).toBe(true)
    expect(isReferenceToolkitEnabled("new-signup@example.test")).toBe(true)
  })

  it("off switch restores today's empty production list", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    vi.stubEnv("VITE_REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE", "false")
    expect(isReferenceToolkitProdOpenForEveryone()).toBe(false)
    for (const alias of TOOLKIT) {
      expect(isReferenceToolkitEnabled(alias)).toBe(false)
    }
    expect(isReferenceToolkitEnabled("stranger@example.com")).toBe(false)
    expect(BETA_NOT_TOOLKIT.length).toBeGreaterThan(0)
    for (const alias of PROD_BETA.keys()) {
      expect(isReferenceToolkitEnabled(alias)).toBe(false)
    }
  })

  it("is ungated in local dev, matching the server", () => {
    vi.stubEnv("VITE_PYTHON_URL", LOCAL_URL)
    expect(isReferenceToolkitEnabled("anyone@example.com")).toBe(true)
  })

  it("returns false for null or empty email", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    expect(isReferenceToolkitEnabled(null)).toBe(false)
    expect(isReferenceToolkitEnabled("")).toBe(false)
  })

  it.each([
    "https://staging-app.cosmaneura.com.evil.invalid",
    "https://app.cosmaneura.com.evil.invalid",
    "https://evil.invalid/staging-app.cosmaneura.com",
    "https://evil.invalid?origin=staging-app.cosmaneura.com",
    "https://staging-app.cosmaneura.com@evil.invalid",
    "https://user:pass@staging-app.cosmaneura.com",
    "http://staging-app.cosmaneura.com",
    "https://app.cosmaneura.com:8443",
    "https://preview.example.invalid",
    "https://api.cosma.localhost.evil.invalid",
    "not a URL",
    "",
    undefined,
  ])("keeps toolkit and labs closed for an untrusted target: %s", (url) => {
    vi.stubEnv("VITE_PYTHON_URL", url)
    vi.stubEnv("VITE_REFERENCE_LABS_ENABLED", "true")
    for (const email of [MEMBER, "stranger@example.com"]) {
      expect(isReferenceToolkitEnabled(email)).toBe(false)
      expect(isReferenceLabsEnabled(email)).toBe(false)
    }
  })
})

describe("independent lab release gate", () => {
  afterEach(() => vi.unstubAllEnvs())

  it.each([undefined, "false", "1", "TRUE"])(
    "keeps labs off without literal true (%s)",
    (value) => {
      vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
      vi.stubEnv("VITE_REFERENCE_LABS_ENABLED", value)
      expect(isReferenceToolkitEnabled(MEMBER)).toBe(true)
      expect(isReferenceLabsEnabled(MEMBER)).toBe(false)
    },
  )

  it("requires the existing cohort even when the lab build flag is on", () => {
    vi.stubEnv("VITE_REFERENCE_LABS_ENABLED", "true")
    vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
    expect(isReferenceLabsEnabled(MEMBER)).toBe(true)
    expect(isReferenceLabsEnabled("stranger@example.com")).toBe(false)
  })

  it("stays off in production while the toolkit is open for everyone", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    vi.stubEnv("VITE_REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE", undefined)
    expect(isReferenceToolkitEnabled("stranger@example.com")).toBe(true)

    vi.stubEnv("VITE_REFERENCE_LABS_ENABLED", undefined)
    expect(isReferenceLabsEnabled("stranger@example.com")).toBe(false)
    expect(isReferenceLabsEnabled(MEMBER)).toBe(false)

    // Own switch on still uses today's empty prod list — not toolkit everyone-on.
    vi.stubEnv("VITE_REFERENCE_LABS_ENABLED", "true")
    expect(isReferenceLabsEnabled("stranger@example.com")).toBe(false)
    expect(isReferenceLabsEnabled(MEMBER)).toBe(false)
  })

  it("turns on only with its own switch for the staging cohort", () => {
    vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
    vi.stubEnv("VITE_REFERENCE_LABS_ENABLED", "true")
    expect(isReferenceLabsEnabled(MEMBER)).toBe(true)
    expect(isReferenceLabsEnabled("stranger@example.com")).toBe(false)
  })
})
