import { afterEach, describe, expect, it, vi } from "vitest"

import { PROD_BETA } from "../../test/allowlist-aliases"
import { isBetaUserEnabled } from "./beta-access"
import { isEngagementEnabled } from "./engagement-feature"
import { isReferenceToolkitEnabled } from "./reference-toolkit-feature"
import { isTerminologyEnabled } from "./terminology-feature"
import { isZoomEnabled } from "./zoom-feature"

vi.mock("./email-allowlist", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./email-allowlist")>()
  const { aliasDigest } = await import("../../test/allowlist-aliases")
  return {
    ...actual,
    isEmailInAllowlist: (email: string, digests: ReadonlySet<string>) =>
      digests.has(aliasDigest(email) ?? actual.emailDigest(email)),
  }
})

const PROD_URL = "https://app.cosmaneura.com/"
const LIST_MEMBER = [...PROD_BETA.keys()][0]
const NEW_ACCOUNT = "new-signup@example.test"

describe("mixed-version everyone-on contracts (web)", () => {
  afterEach(() => vi.unstubAllEnvs())

  it("new web + everyone-on never shrinks list-member access", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    expect(isZoomEnabled(LIST_MEMBER)).toBe(true)
    expect(isEngagementEnabled(LIST_MEMBER)).toBe(true)
    expect(isTerminologyEnabled(LIST_MEMBER)).toBe(true)
    expect(isBetaUserEnabled(LIST_MEMBER)).toBe(true)
    expect(isReferenceToolkitEnabled(LIST_MEMBER)).toBe(true)
    expect(isZoomEnabled(NEW_ACCOUNT)).toBe(true)
  })

  it("old web behavior via off switch keeps list members and closes strangers", () => {
    vi.stubEnv("VITE_PYTHON_URL", PROD_URL)
    vi.stubEnv("VITE_BETA_PROD_OPEN_FOR_EVERYONE", "false")
    vi.stubEnv("VITE_REFERENCE_TOOLKIT_PROD_OPEN_FOR_EVERYONE", "false")
    for (const alias of PROD_BETA.keys()) {
      expect(isZoomEnabled(alias)).toBe(true)
      expect(isEngagementEnabled(alias)).toBe(true)
      expect(isTerminologyEnabled(alias)).toBe(true)
    }
    expect(isZoomEnabled(NEW_ACCOUNT)).toBe(false)
    expect(isReferenceToolkitEnabled(NEW_ACCOUNT)).toBe(false)
    expect(isReferenceToolkitEnabled(LIST_MEMBER)).toBe(false)
  })
})
