import { describe, expect, it, vi } from "vitest"

import {
  type CaptureNoteSourceRefs,
  captureNoteSourceRefsPath,
  captureNoteSourceRefsUrl,
  getCaptureNoteSourceRefs,
  parseCaptureNoteSourceRefs,
  sourceRefSectionForTitle,
} from "./note-source-refs-api"

const sample: CaptureNoteSourceRefs = {
  version: 1,
  note_id: "visit_note_synthetic",
  sections: [
    {
      section: "plan",
      sentences: [
        {
          text: "Continue supportive care.",
          turn_ids: ["turn_1"],
          status: "supported",
        },
        {
          text: "Follow up if symptoms worsen.",
          turn_ids: ["turn_2"],
          status: "quote_fallback",
        },
        {
          text: "Consider labs if not improved.",
          turn_ids: ["turn_missing"],
          status: "review_required",
        },
      ],
    },
    { section: "objective", sentences: [] },
  ],
  turns: [
    {
      turn_id: "turn_1",
      speaker: "Clinician",
      text: "We'll continue supportive care for now.",
    },
    {
      turn_id: "turn_2",
      speaker: "Patient",
      text: "I'll follow up if this gets worse.",
    },
  ],
}

describe("parseCaptureNoteSourceRefs", () => {
  it("accepts a valid contract payload", () => {
    expect(parseCaptureNoteSourceRefs(sample)).toEqual(sample)
  })

  it("rejects the wrong version or missing fields", () => {
    expect(parseCaptureNoteSourceRefs({ ...sample, version: 2 })).toBeNull()
    expect(parseCaptureNoteSourceRefs({ note_id: "x" })).toBeNull()
  })
})

describe("sourceRefSectionForTitle", () => {
  it("matches section titles case-insensitively and skips empty prose", () => {
    expect(sourceRefSectionForTitle(sample, "Plan")?.sentences).toHaveLength(3)
    expect(sourceRefSectionForTitle(sample, "OBJECTIVE")).toBeNull()
    expect(sourceRefSectionForTitle(sample, "history")).toBeNull()
  })
})

describe("captureNoteSourceRefsPath", () => {
  it("builds the PR2 Clerk/internal path with an encoded note id", () => {
    expect(captureNoteSourceRefsPath("visit_note/a b")).toBe(
      "/internal/v1/scribe/capture-notes/visit_note%2Fa%20b/source-refs",
    )
    expect(
      captureNoteSourceRefsUrl(
        "visit_note_synthetic",
        "https://api.example.test/",
      ),
    ).toBe(
      "https://api.example.test/internal/v1/scribe/capture-notes/visit_note_synthetic/source-refs",
    )
  })
})

describe("getCaptureNoteSourceRefs", () => {
  it("returns null on 404 so the viewer keeps Markdown", async () => {
    const request = vi.fn().mockResolvedValue({
      data: undefined,
      response: { status: 404 },
    })
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", { request }),
    ).resolves.toBeNull()
    expect(request).toHaveBeenCalledWith({
      url: "/internal/v1/scribe/capture-notes/visit_note_synthetic/source-refs",
      signal: undefined,
    })
  })

  it("returns parsed data on 200", async () => {
    const request = vi.fn().mockResolvedValue({
      data: sample,
      response: { status: 200 },
    })
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", { request }),
    ).resolves.toEqual(sample)
  })

  it("returns null when the 200 body fails the contract", async () => {
    const request = vi.fn().mockResolvedValue({
      data: { version: 1 },
      response: { status: 200 },
    })
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", { request }),
    ).resolves.toBeNull()
  })

  it("returns null when transport fails", async () => {
    const request = vi.fn().mockRejectedValue(new Error("offline"))
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", { request }),
    ).resolves.toBeNull()
  })
})
