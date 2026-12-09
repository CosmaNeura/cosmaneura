import { createHash } from "node:crypto"
import { readFileSync } from "node:fs"
import { afterEach, describe, expect, it, vi } from "vitest"

import { isBetaUserEnabled } from "./beta-access"
import {
  ALLOWLIST_DIGEST_PREFIX,
  emailDigest,
  isEmailInAllowlist,
  sha256Hex,
} from "./email-allowlist"
import {
  isReferenceLabsEnabled,
  isReferenceToolkitEnabled,
} from "./reference-toolkit-feature"

// Only synthetic addresses and digests appear here. The pilot cohorts' real
// addresses are intentionally not in this file.
const STAGING_URL = "https://staging-app.cosmaneura.com/"
const PROD_URL = "https://app.cosmaneura.com/"

// Produced by app/services/email_allowlist.py (the Python side), so a drift
// between the two implementations fails here.
const PYTHON_VECTORS: Record<string, string> = {
  "pilot-a@example.test":
    "c3cc7946a024721d53439a16dfccc6a7d9de5256012a32ee6dd43ae321487afa",
  "PILOT-A@Example.Test":
    "c3cc7946a024721d53439a16dfccc6a7d9de5256012a32ee6dd43ae321487afa",
  [`${"x".repeat(70)}@example.test`]:
    "dc89c382ae55d82f2cf647793fe4e90a52634f936e46f0d042920635f8e3eb3e",
  "pilot-é@example.test":
    "952d1b10724737f9e8ee93ae44112d35a0d6f7465c249d066d184818e53f15c5",
}

function digestsIn(file: string, name: string): string[] {
  const source = readFileSync(new URL(file, import.meta.url), "utf8")
  const match = new RegExp(
    `const ${name}\\b[^=]*=\\s*new Set[^(]*\\(\\s*\\[([\\s\\S]*?)\\]`,
  ).exec(source)
  expect(match, name).not.toBeNull()
  return [...(match?.[1] ?? "").matchAll(/"([^"]*)"/g)].map((m) => m[1])
}

describe("sha256Hex", () => {
  it("matches the standard test vectors", () => {
    expect(sha256Hex("")).toBe(
      "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    )
    expect(sha256Hex("abc")).toBe(
      "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    )
    expect(
      sha256Hex("abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
    ).toBe("248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1")
  })

  it("agrees with node crypto across block-boundary lengths and unicode", () => {
    for (const length of [1, 54, 55, 56, 57, 63, 64, 65, 119, 120, 200]) {
      const input = "é".repeat(length) + "a".repeat(length)
      expect(sha256Hex(input)).toBe(
        createHash("sha256").update(input, "utf8").digest("hex"),
      )
    }
  })
})

describe("emailDigest", () => {
  it("is the prefixed, lowercased SHA-256 and does not trim", () => {
    expect(ALLOWLIST_DIGEST_PREFIX).toBe("cosmaneura-allowlist-v1:")
    const expected = createHash("sha256")
      .update("cosmaneura-allowlist-v1:pilot-a@example.test")
      .digest("hex")
    expect(emailDigest("Pilot-A@Example.Test")).toBe(expected)
    expect(emailDigest(" pilot-a@example.test ")).not.toBe(expected)
  })

  it("matches the Python implementation", () => {
    for (const [email, digest] of Object.entries(PYTHON_VECTORS)) {
      expect(emailDigest(email)).toBe(digest)
    }
  })

  it("checks membership by digest", () => {
    const cohort = new Set([emailDigest("pilot-a@example.test")])
    expect(isEmailInAllowlist("PILOT-A@example.test", cohort)).toBe(true)
    expect(isEmailInAllowlist("pilot-b@example.test", cohort)).toBe(false)
    expect(isEmailInAllowlist("", cohort)).toBe(false)
  })
})

describe("committed cohorts", () => {
  it("beta cohorts are 5 staging and 9 production unique SHA-256 digests", () => {
    const staging = digestsIn("./beta-access.ts", "STAGING_BETA_EMAIL_DIGESTS")
    const production = digestsIn("./beta-access.ts", "PROD_BETA_EMAIL_DIGESTS")
    expect(staging).toHaveLength(5)
    expect(production).toHaveLength(9)
    for (const list of [staging, production]) {
      expect(new Set(list).size).toBe(list.length)
      for (const entry of list) expect(entry).toMatch(/^[0-9a-f]{64}$/)
    }
  })

  it("the toolkit cohort is 4 unique digests, none in production", () => {
    const staging = digestsIn(
      "./reference-toolkit-feature.ts",
      "STAGING_REFERENCE_TOOLKIT_EMAIL_DIGESTS",
    )
    expect(staging).toHaveLength(4)
    expect(new Set(staging).size).toBe(4)
    for (const entry of staging) expect(entry).toMatch(/^[0-9a-f]{64}$/)
    expect(
      digestsIn(
        "./reference-toolkit-feature.ts",
        "PROD_REFERENCE_TOOLKIT_EMAIL_DIGESTS",
      ),
    ).toEqual([])
  })

  it("source files hold no email addresses", () => {
    for (const file of ["./beta-access.ts", "./reference-toolkit-feature.ts"]) {
      const source = readFileSync(new URL(file, import.meta.url), "utf8")
      expect(source.match(/[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g)).toBeNull()
    }
  })
})

describe("gates reject synthetic addresses on allowlist fallback", () => {
  afterEach(() => vi.unstubAllEnvs())

  it("beta gate: staging and production-off reject synthetic addresses", () => {
    vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
    expect(isBetaUserEnabled("pilot-a@example.test")).toBe(false)
    expect(isBetaUserEnabled(null)).toBe(false)

    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
    expect(isBetaUserEnabled("pilot-a@example.test")).toBe(false)
    expect(isBetaUserEnabled(null)).toBe(false)
  })

  it("toolkit gate: staging and production-off reject synthetic addresses", () => {
    vi.stubEnv("VITE_PYTHON_URL", STAGING_URL)
    expect(isReferenceToolkitEnabled("pilot-a@example.test")).toBe(false)
    expect(isReferenceLabsEnabled("pilot-a@example.test")).toBe(false)

    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    vi.stubEnv("VITE_REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE", "false")
    expect(isReferenceToolkitEnabled("pilot-a@example.test")).toBe(false)
    expect(isReferenceLabsEnabled("pilot-a@example.test")).toBe(false)
  })
})
