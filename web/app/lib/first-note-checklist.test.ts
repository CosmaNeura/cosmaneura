import { readFileSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { describe, expect, it } from "vitest"

import {
  type FirstNoteChecklistSource,
  buildFirstNoteChecklistItems,
  shouldShowFirstNoteChecklist,
} from "./first-note-checklist"

const settingsSourcePath = join(
  dirname(fileURLToPath(import.meta.url)),
  "../routes/settings.tsx",
)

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
      "/settings#settings-biography",
    )
    expect(items.find((item) => item.id === "example_note")?.href).toBe(
      "/settings#settings-note-types",
    )
    expect(items.find((item) => item.id === "zoom")?.href).toBe(
      "/settings#settings-zoom",
    )
    expect(items.find((item) => item.id === "first_note")?.description).toMatch(
      /Upload a visit recording/,
    )
  })

  it("settings href anchors match real Settings section ids", () => {
    // Settings renders section ids via `anchorId(id)` => `settings-${id}`
    // with logical ids biography / note-types / zoom (see settings.tsx).
    const settingsSource = readFileSync(settingsSourcePath, "utf8")
    expect(settingsSource).toContain("return `settings-${id}`")
    expect(settingsSource).toContain('id: "biography"')
    expect(settingsSource).toContain('id: "note-types"')
    expect(settingsSource).toContain('id: "zoom"')

    const items = buildFirstNoteChecklistItems(source())
    const expectedAnchors: Record<string, string> = {
      biography: "settings-biography",
      example_note: "settings-note-types",
      zoom: "settings-zoom",
    }
    for (const [itemId, sectionId] of Object.entries(expectedAnchors)) {
      const href = items.find((item) => item.id === itemId)?.href
      expect(href).toBe(`/settings#${sectionId}`)
      const logicalId = sectionId.replace(/^settings-/, "")
      expect(settingsSource).toContain(`id: "${logicalId}"`)
    }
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
