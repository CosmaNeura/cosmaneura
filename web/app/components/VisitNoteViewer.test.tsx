import { afterEach, describe, expect, it, vi } from "vitest"

import {
  type AiVisitNote,
  reviewNoteForSessionPrep,
} from "~/configuration/client"
import {
  type CaptureNoteSourceRefs,
  clearCaptureNoteSourceRefsCache,
  getCaptureNoteSourceRefs,
  noteContentDigest,
} from "~/lib/note-source-refs-api"

import VisitNoteViewer from "./VisitNoteViewer"
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"

vi.mock("~/configuration/client", () => ({
  prepareBillingHeaderOperation: vi.fn(),
  reviewNoteForSessionPrep: vi.fn(),
}))

vi.mock("~/lib/note-source-refs-api", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("~/lib/note-source-refs-api")>()
  return {
    ...actual,
    getCaptureNoteSourceRefs: vi.fn(),
  }
})

function soapNote(overrides: Partial<AiVisitNote> = {}): AiVisitNote {
  return {
    id: "visit_note_test",
    doctor_id: "doctor_test",
    appointment_id: "appointment_test",
    ai_transcript_id: "ai_visit_transcript_test",
    doctor_note_schema_id: "doctor_note_schema_test",
    note_type: "SOAP",
    note: {
      Plan: "- Continue supportive care.\n- Follow up if symptoms worsen.",
      Objective: "- Exam deferred.",
    },
    ...overrides,
  }
}

const sourcePayload: CaptureNoteSourceRefs = {
  version: 1,
  note_id: "visit_note_test",
  sections: [
    {
      section: "plan",
      sentences: [
        {
          text: "Continue supportive care.",
          turn_ids: ["turn_a"],
          status: "supported",
        },
        {
          text: "Follow up if symptoms worsen.",
          turn_ids: ["turn_b"],
          status: "quote_fallback",
        },
        {
          text: "Consider labs if not improved.",
          turn_ids: ["turn_c"],
          status: "review_required",
        },
      ],
    },
  ],
  turns: [
    {
      turn_id: "turn_a",
      speaker: "Clinician",
      text: "We'll continue supportive care for now.",
    },
    {
      turn_id: "turn_b",
      speaker: "Patient",
      text: "I'll follow up if this gets worse.",
    },
    {
      turn_id: "turn_c",
      speaker: "Clinician",
      text: "We can consider labs if things are not improved.",
    },
  ],
}

afterEach(() => {
  clearCaptureNoteSourceRefsCache()
  vi.mocked(getCaptureNoteSourceRefs).mockReset()
})

describe("VisitNoteViewer", () => {
  it("copies every visible note section as plain text", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(null)
    const note: AiVisitNote = {
      id: "visit_note_test",
      doctor_id: "doctor_test",
      appointment_id: "appointment_test",
      ai_transcript_id: "ai_visit_transcript_test",
      doctor_note_schema_id: "doctor_note_schema_test",
      note_type: "SOAP",
      note: {
        content: "Single-field fallback",
        Subjective: "Reported concern",
        Objective: "Observed finding",
        Assessment: "Assessment summary",
        Plan: "Follow-up plan",
      },
    }

    render(
      <VisitNoteViewer
        note={note}
        defaultOpen
        transcript={{
          id: "ai_visit_transcript_test",
          doctor_id: "doctor_test",
          patient_id: "patient_test",
          appointment_id: "appointment_test",
          duration: 1,
          created_at: new Date().toISOString(),
          transcript_data: [
            {
              speaker: "Synthetic speaker",
              content: "Synthetic transcript excluded from note copy",
              startTime: 0,
              endTime: 1,
            },
          ],
        }}
      />,
    )

    fireEvent.click(screen.getByRole("button", { name: "Visit Transcript" }))
    expect(
      screen.getByText("Synthetic transcript excluded from note copy"),
    ).toBeVisible()

    fireEvent.click(screen.getByRole("button", { name: "Copy to Clipboard" }))

    await screen.findByRole("button", { name: "Copied" })

    expect(
      screen.queryByRole("button", { name: "Billing header" }),
    ).not.toBeInTheDocument()

    const [clipboardItem] = await navigator.clipboard.read()
    const plainText = await (await clipboardItem.getType("text/plain")).text()

    expect(plainText).toContain("Single-field fallback")
    expect(plainText).toContain("Subjective")
    expect(plainText).toContain("Reported concern")
    expect(plainText).toContain("Objective")
    expect(plainText).toContain("Observed finding")
    expect(plainText).toContain("Assessment")
    expect(plainText).toContain("Assessment summary")
    expect(plainText).toContain("Plan")
    expect(plainText).toContain("Follow-up plan")
    expect(plainText).not.toBe(note.note.content)
    expect(plainText).not.toContain(
      "Synthetic transcript excluded from note copy",
    )
    const html = await (await clipboardItem.getType("text/html")).text()
    expect(html).not.toContain("<button")
    const order = ["content", "Subjective", "Objective", "Assessment", "Plan"]
    const positions = order.map((title) => html.indexOf(`<h3>${title}</h3>`))
    expect(positions.every((position) => position >= 0)).toBe(true)
    expect([...positions].sort((a, b) => a - b)).toEqual(positions)
  })

  it("copies a single section with its heading", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(null)
    render(
      <VisitNoteViewer
        defaultOpen
        note={{
          id: "visit_note_test",
          doctor_id: "doctor_test",
          appointment_id: "appointment_test",
          ai_transcript_id: "ai_visit_transcript_test",
          doctor_note_schema_id: "doctor_note_schema_test",
          note_type: "SOAP",
          note: { Subjective: "Reported concern", Plan: "Follow-up plan" },
        }}
      />,
    )

    fireEvent.click(screen.getByRole("button", { name: "Copy Plan" }))
    await screen.findByText("Copied to clipboard")

    const [clipboardItem] = await navigator.clipboard.read()
    const plainText = await (await clipboardItem.getType("text/plain")).text()
    expect(plainText).toContain("Plan")
    expect(plainText).toContain("Follow-up plan")
    expect(plainText).not.toContain("Reported concern")
    const html = await (await clipboardItem.getType("text/html")).text()
    expect(html).toMatch(/^<h3>Plan<\/h3><p>Follow-up plan<\/p>/)
  })
})

