import { StrictMode } from "react"
import { RouterProvider, createMemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { NewPatientButton } from "./NewPatientButton"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"

const { createPatient, toast } = vi.hoisted(() => ({
  createPatient: vi.fn(),
  toast: vi.fn(),
}))

vi.mock("~/configuration/client", () => ({
  client: {},
  patientCreate: createPatient,
}))
vi.mock("~/hooks/use-toast", () => ({ useToast: () => ({ toast }) }))
vi.mock("~/utils/terminology", () => ({
  useTerminology: () => ({
    patient: "client",
    patientTitle: "Client",
    patientPlural: "clients",
    patientPossessive: "client’s",
  }),
}))
vi.mock("~/components/lingua-time/datetime-picker", () => ({
  DateTimePicker: () => <input aria-label="Date of birth (optional)" />,
}))

function renderButton() {
  const router = createMemoryRouter(
    [{ path: "/", element: <NewPatientButton /> }],
    { initialEntries: ["/"] },
  )
  return render(
    <StrictMode>
      <RouterProvider router={router} />
    </StrictMode>,
  )
}

afterEach(() => {
  createPatient.mockReset()
  toast.mockReset()
})

describe("NewPatientButton", () => {
  it("blocks submit without a name", async () => {
    renderButton()
    fireEvent.click(screen.getByRole("button", { name: /new client/i }))
    fireEvent.click(screen.getByRole("button", { name: /add client/i }))
    expect(await screen.findByText(/enter a client name/i)).toBeInTheDocument()
    expect(createPatient).not.toHaveBeenCalled()
  })

  it("creates a patient without sending doctor_id", async () => {
    createPatient.mockResolvedValue({
      data: { id: "patient_synthetic", name: "Synthetic Client Example" },
      error: undefined,
    })
    renderButton()
    fireEvent.click(screen.getByRole("button", { name: /new client/i }))
    fireEvent.change(screen.getByLabelText(/client name/i), {
      target: { value: "Synthetic Client Example" },
    })
    fireEvent.click(screen.getByRole("button", { name: /add client/i }))
    await waitFor(() => expect(createPatient).toHaveBeenCalledTimes(1))
    expect(createPatient.mock.calls[0][0].body).toEqual({
      name: "Synthetic Client Example",
      date_of_birth: null,
    })
    expect(createPatient.mock.calls[0][0].body).not.toHaveProperty("doctor_id")
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Client added" }),
    )
  })

  it("surfaces an error toast when create fails", async () => {
    createPatient.mockResolvedValue({ data: undefined, error: { status: 500 } })
    renderButton()
    fireEvent.click(screen.getByRole("button", { name: /new client/i }))
    fireEvent.change(screen.getByLabelText(/client name/i), {
      target: { value: "Synthetic Client Example" },
    })
    fireEvent.click(screen.getByRole("button", { name: /add client/i }))
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Could not add client",
          variant: "destructive",
        }),
      ),
    )
  })
})
