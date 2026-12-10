import { StrictMode } from "react"
import { RouterProvider, createMemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { NewAppointmentButton } from "./NewAppointmentButton"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"

const { createAppointment, toast } = vi.hoisted(() => ({
  createAppointment: vi.fn(),
  toast: vi.fn(),
}))

vi.mock("~/configuration/client", () => ({
  client: {},
  appointmentCreate: createAppointment,
}))
vi.mock("client/@tanstack/react-query.gen", () => ({
  patientListOptions: () => ({}),
}))
vi.mock("@tanstack/react-query", () => ({
  useQuery: () => ({
    data: [{ id: "patient_synthetic", name: "Synthetic Client Example" }],
    isLoading: false,
  }),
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
  DateTimePicker: () => <input aria-label="Appointment date" />,
}))

function renderButton() {
  const router = createMemoryRouter(
    [
      {
        path: "/",
        element: <NewAppointmentButton />,
        children: [{ path: "notes/:id", element: <p>Opened visit</p> }],
      },
    ],
    { initialEntries: ["/"] },
  )
  return render(
    <StrictMode>
      <RouterProvider router={router} />
    </StrictMode>,
  )
}

afterEach(() => {
  createAppointment.mockReset()
  toast.mockReset()
})

describe("NewAppointmentButton", () => {
  it("requires a patient before submit", async () => {
    renderButton()
    fireEvent.click(screen.getByRole("button", { name: /new appointment/i }))
    fireEvent.click(screen.getByRole("button", { name: /add appointment/i }))
    expect(
      await screen.findByText(/choose a client before saving/i),
    ).toBeInTheDocument()
    expect(createAppointment).not.toHaveBeenCalled()
  })

  it("creates an appointment without doctor_id", async () => {
    createAppointment.mockResolvedValue({
      data: { id: "appointment_synthetic", patient_id: "patient_synthetic" },
      error: undefined,
    })
    renderButton()
    fireEvent.click(screen.getByRole("button", { name: /new appointment/i }))
    fireEvent.change(screen.getByLabelText(/^client$/i), {
      target: { value: "patient_synthetic" },
    })
    fireEvent.click(screen.getByRole("button", { name: /add appointment/i }))
    await waitFor(() => expect(createAppointment).toHaveBeenCalledTimes(1))
    const body = createAppointment.mock.calls[0][0].body
    expect(body.patient_id).toBe("patient_synthetic")
    expect(body).not.toHaveProperty("doctor_id")
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Appointment added" }),
    )
  })

  it("surfaces an error toast when create fails", async () => {
    createAppointment.mockResolvedValue({
      data: undefined,
      error: { status: 500 },
    })
    renderButton()
    fireEvent.click(screen.getByRole("button", { name: /new appointment/i }))
    fireEvent.change(screen.getByLabelText(/^client$/i), {
      target: { value: "patient_synthetic" },
    })
    fireEvent.click(screen.getByRole("button", { name: /add appointment/i }))
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Could not add appointment",
          variant: "destructive",
        }),
      ),
    )
  })
})
