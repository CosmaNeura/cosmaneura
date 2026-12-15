import { MemoryRouter } from "react-router"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import type { PracticeStatus } from "~/lib/practice-api"
import { getPractice } from "~/lib/practice-api"

import { AllSetStep, BiographyStep } from "./onboarding"
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react"

const client = vi.hoisted(() => ({
  updateSettingsData: vi.fn(),
  completeOnboarding: vi.fn(),
}))
vi.mock("~/configuration/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("~/configuration/client")>()),
  ...client,
}))

const toast = vi.hoisted(() => vi.fn())
vi.mock("~/hooks/use-toast", () => ({ toast }))

vi.mock("~/lib/practice-api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("~/lib/practice-api")>()),
  getPractice: vi.fn(),
}))

const joinPanel = vi.hoisted(() => ({
  lastProps: null as null | {
    practice: PracticeStatus
    showBillingActions?: boolean
    billingReturnTo?: string
  },
}))
vi.mock("~/components/shared/PracticeJoinPanel", () => ({
  PracticeJoinPanel: (props: {
    practice: PracticeStatus
    showBillingActions?: boolean
    billingReturnTo?: string
  }) => {
    joinPanel.lastProps = props
    if (!props.showBillingActions) {
      return <div data-testid="practice-join-panel" />
    }
    return (
      <div data-testid="practice-join-panel">
        <button type="button" data-testid="onboarding-checkout-cta">
          Start your 14-day trial
        </button>
        <span data-testid="onboarding-checkout-return">
          {props.billingReturnTo ?? ""}
        </span>
      </div>
    )
  },
}))

function practice(overrides: Partial<PracticeStatus> = {}): PracticeStatus {
  return {
    legal_name: "Pilot Organization",
    join_code: "PILOT123",
    email_domain: "example.com",
    origin_channel: "direct",
    pastoral_pack: false,
    baa_accepted: true,
    role: "owner",
    attested: false,
    access_authorized: true,
    authorization_basis: "organization_roster",
    access_revoked: false,
    access_ends_at: null,
    access_ended: false,
    pilot_access_grant_active: false,
    trial_ends_at: null,
    billing_exempt: true,
    billing_exempt_until: null,
    billing_exempt_active: true,
    billing_enabled: false,
    billing_management_enabled: false,
    billing_portal_available: false,
    billing_checkout_resumable: false,
    billing_subscription_manageable: false,
    billing_checkout_available_at: null,
    checkout_required: false,
    entitled: true,
    subscription_status: null,
    seat_summary: null,
    ...overrides,
  }
}

function renderAllSet(status: PracticeStatus, entry = "/onboarding") {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <AllSetStep practice={status} />
    </MemoryRouter>,
  )
}

beforeEach(() => {
  window.history.replaceState({}, "", "/onboarding")
  client.updateSettingsData.mockReset()
  client.completeOnboarding.mockReset()
  toast.mockReset()
  joinPanel.lastProps = null
  vi.mocked(getPractice).mockReset()
})

afterEach(() => {
  vi.useRealTimers()
})

function fillBiography(text: string) {
  fireEvent.change(screen.getByLabelText("Biography"), {
    target: { value: text },
  })
  fireEvent.click(screen.getByRole("button", { name: "Save & Continue" }))
}

describe("onboarding biography step", () => {
  it("advances once the biography is saved", async () => {
    client.updateSettingsData.mockResolvedValue({ data: {}, error: undefined })
    const onComplete = vi.fn()
    render(
      <BiographyStep
        biography={null}
        onComplete={onComplete}
        onSkip={vi.fn()}
      />,
    )

    fillBiography("Synthetic biography")

    await waitFor(() => expect(onComplete).toHaveBeenCalledOnce())
    expect(client.updateSettingsData).toHaveBeenCalledWith({
      body: { biography: "Synthetic biography" },
    })
  })

  it.each([
    ["the server rejects it", { data: undefined, error: { detail: "x" } }],
  ])("stays on the step with the text intact when %s", async (_, result) => {
    client.updateSettingsData.mockResolvedValue(result)
    const onComplete = vi.fn()
    render(
      <BiographyStep
        biography={null}
        onComplete={onComplete}
        onSkip={vi.fn()}
      />,
    )

    fillBiography("Synthetic biography")

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Couldn't save your biography",
          variant: "destructive",
        }),
      ),
    )
    expect(onComplete).not.toHaveBeenCalled()
    expect(screen.getByLabelText("Biography")).toHaveValue(
      "Synthetic biography",
    )
    expect(
      screen.getByRole("button", { name: "Save & Continue" }),
    ).toBeEnabled()
  })
})