describe("capture-note source taps", () => {
  it("keeps Markdown rendering when source-refs 404 or fail", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(null)
    render(<VisitNoteViewer note={soapNote()} defaultOpen />)

    await waitFor(() =>
      expect(getCaptureNoteSourceRefs).toHaveBeenCalledWith(
        "visit_note_test",
        expect.objectContaining({
          digest: noteContentDigest(soapNote().note),
          signal: expect.any(AbortSignal),
        }),
      ),
    )

    expect(screen.getByText("Continue supportive care.")).toBeVisible()
    expect(
      screen.queryByRole("button", { name: "Source" }),
    ).not.toBeInTheDocument()
    expect(screen.queryByText("Review required")).not.toBeInTheDocument()
    // Markdown bullet content remains; no prose Source taps.
    expect(document.querySelector("[data-note-source-prose]")).toBeNull()
  })

  it("shows prose with Source expansion of exact turn text on 200", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(sourcePayload)
    render(<VisitNoteViewer note={soapNote()} defaultOpen />)

    const sourceButtons = await screen.findAllByRole("button", {
      name: "Source",
    })
    expect(sourceButtons.length).toBeGreaterThan(0)

    expect(document.querySelector("[data-note-source-prose]")).not.toBeNull()
    expect(screen.getByText("Continue supportive care.")).toBeVisible()

    const quote = screen.getByText("Follow up if symptoms worsen.")
    expect(quote.closest("blockquote")).not.toBeNull()

    expect(screen.getByRole("status")).toHaveTextContent("Review required")

    fireEvent.click(sourceButtons[0]!)
    expect(screen.getByText("Clinician")).toBeVisible()
    expect(
      screen.getByText("We'll continue supportive care for now."),
    ).toBeVisible()

    // Sections without source prose stay on Markdown (never blank).
    expect(screen.getByText("Exam deferred.")).toBeVisible()
  })

  it("copies only plain sentence text in prose mode", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(sourcePayload)
    render(<VisitNoteViewer note={soapNote()} defaultOpen />)

    const sourceButtons = await screen.findAllByRole("button", {
      name: "Source",
    })
    fireEvent.click(sourceButtons[0]!)
    expect(
      screen.getByText("We'll continue supportive care for now."),
    ).toBeVisible()

    fireEvent.click(screen.getByRole("button", { name: "Copy Plan" }))
    await screen.findByText("Copied to clipboard")

    const [clipboardItem] = await navigator.clipboard.read()
    const plainText = await (await clipboardItem.getType("text/plain")).text()
    const html = await (await clipboardItem.getType("text/html")).text()

    expect(plainText).toContain("Continue supportive care.")
    expect(plainText).toContain("Follow up if symptoms worsen.")
    expect(plainText).toContain("Consider labs if not improved.")
    expect(plainText).not.toContain("Source")
    expect(plainText).not.toContain("Review required")
    expect(plainText).not.toContain("No source turns available.")
    expect(plainText).not.toContain("We'll continue supportive care for now.")
    expect(plainText).not.toContain("I'll follow up if this gets worse.")
    expect(html).not.toContain("<button")
    expect(html).not.toContain("Review required")
    expect(html).not.toContain("We'll continue supportive care for now.")
  })

  it("uses a fixed Source aria-label and never puts sentence text in aria-label", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(sourcePayload)
    render(<VisitNoteViewer note={soapNote()} defaultOpen />)

    const sourceButtons = await screen.findAllByRole("button", {
      name: "Source",
    })
    expect(sourceButtons.length).toBe(3)

    for (const button of sourceButtons) {
      expect(button).toHaveAttribute("aria-label", "Source")
      expect(button.getAttribute("aria-label")).not.toMatch(
        /Continue|Follow|Consider|supportive|symptoms|labs/i,
      )
      const describedBy = button.getAttribute("aria-describedby")
      expect(describedBy).toBeTruthy()
      const sentence = document.getElementById(describedBy!)
      expect(sentence?.textContent?.length).toBeGreaterThan(0)
    }

    const labeled = document.querySelectorAll("[aria-label]")
    for (const element of labeled) {
      const label = element.getAttribute("aria-label") ?? ""
      expect(label).not.toContain("Continue supportive care.")
      expect(label).not.toContain("Follow up if symptoms worsen.")
      expect(label).not.toContain("Consider labs if not improved.")
    }
  })

  it("drops stale prose when note content digest changes", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(sourcePayload)
    const note = soapNote()
    const view = render(<VisitNoteViewer note={note} defaultOpen />)

    await waitFor(() =>
      expect(document.querySelector("[data-note-source-prose]")).not.toBeNull(),
    )
    expect(
      (await screen.findAllByRole("button", { name: "Source" })).length,
    ).toBeGreaterThan(0)

    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(null)
    view.rerender(
      <VisitNoteViewer
        note={{
          ...note,
          note: {
            Plan: "- Corrected plan text.",
            Objective: "- Exam deferred.",
          },
        }}
        defaultOpen
      />,
    )

    await waitFor(() =>
      expect(getCaptureNoteSourceRefs).toHaveBeenLastCalledWith(
        "visit_note_test",
        expect.objectContaining({
          digest: noteContentDigest({
            Plan: "- Corrected plan text.",
            Objective: "- Exam deferred.",
          }),
        }),
      ),
    )
    await waitFor(() =>
      expect(document.querySelector("[data-note-source-prose]")).toBeNull(),
    )
    expect(screen.getByText("Corrected plan text.")).toBeVisible()
    expect(
      screen.queryByRole("button", { name: "Source" }),
    ).not.toBeInTheDocument()
  })

  it("falls back to Markdown when a section has no valid prose sentences", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue({
      ...sourcePayload,
      sections: [{ section: "plan", sentences: [] }],
    })
    render(<VisitNoteViewer note={soapNote()} defaultOpen />)

    await waitFor(() => expect(getCaptureNoteSourceRefs).toHaveBeenCalled())
    expect(document.querySelector("[data-note-source-prose]")).toBeNull()
    expect(screen.getByText("Continue supportive care.")).toBeVisible()
    expect(
      screen.queryByRole("button", { name: "Source" }),
    ).not.toBeInTheDocument()
  })

  it("makes no source-refs requests for collapsed notes and one when opened", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(sourcePayload)
    render(
      <>
        <VisitNoteViewer
          note={soapNote({ id: "n1", note_type: "A" })}
          defaultOpen={false}
        />
        <VisitNoteViewer
          note={soapNote({ id: "n2", note_type: "B" })}
          defaultOpen={false}
        />
        <VisitNoteViewer
          note={soapNote({ id: "n3", note_type: "C" })}
          defaultOpen={false}
        />
      </>,
    )

    expect(getCaptureNoteSourceRefs).toHaveBeenCalledTimes(0)

    fireEvent.click(screen.getByRole("button", { name: /B/ }))

    await waitFor(() =>
      expect(getCaptureNoteSourceRefs).toHaveBeenCalledTimes(1),
    )
    expect(getCaptureNoteSourceRefs).toHaveBeenCalledWith(
      "n2",
      expect.objectContaining({
        digest: noteContentDigest(soapNote().note),
        signal: expect.any(AbortSignal),
      }),
    )
  })
})

