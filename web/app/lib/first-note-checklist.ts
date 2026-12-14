/**
 * "Get to your first note" checklist — derived from existing onboarding step
 * state (biography, example note, Zoom, onboarding complete) plus the Notes
 * empty-state goal (upload a visit recording).
 *
 * No parallel onboarding model: every done flag comes from live settings /
 * notes list state the app already exposes.
 */

export type FirstNoteChecklistItemId =
  | "biography"
  | "example_note"
  | "zoom"
  | "onboarding"
  | "first_note"

export type FirstNoteChecklistItem = {
  id: FirstNoteChecklistItemId
  title: string
  description: string
  done: boolean
  /** In-app destination for the incomplete step. */
  href: string
}

export type FirstNoteChecklistSource = {
  eligible: boolean
  biography: string | null | undefined
  notesSchema:
    | ReadonlyArray<{ example_count?: number | null }>
    | null
    | undefined
  zoomConnected: boolean
  onboardingCompleted: boolean
  /** True when the doctor already has at least one visit (notes empty state gone). */
  hasVisit: boolean
}

export const FIRST_NOTE_CHECKLIST_TITLE = "Get to your first note"

export function buildFirstNoteChecklistItems(
  source: FirstNoteChecklistSource,
): FirstNoteChecklistItem[] {
  const hasExampleNote = (source.notesSchema ?? []).some(
    (schema) => (schema.example_count ?? 0) > 0,
  )
  const hasBiography = Boolean(source.biography?.trim())

  return [
    {
      id: "biography",
      title: "Tell us about yourself",
      description:
        "Add a short biography so Cosmas can personalize your notes.",
      done: hasBiography,
      href: "/settings#settings-biography",
    },
    {
      id: "example_note",
      title: "Upload an example note",
      description: "Share a high-quality note so Cosmas can learn your style.",
      done: hasExampleNote,
      href: "/settings#settings-note-types",
    },
    {
      id: "zoom",
      title: "Connect Zoom",
      description:
        "Let Cosmas join meetings and draft notes after each session.",
      done: source.zoomConnected,
      href: "/settings#settings-zoom",
    },
    {
      id: "onboarding",
      title: "Finish setup",
      description: "Complete onboarding so you can start using Cosmas.",
      done: source.onboardingCompleted,
      href: "/onboarding",
    },
    {
      id: "first_note",
      title: "Create your first note",
      description: "Upload a visit recording to create your first note.",
      done: source.hasVisit,
      href: "/notes",
    },
  ]
}

export function shouldShowFirstNoteChecklist(
  source: FirstNoteChecklistSource,
): boolean {
  if (!source.eligible) return false
  // Notes empty state implies the journey ends at the first visit/note.
  if (source.hasVisit) return false
  const items = buildFirstNoteChecklistItems(source)
  return items.some((item) => !item.done)
}
