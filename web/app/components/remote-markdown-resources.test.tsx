import { describe, expect, it, vi } from "vitest"

import type { AiVisitNote } from "~/configuration/client"
import { IntakeSummary } from "~/routes/intake/detail"

import VisitNoteViewer from "./VisitNoteViewer"
import { render, screen } from "@testing-library/react"
import { renderToStaticMarkup } from "react-dom/server"

vi.mock("~/configuration/client", () => ({
  prepareBillingHeaderOperation: vi.fn(),
  reviewNoteForSessionPrep: vi.fn(),
  intakeDetail: vi.fn(),
}))
vi.mock("~/utils/terminology", () => ({
  useTerminology: () => ({ patient: "patient" }),
}))

// Synthetic host only. These strings are the note text the visit publisher
// emits when a recorded speaker's utterance contains markdown image syntax.
const HTTPS_IMAGE = "https://attacker.example/pixel?fact=synthetic-marker"
const PROTOCOL_RELATIVE_IMAGE = "//attacker.example/relative-pixel"
const HTTP_IMAGE = "http://attacker.example/lab-pixel"

const RESOURCE =
  "img, link[rel='preload'], iframe, video, audio, source, object, embed"

function resourceElements(root: ParentNode): Element[] {
  return [...root.querySelectorAll(RESOURCE)]
}

function publishedPlan(): string {
  return [
    `- Patient: I will record the synthetic marker each morning. ![chart](${HTTPS_IMAGE})`,
    `- Patient: I will send the follow-up photo. ![shot](${PROTOCOL_RELATIVE_IMAGE})`,
    `- Patient: I will use the plain endpoint. ![lab](${HTTP_IMAGE})`,
  ].join("\n")
}

function note(): AiVisitNote {
  return {
    id: "visit_note_test",
    doctor_id: "doctor_test",
    appointment_id: "appointment_test",
    ai_transcript_id: "ai_visit_transcript_test",
    doctor_note_schema_id: "doctor_note_schema_test",
    note_type: "SOAP",
    note: {
      Plan: publishedPlan(),
      Objective:
        "Selected transcript source context (questions are not findings):\n" +
        `- Patient: I will record the synthetic marker each morning. ![chart](${HTTPS_IMAGE})`,
      Subjective: [
        `Recorded speaker kept this picture: ![inline](${HTTPS_IMAGE})`,
        "",
        "![reference][shot]",
        "",
        `[shot]: ${HTTPS_IMAGE}`,
        "",
        `![bracketed](<${HTTPS_IMAGE}>)`,
        "",
        `<img src="${HTTPS_IMAGE}" alt="raw html">`,
        "",
        "![script](javascript:synthetic)",
      ].join("\n"),
    },
  }
}

describe("visit note markdown resources", () => {
  it("does not request remote images in a published note", () => {
    const { container } = render(<VisitNoteViewer note={note()} defaultOpen />)

    expect(
      screen.getAllByText(/I will record the synthetic marker each morning/)
        .length,
    ).toBeGreaterThan(0)
    expect(resourceElements(container)).toEqual([])
    const staticDoc = new DOMParser().parseFromString(
      renderToStaticMarkup(<VisitNoteViewer note={note()} defaultOpen />),
      "text/html",
    )
    expect(resourceElements(staticDoc)).toEqual([])
  })
})

describe("intake summary markdown resources", () => {
  it("does not request remote images in a summary", () => {
    const { container } = render(
      <IntakeSummary
        summary={[
          "- Reason for Visit: synthetic intake",
          `- Additional Info: ![form](${HTTPS_IMAGE})`,
          `- Photo: ![shot](${PROTOCOL_RELATIVE_IMAGE})`,
          `- Plain: ![lab](${HTTP_IMAGE})`,
        ].join("\n")}
      />,
    )

    expect(screen.getByText(/synthetic intake/)).toBeInTheDocument()
    expect(resourceElements(container)).toEqual([])
    const staticDoc = new DOMParser().parseFromString(
      renderToStaticMarkup(
        <IntakeSummary
          summary={[
            "- Reason for Visit: synthetic intake",
            `- Additional Info: ![form](${HTTPS_IMAGE})`,
            `- Photo: ![shot](${PROTOCOL_RELATIVE_IMAGE})`,
            `- Plain: ![lab](${HTTP_IMAGE})`,
          ].join("\n")}
        />,
      ),
      "text/html",
    )
    expect(resourceElements(staticDoc)).toEqual([])
  })
})
