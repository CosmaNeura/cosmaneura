import { readFileSync } from "node:fs"
import { join } from "node:path"
import { describe, expect, it } from "vitest"

import { shouldShowZoomDisconnectedBanner } from "~/utils/zoom-feature"

describe("Zoom disconnected banner policy", () => {
  it("hides the banner for an onboarded account that never connected Zoom", () => {
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: false,
        zoomHadConnection: false,
      }),
    ).toBe(false)
  })

  it("shows the banner when the server reports a prior connection that dropped", () => {
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: false,
        zoomHadConnection: true,
      }),
    ).toBe(true)
  })

  it("hides while Zoom is connected", () => {
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: true,
        zoomHadConnection: true,
      }),
    ).toBe(false)
  })

  it("does not use zoom_revoked or localStorage as the banner gate", () => {
    window.localStorage.setItem(
      "cosmas.zoom.had-connection:doctor_testbanner0001",
      "1",
    )
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: false,
        zoomHadConnection: false,
      }),
    ).toBe(false)
  })
})

describe("Zoom connect error and skip contracts (source pins)", () => {
  it("keeps reconnect failure copy and the server-signal banner gate", () => {
    const source = readFileSync(
      join(process.cwd(), "app/components/ZoomConnectionAlert.tsx"),
      "utf8",
    )
    expect(source).toContain(
      "Failed to start Zoom connection. Please try again.",
    )
    expect(source).toContain("shouldShowZoomDisconnectedBanner")
    expect(source).toContain("zoom_had_connection")
    expect(source).not.toContain("rememberZoomConnection")
    expect(source).not.toContain("localStorage")
  })

  it("keeps Skip for now on the onboarding Zoom step", () => {
    const source = readFileSync(
      join(process.cwd(), "app/routes/onboarding.tsx"),
      "utf8",
    )
    expect(source).toContain("Skip for now")
    expect(source).toContain("function ZoomStep")
  })
})
