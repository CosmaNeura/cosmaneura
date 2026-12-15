import { describe, expect, it, vi } from "vitest"

import {
  type CaptureNoteSourceRefs,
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

describe("captureNoteSourceRefsUrl", () => {
  it("builds the PR2 contract path with an encoded note id", () => {
    expect(
      captureNoteSourceRefsUrl("visit_note/a b", "https://api.example.test/"),
    ).toBe(
      "https://api.example.test/api/v1/scribe/capture-notes/visit_note%2Fa%20b/source-refs",
    )
  })
})

describe("getCaptureNoteSourceRefs", () => {
  it("returns null on 404 so the viewer keeps Markdown", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 404 }))
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        fetch,
        baseUrl: "https://api.example.test",
        getToken: async () => "synthetic-token",
      }),
    ).resolves.toBeNull()
    expect(fetch).toHaveBeenCalledWith(
      "https://api.example.test/api/v1/scribe/capture-notes/visit_note_synthetic/source-refs",
      expect.objectContaining({ method: "GET" }),
    )
  })

  it("returns parsed data on 200", async () => {
    const fetch = vi.fn().mockResolvedValue(
      new Response(JSON.stringify(sample), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    )
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        fetch,
        baseUrl: "https://api.example.test",
        getToken: async () => "synthetic-token",
      }),
    ).resolves.toEqual(sample)
  })

  it("returns null when the 200 body fails the contract", async () => {
    const fetch = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ version: 1 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    )
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        fetch,
        baseUrl: "https://api.example.test",
        getToken: async () => "synthetic-token",
      }),
    ).resolves.toBeNull()
  })

  it("returns null when auth or transport fails", async () => {
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        getToken: async () => null,
        baseUrl: "https://api.example.test",
      }),
    ).resolves.toBeNull()

    const fetch = vi.fn().mockRejectedValue(new Error("offline"))
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        fetch,
        baseUrl: "https://api.example.test",
        getToken: async () => "synthetic-token",
      }),
    ).resolves.toBeNull()
  })
})
