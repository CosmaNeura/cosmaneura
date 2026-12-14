import { describe, expect, it } from "vitest"

import {
  type FirstNoteChecklistSource,
  buildFirstNoteChecklistItems,
  shouldShowFirstNoteChecklist,
} from "./first-note-checklist"

function source(
  overrides: Partial<FirstNoteChecklistSource> = {},
): FirstNoteChecklistSource {
  return {
    eligible: true,
    biography: null,
    notesSchema: [],
    zoomConnected: false,
    onboardingCompleted: false,
    hasVisit: false,
    ...overrides,
  }
}

describe("buildFirstNoteChecklistItems", () => {
  it("marks each item from real onboarding / notes state", () => {
    const items = buildFirstNoteChecklistItems(
      source({
        biography: "Dermatology",
        notesSchema: [{ example_count: 1 }],
        zoomConnected: true,
        onboardingCompleted: true,
        hasVisit: true,
      }),
    )

    expect(items.map((item) => [item.id, item.done])).toEqual([
      ["biography", true],
      ["example_note", true],
      ["zoom", true],
      ["onboarding", true],
      ["first_note", true],
    ])
    expect(items.find((item) => item.id === "biography")?.href).toBe(
      "/settings#biography",
    )
    expect(items.find((item) => item.id === "example_note")?.href).toBe(
      "/settings#note-types",
    )
    expect(items.find((item) => item.id === "zoom")?.href).toBe(
      "/settings#zoom",
    )
    expect(items.find((item) => item.id === "first_note")?.description).toMatch(
      /Upload a visit recording/,
    )
  })

  it("treats blank biography and zero example counts as not done", () => {
    const items = buildFirstNoteChecklistItems(
      source({
        biography: "   ",
        notesSchema: [{ example_count: 0 }, { example_count: null }],
      }),
    )
    expect(items.find((item) => item.id === "biography")?.done).toBe(false)
    expect(items.find((item) => item.id === "example_note")?.done).toBe(false)
  })
})

describe("shouldShowFirstNoteChecklist", () => {
  it("renders for an eligible new self-serve practice with unfinished steps", () => {
    expect(shouldShowFirstNoteChecklist(source())).toBe(true)
  })

  it("does not render for a managed / ineligible practice", () => {
    expect(shouldShowFirstNoteChecklist(source({ eligible: false }))).toBe(
      false,
    )
  })

  it("does not render once the first visit exists", () => {
    expect(shouldShowFirstNoteChecklist(source({ hasVisit: true }))).toBe(false)
  })

  it("does not render when every checklist item is done", () => {
    expect(
      shouldShowFirstNoteChecklist(
        source({
          biography: "ok",
          notesSchema: [{ example_count: 2 }],
          zoomConnected: true,
          onboardingCompleted: true,
          hasVisit: true,
        }),
      ),
    ).toBe(false)
  })
})