describe("per-note Session Prep review state", () => {
  const digest = "a".repeat(64)
  const note = (id: string): AiVisitNote => ({
    id,
    doctor_id: "doctor_test",
    appointment_id: "appointment_test",
    ai_transcript_id: "ai_visit_transcript_test",
    doctor_note_schema_id: "doctor_note_schema_test",
    note_type: id,
    note: { Plan: "Synthetic recorded plan" },
  })

  it("keeps mixed review states visible at collapsed note headings without inventing missing metadata", () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(null)
    render(
      <>
        <VisitNoteViewer
          note={note("reviewed")}
          defaultOpen={false}
          review={{
            content_sha256: digest,
            reviewed_at: "2026-10-31T12:00:00Z",
          }}
        />
        <VisitNoteViewer
          note={note("not_reviewed")}
          defaultOpen={false}
          review={{ content_sha256: digest, reviewed_at: null }}
        />
        <VisitNoteViewer note={note("unknown")} defaultOpen={false} />
      </>,
    )
    const reviewed = document.getElementById("note-reviewed")!
    const notReviewed = document.getElementById("note-not_reviewed")!
    const unknown = document.getElementById("note-unknown")!
    for (const element of [reviewed, notReviewed, unknown]) {
      expect(element).toHaveAttribute("data-state", "closed")
      expect(
        within(element).queryByText("Synthetic recorded plan"),
      ).not.toBeInTheDocument()
    }
    expect(
      within(reviewed).getByText("Reviewed for Session Prep"),
    ).toBeVisible()
    expect(
      within(notReviewed).getByText("Not reviewed for Session Prep"),
    ).toBeVisible()
    expect(
      within(unknown).queryByText(/reviewed for Session Prep/i),
    ).not.toBeInTheDocument()
    expect(
      within(unknown).queryByRole("button", {
        name: "Mark reviewed for Session Prep",
      }),
    ).not.toBeInTheDocument()
    expect(getCaptureNoteSourceRefs).not.toHaveBeenCalled()
  })

  it("updates the heading only after the existing exact-digest review succeeds", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(null)
    vi.mocked(reviewNoteForSessionPrep).mockClear()
    vi.mocked(reviewNoteForSessionPrep).mockResolvedValue({
      data: { content_sha256: digest, reviewed_at: "2026-10-31T12:00:00Z" },
      response: new Response(null, { status: 200 }),
    } as never)
    render(
      <VisitNoteViewer
        note={note("current")}
        defaultOpen={false}
        review={{ content_sha256: digest, reviewed_at: null }}
      />,
    )
    expect(reviewNoteForSessionPrep).not.toHaveBeenCalled()
    fireEvent.click(
      screen.getByRole("button", { name: "Mark reviewed for Session Prep" }),
    )
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Reviewed for Session Prep",
    )
    expect(reviewNoteForSessionPrep).toHaveBeenCalledExactlyOnceWith({
      path: { note_id: "current" },
      body: { expected_content_sha256: digest },
      throwOnError: false,
    })
    expect(document.getElementById("note-current")).toHaveAttribute(
      "data-state",
      "closed",
    )
  })

  it("does not claim a review when the saved response has another digest", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(null)
    vi.mocked(reviewNoteForSessionPrep).mockResolvedValue({
      data: {
        content_sha256: "b".repeat(64),
        reviewed_at: "2026-10-31T12:00:00Z",
      },
      response: new Response(null, { status: 200 }),
    } as never)
    render(
      <VisitNoteViewer
        note={note("current")}
        defaultOpen={false}
        review={{ content_sha256: digest, reviewed_at: null }}
      />,
    )
    fireEvent.click(
      screen.getByRole("button", { name: "Mark reviewed for Session Prep" }),
    )
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "could not be saved",
    )
    expect(screen.getByText("Not reviewed for Session Prep")).toBeVisible()
    expect(
      screen.queryByText("Reviewed for Session Prep"),
    ).not.toBeInTheDocument()
  })

  it("cannot transfer a late review response to a corrected note version", async () => {
    vi.mocked(getCaptureNoteSourceRefs).mockResolvedValue(null)
    let finish: (value: never) => void = () => {}
    vi.mocked(reviewNoteForSessionPrep).mockReturnValue(
      new Promise<never>((resolve) => {
        finish = resolve
      }),
    )
    const view = render(
      <VisitNoteViewer
        note={note("current")}
        defaultOpen={false}
        review={{ content_sha256: digest, reviewed_at: null }}
      />,
    )
    fireEvent.click(
      screen.getByRole("button", { name: "Mark reviewed for Session Prep" }),
    )
    view.rerender(
      <VisitNoteViewer
        note={{
          ...note("current"),
          note: { Plan: "Synthetic corrected plan" },
        }}
        defaultOpen={false}
        review={{ content_sha256: "b".repeat(64), reviewed_at: null }}
      />,
    )
    finish({
      data: { content_sha256: digest, reviewed_at: "2026-10-31T12:00:00Z" },
      response: new Response(null, { status: 200 }),
    } as never)
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Mark reviewed for Session Prep" }),
      ).toBeEnabled(),
    )
    expect(screen.getByText("Not reviewed for Session Prep")).toBeVisible()
    expect(
      screen.queryByText("Reviewed for Session Prep"),
    ).not.toBeInTheDocument()
  })
})
