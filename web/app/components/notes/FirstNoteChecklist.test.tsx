import { MemoryRouter } from "react-router"
import { describe, expect, it, vi } from "vitest"

import { FirstNoteChecklist } from "./FirstNoteChecklist"
import { render, screen } from "@testing-library/react"

vi.mock("@/components/notes/UploadRecordingButton", () => ({
  UploadRecordingButton: () => (
    <button type="button">Upload a visit recording</button>
  ),
}))

function renderChecklist(
  source: React.ComponentProps<typeof FirstNoteChecklist>["source"],
) {
  return render(
    <MemoryRouter>
      <FirstNoteChecklist source={source} />
    </MemoryRouter>,
  )
}

describe("FirstNoteChecklist", () => {
  it("renders for an eligible new self-serve practice and reflects step state", () => {
    renderChecklist({
      eligible: true,
      biography: "Synthetic dermatology bio",
      notesSchema: [],
      zoomConnected: false,
      onboardingCompleted: true,
      hasVisit: false,
    })

    expect(
      screen.getByRole("region", { name: "Get to your first note" }),
    ).toBeInTheDocument()
    expect(
      screen.getByTestId("first-note-checklist-item-biography"),
    ).toHaveAttribute("data-done", "true")
    expect(
      screen.getByTestId("first-note-checklist-item-example_note"),
    ).toHaveAttribute("data-done", "false")
    expect(
      screen.getByTestId("first-note-checklist-item-zoom"),
    ).toHaveAttribute("data-done", "false")
    expect(
      screen.getByTestId("first-note-checklist-item-onboarding"),
    ).toHaveAttribute("data-done", "true")
    expect(
      screen.getByTestId("first-note-checklist-item-first_note"),
    ).toHaveAttribute("data-done", "false")
    expect(
      screen.getByRole("link", { name: /Upload an example note/i }),
    ).toHaveAttribute("href", "/settings#settings-note-types")
    expect(
      screen.getByRole("button", { name: "Upload a visit recording" }),
    ).toBeInTheDocument()
  })

  it("does not render for a managed practice", () => {
    const { container } = renderChecklist({
      eligible: false,
      biography: null,
      notesSchema: [],
      zoomConnected: false,
      onboardingCompleted: false,
      hasVisit: false,
    })
    expect(container).toBeEmptyDOMElement()
  })

  it("does not render for a practice created before the cutoff (ineligible)", () => {
    // Cutoff is enforced server-side; the client only sees eligible=false.
    const { container } = renderChecklist({
      eligible: false,
      biography: "bio",
      notesSchema: [{ example_count: 1 }],
      zoomConnected: true,
      onboardingCompleted: true,
      hasVisit: false,
    })
    expect(container).toBeEmptyDOMElement()
  })

  it("hides once the first visit exists", () => {
    const { container } = renderChecklist({
      eligible: true,
      biography: null,
      notesSchema: [],
      zoomConnected: false,
      onboardingCompleted: false,
      hasVisit: true,
    })
    expect(container).toBeEmptyDOMElement()
  })
})