describe("onboarding final step", () => {
  it("routes an owner with paused billing to recovery without claiming readiness", async () => {
    client.completeOnboarding.mockResolvedValue({
      data: null,
      error: undefined,
    })
    renderAllSet(
      practice({
        entitled: false,
        billing_exempt: false,
        billing_exempt_active: false,
      }),
    )
    expect(
      screen.getByRole("heading", { name: "Your practice setup is saved" }),
    ).toBeInTheDocument()
    expect(screen.queryByText(/Cosmas is ready/)).not.toBeInTheDocument()
    expect(
      screen.getByText(/isn't open yet.*finish setup/i),
    ).toBeInTheDocument()
    expect(
      screen.queryByText(/billing needs attention/i),
    ).not.toBeInTheDocument()
    expect(joinPanel.lastProps?.showBillingActions).toBeFalsy()
    fireEvent.click(screen.getByRole("button", { name: "Review billing" }))
    await waitFor(() => expect(window.location.pathname).toBe("/settings"))
    expect(new URLSearchParams(window.location.search).get("billing")).toBe(
      "required",
    )
    expect(new URLSearchParams(window.location.search).get("returnTo")).toBe(
      "/notes",
    )
    expect(client.completeOnboarding).toHaveBeenCalledOnce()
  })

  it("offers Checkout on the final step for checkout_required + billing without complete-onboarding", () => {
    // Exact production test-account shape: Stripe is configured; only UI path
    // was broken. billing_checkout_available_at stays null on purpose.
    const status = practice({
      entitled: false,
      billing_exempt: false,
      billing_exempt_active: false,
      billing_enabled: true,
      checkout_required: true,
      billing_checkout_available_at: null,
      billing_checkout_resumable: false,
      trial_ends_at: null,
      subscription_status: null,
    })
    renderAllSet(status)

    expect(screen.getByTestId("onboarding-checkout-cta")).toBeInTheDocument()
    expect(screen.getByTestId("onboarding-checkout-return")).toHaveTextContent(
      "/onboarding",
    )
    expect(joinPanel.lastProps).toEqual(
      expect.objectContaining({
        showBillingActions: true,
        billingReturnTo: "/onboarding",
      }),
    )
    expect(
      screen.queryByRole("button", { name: "Review billing" }),
    ).not.toBeInTheDocument()
    expect(
      screen.getByText(/start your 14-day trial before clinical tools/i),
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: /start your 14-day trial/i }),
    ).toBeInTheDocument()
    expect(screen.queryByText(/isn't open yet/i)).not.toBeInTheDocument()
    expect(client.completeOnboarding).not.toHaveBeenCalled()
  })

  it("shows confirming state on billing=success instead of Checkout, then Go to Cosmas once entitled", async () => {
    vi.useFakeTimers()
    const pending = practice({
      entitled: false,
      billing_exempt: false,
      billing_exempt_active: false,
      billing_enabled: true,
      checkout_required: true,
      billing_checkout_available_at: null,
      billing_checkout_resumable: false,
      trial_ends_at: null,
      subscription_status: null,
    })
    const confirmed = practice({
      ...pending,
      entitled: true,
      subscription_status: "trialing",
      billing_subscription_manageable: true,
      trial_ends_at: "2099-01-01T00:00:00Z",
    })
    vi.mocked(getPractice).mockResolvedValue(confirmed)
    client.completeOnboarding.mockResolvedValue({
      data: null,
      error: undefined,
    })

    renderAllSet(pending, "/onboarding?billing=success")

    expect(
      screen.getByText(/confirming your subscription/i),
    ).toBeInTheDocument()
    expect(
      screen.queryByTestId("onboarding-checkout-cta"),
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Go to Cosmas" }),
    ).not.toBeInTheDocument()
    expect(
      screen.queryByText(/start your 14-day trial/i),
    ).not.toBeInTheDocument()

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_500)
    })

    expect(getPractice).toHaveBeenCalled()
    expect(
      screen.getByRole("heading", { name: "You're all set!" }),
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Go to Cosmas" }),
    ).toBeInTheDocument()
    expect(
      screen.queryByTestId("onboarding-checkout-cta"),
    ).not.toBeInTheDocument()

    vi.useRealTimers()
    fireEvent.click(screen.getByRole("button", { name: "Go to Cosmas" }))
    await waitFor(() =>
      expect(client.completeOnboarding).toHaveBeenCalledOnce(),
    )
  })

  it("keeps billing-disabled checkout_required practices on today's recovery path", async () => {
    client.completeOnboarding.mockResolvedValue({
      data: null,
      error: undefined,
    })
    renderAllSet(
      practice({
        entitled: false,
        billing_exempt: false,
        billing_exempt_active: false,
        billing_enabled: false,
        checkout_required: true,
      }),
    )
    expect(joinPanel.lastProps?.showBillingActions).toBeFalsy()
    expect(
      screen.queryByTestId("onboarding-checkout-cta"),
    ).not.toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Review billing" }),
    ).toBeInTheDocument()
    expect(screen.getByText(/isn't open yet/i)).toBeInTheDocument()
    expect(
      screen.queryByText(/start your 14-day trial/i),
    ).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Review billing" }))
    await waitFor(() =>
      expect(client.completeOnboarding).toHaveBeenCalledOnce(),
    )
  })

  it("keeps lapsed-payment onboarding copy when a trial already ended", async () => {
    renderAllSet(
      practice({
        entitled: false,
        billing_exempt: false,
        billing_exempt_active: false,
        billing_enabled: true,
        trial_ends_at: "2026-01-01T00:00:00Z",
      }),
    )
    expect(screen.getByText(/billing needs attention/i)).toBeInTheDocument()
    expect(screen.queryByText(/isn't open yet/i)).not.toBeInTheDocument()
    expect(
      screen.queryByText(/start your 14-day trial/i),
    ).not.toBeInTheDocument()
  })

  it("directs an unentitled workforce member without failed-payment wording", async () => {
    renderAllSet(practice({ entitled: false, role: "workforce" }))
    expect(
      screen.getByText(/we'll be in touch to finish setup/i),
    ).toBeInTheDocument()
    expect(
      screen.queryByText(/practice owner needs to restore billing/),
    ).not.toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Review practice access" }),
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Review billing" }),
    ).not.toBeInTheDocument()
    expect(joinPanel.lastProps?.showBillingActions).toBeFalsy()
  })

  it("directs a lapsed-trial workforce member to their practice owner", async () => {
    renderAllSet(
      practice({
        entitled: false,
        role: "workforce",
        billing_enabled: true,
        trial_ends_at: "2026-01-01T00:00:00Z",
      }),
    )
    expect(
      screen.getByText(/practice owner needs to restore billing/),
    ).toBeInTheDocument()
  })

  it("keeps server-confirmed pilot access ready without a practice subscription", async () => {
    renderAllSet(
      practice({
        entitled: false,
        pilot_access_grant_active: true,
      }),
    )
    expect(
      screen.getByRole("heading", { name: "You're all set!" }),
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Go to Cosmas" }),
    ).toBeInTheDocument()
    expect(joinPanel.lastProps?.showBillingActions).toBeFalsy()
  })

  it("goes to notes once setup is complete", async () => {
    client.completeOnboarding.mockResolvedValue({
      data: null,
      error: undefined,
    })
    renderAllSet(practice())

    fireEvent.click(screen.getByRole("button", { name: "Go to Cosmas" }))

    await waitFor(() => expect(window.location.pathname).toBe("/notes"))
  })

  it("shows the backend's explanation for a practice-access problem", async () => {
    client.completeOnboarding.mockResolvedValue({
      data: undefined,
      error: {
        detail:
          "Name or join a practice and accept the BAA before using Cosmas.",
      },
    })
    renderAllSet(practice())

    fireEvent.click(screen.getByRole("button", { name: "Go to Cosmas" }))

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          description:
            "Name or join a practice and accept the BAA before using Cosmas.",
        }),
      ),
    )
  })

  it("stays put and lets the user retry when finishing setup fails", async () => {
    client.completeOnboarding.mockResolvedValue({
      data: undefined,
      error: { detail: "x" },
    })
    const start = window.location.href
    renderAllSet(practice())

    fireEvent.click(screen.getByRole("button", { name: "Go to Cosmas" }))

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({ title: "Couldn't finish setup" }),
      ),
    )
    expect(window.location.href).toBe(start)
    expect(screen.getByRole("button", { name: "Go to Cosmas" })).toBeEnabled()
  })
})
