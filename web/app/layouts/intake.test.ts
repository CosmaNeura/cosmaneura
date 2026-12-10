import { beforeEach, describe, expect, it, vi } from "vitest"

import { BillingRecoveryRedirectError } from "~/lib/billing-recovery"

import { clientLoader } from "./intake"

const intakeList = vi.fn()

vi.mock("~/configuration/client", () => ({
  intakeList: (...args: unknown[]) => intakeList(...args),
}))

vi.mock("~/utils/terminology", () => ({
  useTerminology: () => ({
    patient: "patient",
    patientTitle: "Patient",
    patientPlural: "patients",
  }),
}))

vi.mock("client/@tanstack/react-query.gen", () => ({
  settingsDataOptions: () => ({ queryKey: ["settingsData"] }),
}))

vi.mock("@/components/app-sidebar", () => ({
  AppSidebar: () => null,
}))

vi.mock("@/components/ui/sidebar", () => ({
  SidebarProvider: ({ children }: { children: React.ReactNode }) => children,
}))

const args = (path = "/intake") =>
  ({
    request: new Request(`https://synthetic.invalid${path}`),
  }) as Parameters<typeof clientLoader>[0]

beforeEach(() => {
  intakeList.mockReset()
})

describe("intake clientLoader billing recovery", () => {
  it("redirects a 402 intake list to billing recovery without crashing", async () => {
    intakeList.mockResolvedValue({
      data: undefined,
      error: {
        detail:
          "This practice's free trial has ended. Add billing to continue using Cosmas.",
      },
      response: { status: 402 },
    })

    const outcome = await clientLoader(args()).catch((error: unknown) => error)

    expect(outcome).toBeInstanceOf(Response)
    expect(outcome).not.toBeInstanceOf(Error)
    expect((outcome as Response).headers.get("Location")).toBe(
      "/settings?billing=required&returnTo=%2Fintake",
    )
    expect(intakeList).toHaveBeenCalledWith({ throwOnError: false })
  })

  it.each(["thrown", "returned"] as const)(
    "preserves a %s billing redirect signal",
    async (shape) => {
      const signal = new BillingRecoveryRedirectError(
        "/settings?billing=required&returnTo=%2Fintake",
      )
      if (shape === "thrown") intakeList.mockRejectedValue(signal)
      else intakeList.mockResolvedValue({ error: signal })

      await expect(clientLoader(args())).rejects.toBe(signal)
    },
  )

  it("still fails closed when the list is empty for a non-billing reason", async () => {
    intakeList.mockResolvedValue({
      data: undefined,
      error: { detail: "temporary failure" },
      response: { status: 500 },
    })

    await expect(clientLoader(args())).rejects.toThrow("data failed to load")
  })
})
