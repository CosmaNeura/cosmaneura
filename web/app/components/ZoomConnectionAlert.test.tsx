import { readFileSync } from "node:fs"
import { join } from "node:path"

import { afterEach, describe, expect, it } from "vitest"

import {
  rememberZoomConnection,
  shouldShowZoomDisconnectedBanner,
  zoomHadConnectionStorageKey,
} from "~/utils/zoom-feature"

describe("Zoom disconnected banner policy", () => {
  afterEach(() => {
    window.localStorage.clear()
  })

  it("hides the banner for an onboarded account that never connected Zoom", () => {
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: false,
        doctorId: "doctor_testbanner0001",
      }),
    ).toBe(false)
  })

  it("shows the banner only after a prior connection was remembered", () => {
    rememberZoomConnection("doctor_testbanner0001")
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: false,
        doctorId: "doctor_testbanner0001",
      }),
    ).toBe(true)
  })

  it("hides while Zoom is connected and keeps the stored signal", () => {
    rememberZoomConnection("doctor_testbanner0001")
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: true,
        doctorId: "doctor_testbanner0001",
      }),
    ).toBe(false)
    expect(
      window.localStorage.getItem(
        zoomHadConnectionStorageKey("doctor_testbanner0001"),
      ),
    ).toBe("1")
  })

  it("does not use zoom_revoked as the banner gate", () => {
    // The one-time revoked toast is separate; without the stored signal the
    // banner stays hidden even for onboarded, Zoom-enabled accounts.
    expect(
      shouldShowZoomDisconnectedBanner({
        zoomEnabled: true,
        onboardingCompleted: true,
        zoomConnected: false,
        doctorId: "doctor_testbanner0001",
      }),
    ).toBe(false)
  })
})

describe("Zoom connect error and skip contracts (source pins)", () => {
  it("keeps reconnect failure copy and the stored-signal banner gate", () => {
    const source = readFileSync(
      join(process.cwd(), "app/components/ZoomConnectionAlert.tsx"),
      "utf8",
    )
    expect(source).toContain(
      "Failed to start Zoom connection. Please try again.",
    )
    expect(source).toContain("shouldShowZoomDisconnectedBanner")
    expect(source).toContain("rememberZoomConnection")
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
