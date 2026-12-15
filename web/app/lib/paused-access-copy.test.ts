import { describe, expect, it } from "vitest"

import type { PracticeStatus } from "~/lib/practice-api"

import { PausedAccessCopy } from "./paused-access-copy"

function practice(
  overrides: Partial<PracticeStatus> = {},
): Pick<
  PracticeStatus,
  | "billing_enabled"
  | "subscription_status"
  | "trial_ends_at"
  | "role"
  | "checkout_required"
> {
  return {
    billing_enabled: false,
    subscription_status: null,
    trial_ends_at: null,
    role: "owner",
    checkout_required: false,
    ...overrides,
  }
}

describe("PausedAccessCopy", () => {
  it("treats billing-off or never-started practices as setup pending", () => {
    expect(PausedAccessCopy.isSetupPending(practice())).toBe(true)
    expect(
      PausedAccessCopy.isSetupPending(
        practice({ billing_enabled: true, trial_ends_at: null }),
      ),
    ).toBe(true)
    expect(
      PausedAccessCopy.isSetupPending(
        practice({
          billing_enabled: false,
          trial_ends_at: "2026-01-01T00:00:00Z",
        }),
      ),
    ).toBe(true)
  })

  it("treats an ended trial or any subscription projection as real billing state", () => {
    expect(
      PausedAccessCopy.isSetupPending(
        practice({
          billing_enabled: true,
          trial_ends_at: "2026-01-01T00:00:00Z",
        }),
      ),
    ).toBe(false)
    expect(
      PausedAccessCopy.isSetupPending(
        practice({
          billing_enabled: false,
          subscription_status: "past_due",
        }),
      ),
    ).toBe(false)
    expect(
      PausedAccessCopy.isSetupPending(
        practice({
          billing_enabled: true,
          subscription_status: "canceled",
          trial_ends_at: "2026-01-01T00:00:00Z",
        }),
      ),
    ).toBe(false)
  })

  it("uses setup-pending onboarding copy when billing never opened", () => {
    expect(PausedAccessCopy.onboardingMessage(practice())).toMatch(
      /isn't open yet.*finish setup/i,
    )
    expect(
      PausedAccessCopy.onboardingMessage(practice({ role: "workforce" })),
    ).toMatch(/we'll be in touch to finish setup/i)
    expect(
      PausedAccessCopy.onboardingMessage(practice({ role: "workforce" })),
    ).not.toMatch(/restore billing/i)
  })

  it("uses trial-start onboarding copy only for checkout_required setup-pending", () => {
    const checkoutRequired = practice({
      billing_enabled: true,
      checkout_required: true,
      trial_ends_at: null,
    })
    expect(PausedAccessCopy.onboardingMessage(checkoutRequired)).toMatch(
      /start your 14-day trial/i,
    )
    expect(PausedAccessCopy.onboardingMessage(checkoutRequired)).not.toMatch(
      /isn't open yet/i,
    )
    expect(
      PausedAccessCopy.onboardingMessage({
        ...checkoutRequired,
        role: "workforce",
      }),
    ).toMatch(/start the 14-day trial/i)
    expect(
      PausedAccessCopy.onboardingMessage(
        practice({ billing_enabled: true, checkout_required: false }),
      ),
    ).toMatch(/isn't open yet/i)
  })

  it("keeps old onboarding copy when checkout_required but billing is off", () => {
    const billingOff = practice({
      billing_enabled: false,
      checkout_required: true,
      trial_ends_at: null,
    })
    expect(PausedAccessCopy.onboardingMessage(billingOff)).toMatch(
      /isn't open yet.*finish setup/i,
    )
    expect(PausedAccessCopy.onboardingMessage(billingOff)).not.toMatch(
      /start your 14-day trial/i,
    )
    expect(
      PausedAccessCopy.onboardingMessage({
        ...billingOff,
        role: "workforce",
      }),
    ).toMatch(/we'll be in touch to finish setup/i)
  })

  it("keeps lapsed-payment onboarding copy when a trial or subscription existed", () => {
    const lapsed = practice({
      billing_enabled: true,
      trial_ends_at: "2026-01-01T00:00:00Z",
    })
    expect(PausedAccessCopy.onboardingMessage(lapsed)).toMatch(
      /billing needs attention/i,
    )
    expect(
      PausedAccessCopy.onboardingMessage({ ...lapsed, role: "workforce" }),
    ).toMatch(/restore billing/i)
    expect(
      PausedAccessCopy.onboardingMessage({
        ...lapsed,
        checkout_required: true,
      }),
    ).toMatch(/billing needs attention/i)
    expect(
      PausedAccessCopy.onboardingMessage({
        ...lapsed,
        checkout_required: true,
      }),
    ).not.toMatch(/start your 14-day trial/i)
  })

  it("uses setup-pending panel copy when billing never opened", () => {
    const pending = practice()
    expect(PausedAccessCopy.panelHeadline(pending)).toBe(
      "Clinical tools aren't open yet",
    )
    expect(PausedAccessCopy.panelBody(pending)).toMatch(
      /isn't open yet.*finish setup/i,
    )
    expect(PausedAccessCopy.panelBody(pending)).not.toMatch(
      /billing needs attention/i,
    )
  })

  it("uses trial-start panel copy only for checkout_required setup-pending", () => {
    const checkoutRequired = practice({
      billing_enabled: true,
      checkout_required: true,
    })
    expect(PausedAccessCopy.panelBody(checkoutRequired)).toMatch(
      /start your 14-day trial/i,
    )
    expect(PausedAccessCopy.panelBody(checkoutRequired)).not.toMatch(
      /isn't open yet/i,
    )
    expect(PausedAccessCopy.panelBody(checkoutRequired)).not.toMatch(
      /existing records remain stored/i,
    )
    expect(PausedAccessCopy.panelBody(practice())).toMatch(/isn't open yet/i)
  })

  it("keeps old panel copy when checkout_required but billing is off", () => {
    const billingOff = practice({
      billing_enabled: false,
      checkout_required: true,
    })
    expect(PausedAccessCopy.panelBody(billingOff)).toMatch(
      /isn't open yet.*finish setup/i,
    )
    expect(PausedAccessCopy.panelBody(billingOff)).toMatch(
      /existing records remain stored/i,
    )
    expect(PausedAccessCopy.panelBody(billingOff)).not.toMatch(
      /start your 14-day trial/i,
    )
  })

  it("keeps paused-access panel copy for a real lapsed trial or payment", () => {
    const lapsed = practice({
      billing_enabled: true,
      trial_ends_at: "2026-01-01T00:00:00Z",
    })
    expect(PausedAccessCopy.panelHeadline(lapsed)).toBe(
      "Practice access is paused",
    )
    expect(PausedAccessCopy.panelBody(lapsed)).toMatch(
      /billing needs attention/i,
    )
    expect(
      PausedAccessCopy.panelBody({
        ...lapsed,
        role: "workforce",
        subscription_status: "past_due",
      }),
    ).toMatch(/contact your practice owner about billing/i)
  })
})
