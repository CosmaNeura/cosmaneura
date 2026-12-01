import { afterEach, describe, expect, it, vi } from "vitest"

import {
  captureVisitPrepCredential,
  forgetVisitPrepCredential,
} from "~/lib/visit-prep-api"

import * as Sentry from "@sentry/react"
import {
  scrubSentryBreadcrumb,
  scrubSentryErrorEvent,
  scrubSentrySpan,
  scrubSentryTransaction,
  shouldCreateSentryRequestSpan,
} from "./sentry-privacy"

vi.mock("~/configuration/clerk", () => ({
  getClient: vi.fn(),
}))

// Obvious placeholder shaped like the canonical visit-prep bearer. Not a secret.
const VISIT_PREP_TOKEN_PLACEHOLDER = `vp1_${"placeholder".repeat(3)}placeholde`
const FRAGMENT = `#access_token=${VISIT_PREP_TOKEN_PLACEHOLDER}`
const PATIENT_PATH = `/visit-prep${FRAGMENT}`
const PATIENT_URL = `https://intake.example.test${PATIENT_PATH}`

function assertPlaceholderAbsent(value: unknown) {
  expect(JSON.stringify(value)).not.toContain(VISIT_PREP_TOKEN_PLACEHOLDER)
}

describe("visit-prep credential redaction in Sentry telemetry", () => {
  afterEach(async () => {
    forgetVisitPrepCredential()
    await Sentry.close(2000)
  })

  it("redacts the fragment and the bearer from every scrubber the browser client installs", () => {
    expect(VISIT_PREP_TOKEN_PLACEHOLDER).toMatch(/^vp1_[A-Za-z0-9_-]{43}$/u)

    const breadcrumb = scrubSentryBreadcrumb({
      category: "navigation",
      data: { from: PATIENT_PATH, to: "/visit-prep" },
    })
    assertPlaceholderAbsent(breadcrumb)
    expect(breadcrumb.category).toBe("navigation")
    expect(breadcrumb.data.to).toBe("/visit-prep")

    const span = scrubSentrySpan({
      description: `GET ${PATIENT_URL}`,
      op: "navigation",
      data: {
        "url.full": PATIENT_URL,
        "sentry.origin": "auto.navigation.browser",
      },
    })
    assertPlaceholderAbsent(span)
    expect(span.op).toBe("navigation")
    expect(span.data["sentry.origin"]).toBe("auto.navigation.browser")

    const transaction = scrubSentryTransaction({
      type: "transaction",
      transaction: PATIENT_PATH,
      request: { url: PATIENT_URL },
      breadcrumbs: [
        {
          category: "navigation",
          data: { from: PATIENT_URL, to: "/visit-prep" },
        },
      ],
      spans: [{ description: PATIENT_URL }],
    })
    assertPlaceholderAbsent(transaction)
    expect(transaction.type).toBe("transaction")
    expect(transaction.breadcrumbs[0].category).toBe("navigation")

    const errorEvent = scrubSentryErrorEvent({
      message: `opened ${PATIENT_URL} with ${VISIT_PREP_TOKEN_PLACEHOLDER}`,
      request: { url: PATIENT_PATH },
      extra: { note: VISIT_PREP_TOKEN_PLACEHOLDER },
    })
    assertPlaceholderAbsent(errorEvent)

    expect(
      scrubSentryBreadcrumb({
        category: "navigation",
        data: { from: "/settings#billing", to: "/settings" },
      }).data.from,
    ).toBe("/settings#billing")
  })

  it("records the fragment when the patient page strips it, then the installed scrubbers remove it before send", async () => {
    const sent: string[] = []
    window.history.replaceState(null, "", PATIENT_PATH)

    Sentry.init({
      dsn: "https://placeholder@placeholder.invalid/1",
      tracesSampleRate: 1,
      sendClientReports: false,
      transport() {
        return {
          send(envelope) {
            sent.push(JSON.stringify(envelope))
            return Promise.resolve({})
          },
          flush() {
            return Promise.resolve(true)
          },
        }
      },
      integrations: [
        Sentry.browserTracingIntegration({
          shouldCreateSpanForRequest: shouldCreateSentryRequestSpan,
          idleTimeout: 50,
          finalTimeout: 50,
          instrumentPageLoad: true,
          instrumentNavigation: true,
        }),
      ],
      beforeBreadcrumb: scrubSentryBreadcrumb,
      beforeSend: scrubSentryErrorEvent,
      beforeSendSpan: scrubSentrySpan,
      beforeSendTransaction: scrubSentryTransaction,
    })

    captureVisitPrepCredential(window)
    expect(window.location.hash).toBe("")
    expect(window.location.pathname).toBe("/visit-prep")

    Sentry.captureException(new Error("synthetic visit-prep telemetry"))
    await Sentry.flush(2000)

    const serialized = sent.join("\n")
    expect(serialized).toContain("navigation")
    expect(serialized).toContain('"/visit-prep"')
    expect(serialized).not.toContain(VISIT_PREP_TOKEN_PLACEHOLDER)
  })
})
