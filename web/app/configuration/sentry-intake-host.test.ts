import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

vi.mock("@sentry/react", () => ({
  init: vi.fn(),
  browserTracingIntegration: vi.fn(() => ({ name: "BrowserTracing" })),
  feedbackIntegration: vi.fn(() => ({ name: "Feedback" })),
  withErrorBoundary: (component: unknown) => component,
}))

function setDocumentUrl(href: string) {
  ;(
    window as Window & { happyDOM: { setURL: (url: string) => void } }
  ).happyDOM.setURL(href)
}

async function loadProductionSentry(href: string) {
  vi.resetModules()
  setDocumentUrl(href)
  const Sentry = await import("@sentry/react")
  vi.mocked(Sentry.init).mockClear()
  await import("./sentry")
  return Sentry
}

describe("Sentry startup on the public intake host", () => {
  beforeEach(() => {
    vi.stubEnv("MODE", "production")
    vi.stubEnv("VITE_SENTRY_DSN", "https://placeholder@placeholder.invalid/1")
    vi.stubEnv("VITE_BUILD_COMMIT", "test-commit")
    vi.stubEnv("VITE_INTAKE_CHAT_DOMAIN", "intake.example.test")
  })

  afterEach(() => {
    vi.unstubAllEnvs()
    setDocumentUrl("http://localhost:3000/")
  })

  it("starts Sentry for the clinical host in production", async () => {
    const Sentry = await loadProductionSentry("https://app.example.test/notes")

    expect(window.location.hostname).toBe("app.example.test")
    expect(Sentry.init).toHaveBeenCalledTimes(1)
  })

  it("does not start Sentry when the visit-prep link is opened on the public intake host", async () => {
    const Sentry = await loadProductionSentry(
      "https://intake.example.test/visit-prep",
    )

    expect(window.location.hostname).toBe("intake.example.test")
    expect(Sentry.init).not.toHaveBeenCalled()
  })
})
