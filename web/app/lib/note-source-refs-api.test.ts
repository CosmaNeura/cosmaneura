import { afterEach, describe, expect, it, vi } from "vitest"

import {
  type CaptureNoteSourceRefs,
  captureNoteSourceRefsPath,
  captureNoteSourceRefsUrl,
  clearCaptureNoteSourceRefsCache,
  getCaptureNoteSourceRefs,
  noteContentDigest,
  parseCaptureNoteSourceRefs,
  sourceRefSectionForTitle,
  uniqueTurnIds,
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

afterEach(() => {
  clearCaptureNoteSourceRefsCache()
})

describe("parseCaptureNoteSourceRefs", () => {
  it("accepts a valid contract payload", () => {
    expect(parseCaptureNoteSourceRefs(sample)).toEqual(sample)
  })

  it("rejects the wrong version or missing fields", () => {
    expect(parseCaptureNoteSourceRefs({ ...sample, version: 2 })).toBeNull()
    expect(parseCaptureNoteSourceRefs({ note_id: "x" })).toBeNull()
  })

  it("rejects a payload whose note_id does not equal the requested id", () => {
    expect(parseCaptureNoteSourceRefs(sample, "visit_note_other")).toBeNull()
    expect(parseCaptureNoteSourceRefs(sample, "visit_note_synthetic")).toEqual(
      sample,
    )
  })

  it("rejects empty or whitespace-only sentence text", () => {
    expect(
      parseCaptureNoteSourceRefs({
        ...sample,
        sections: [
          {
            section: "plan",
            sentences: [
              { text: "   ", turn_ids: ["turn_1"], status: "supported" },
            ],
          },
        ],
      }),
    ).toBeNull()
    expect(
      parseCaptureNoteSourceRefs({
        ...sample,
        sections: [
          {
            section: "plan",
            sentences: [
              { text: "", turn_ids: ["turn_1"], status: "supported" },
            ],
          },
        ],
      }),
    ).toBeNull()
  })
})

describe("sourceRefSectionForTitle", () => {
  it("matches section titles case-insensitively and skips empty prose", () => {
    expect(sourceRefSectionForTitle(sample, "Plan")?.sentences).toHaveLength(3)
    expect(sourceRefSectionForTitle(sample, "OBJECTIVE")).toBeNull()
    expect(sourceRefSectionForTitle(sample, "history")).toBeNull()
  })

  it("treats a section with no valid sentence as invalid (Markdown fallback)", () => {
    const emptySectionOnly: CaptureNoteSourceRefs = {
      ...sample,
      sections: [{ section: "plan", sentences: [] }],
    }
    expect(sourceRefSectionForTitle(emptySectionOnly, "Plan")).toBeNull()
  })
})

describe("uniqueTurnIds", () => {
  it("de-dupes turn ids while preserving order", () => {
    expect(uniqueTurnIds(["a", "b", "a", "c", "b"])).toEqual(["a", "b", "c"])
  })
})

describe("noteContentDigest", () => {
  it("changes when note content changes and prefers content_sha256 when set", () => {
    const first = noteContentDigest({ Plan: "A" })
    const second = noteContentDigest({ Plan: "B" })
    expect(first).not.toEqual(second)
    expect(noteContentDigest({ Plan: "A" }, "f".repeat(64))).toBe(
      "f".repeat(64),
    )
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
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        digest: "d1",
        request,
        bypassCache: true,
      }),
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
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        digest: "d1",
        request,
        bypassCache: true,
      }),
    ).resolves.toEqual(sample)
  })

  it("returns null when the 200 body fails the contract", async () => {
    const request = vi.fn().mockResolvedValue({
      data: { version: 1 },
      response: { status: 200 },
    })
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        digest: "d1",
        request,
        bypassCache: true,
      }),
    ).resolves.toBeNull()
  })

  it("returns null when transport fails", async () => {
    const request = vi.fn().mockRejectedValue(new Error("offline"))
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        digest: "d1",
        request,
        bypassCache: true,
      }),
    ).resolves.toBeNull()
  })

  it("rejects a 200 payload whose note_id does not match the request", async () => {
    const request = vi.fn().mockResolvedValue({
      data: { ...sample, note_id: "visit_note_other" },
      response: { status: 200 },
    })
    await expect(
      getCaptureNoteSourceRefs("visit_note_synthetic", {
        digest: "d1",
        request,
        bypassCache: true,
      }),
    ).resolves.toBeNull()
  })

  it("memoises per note id plus digest so a second open makes no request", async () => {
    const request = vi.fn().mockResolvedValue({
      data: sample,
      response: { status: 200 },
    })
    const first = await getCaptureNoteSourceRefs("visit_note_synthetic", {
      digest: "same",
      request,
    })
    const second = await getCaptureNoteSourceRefs("visit_note_synthetic", {
      digest: "same",
      request,
    })
    expect(first).toEqual(sample)
    expect(second).toEqual(sample)
    expect(request).toHaveBeenCalledTimes(1)

    await getCaptureNoteSourceRefs("visit_note_synthetic", {
      digest: "changed",
      request,
    })
    expect(request).toHaveBeenCalledTimes(2)
  })
})
