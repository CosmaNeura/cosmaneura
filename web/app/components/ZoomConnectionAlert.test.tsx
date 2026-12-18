import { readFileSync } from "node:fs"
import { join } from "node:path"
import { describe, expect, it, vi } from "vitest"

import { shouldShowZoomDisconnectedBanner } from "~/utils/zoom-feature"

import { ZoomStatusChip, resolveZoomHeaderStatus } from "./ZoomConnectionAlert"
import { render, screen } from "@testing-library/react"

vi.mock("~/configuration/client", () => ({
  zoomAuthUrl: vi.fn(),
  zoomRevokedAck: vi.fn(),
}))

vi.mock("@clerk/clerk-react", () => ({
  useUser: () => ({ user: null }),
}))

vi.mock("client/@tanstack/react-query.gen", () => ({
  settingsDataOptions: () => ({
    queryKey: ["settingsData"],
    queryFn: vi.fn(),
  }),
}))

vi.mock("~/hooks/use-toast", () => ({
  toast: vi.fn(),
}))

vi.mock("~/configuration/tanstack-query", () => ({
  SETTINGS_STALE_TIME: 60_000,
}))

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

describe("Zoom status chip", () => {
  it("resolves Connected / Not connected / Not available from enablement only", () => {
    expect(
      resolveZoomHeaderStatus({ zoomEnabled: true, zoomConnected: true }),
    ).toBe("connected")
    expect(
      resolveZoomHeaderStatus({ zoomEnabled: true, zoomConnected: false }),
    ).toBe("not-connected")
    expect(
      resolveZoomHeaderStatus({
        zoomEnabled: true,
        zoomConnected: undefined,
      }),
    ).toBe("not-connected")
    expect(
      resolveZoomHeaderStatus({ zoomEnabled: false, zoomConnected: true }),
    ).toBe("not-available")
    expect(
      resolveZoomHeaderStatus({ zoomEnabled: false, zoomConnected: false }),
    ).toBe("not-available")
  })

  it("renders each Schedule-header chip label", () => {
    const { rerender } = render(<ZoomStatusChip status="connected" />)
    expect(
      screen.getByRole("status", { name: "Zoom Connected" }),
    ).toHaveTextContent("Zoom · Connected")

    rerender(<ZoomStatusChip status="not-connected" />)
    expect(
      screen.getByRole("status", { name: "Zoom Not connected" }),
    ).toHaveTextContent("Zoom · Not connected")

    rerender(<ZoomStatusChip status="not-available" />)
    expect(
      screen.getByRole("status", { name: "Zoom Not available" }),
    ).toHaveTextContent("Zoom · Not available")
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

  it("uses unified Scribe app wording and never claims Zoom is fixed", () => {
    const source = readFileSync(
      join(process.cwd(), "app/components/ZoomConnectionAlert.tsx"),
      "utf8",
    )
    expect(source).toContain("Scribe app")
    expect(source).not.toContain("Scribe desktop app")
    expect(source).not.toContain("Zoom is fixed")
  })

  it("keeps Skip for now on the onboarding Zoom step", () => {
    const source = readFileSync(
      join(process.cwd(), "app/routes/onboarding.tsx"),
      "utf8",
    )
    expect(source).toContain("Skip for now")
    expect(source).toContain("function ZoomStep")
  })

  it("shows the Zoom status chip on Schedule index and detail headers", () => {
    const indexSource = readFileSync(
      join(process.cwd(), "app/routes/schedule/index.tsx"),
      "utf8",
    )
    const detailSource = readFileSync(
      join(process.cwd(), "app/routes/schedule/detail.tsx"),
      "utf8",
    )
    expect(indexSource).toContain("ZoomStatusChip")
    expect(indexSource).toContain("resolveZoomHeaderStatus")
    expect(indexSource).not.toContain("Zoom is fixed")
    expect(detailSource).toContain("ZoomStatusChip")
    expect(detailSource).toContain("resolveZoomHeaderStatus")
    expect(detailSource).not.toContain("Zoom is fixed")
  })
})
