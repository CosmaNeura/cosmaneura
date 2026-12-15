/**
 * Typed client for capture-note source refs (PR2 endpoint).
 * Built against the contract; OpenAPI codegen is not required for this slice.
 */
import { z } from "zod"

import { internalApiFetch } from "~/lib/billing-recovery"
import { requireEnv } from "~/utils/environment"

const sourceRefStatus = z.enum([
  "supported",
  "quote_fallback",
  "review_required",
])

const sourceRefSentence = z.object({
  text: z.string(),
  turn_ids: z.array(z.string()),
  status: sourceRefStatus,
})

const sourceRefSection = z.object({
  section: z.string(),
  sentences: z.array(sourceRefSentence),
})

const sourceRefTurn = z.object({
  turn_id: z.string(),
  speaker: z.string(),
  text: z.string(),
})

export const captureNoteSourceRefsSchema = z.object({
  version: z.literal(1),
  note_id: z.string(),
  sections: z.array(sourceRefSection),
  turns: z.array(sourceRefTurn),
})

export type SourceRefStatus = z.infer<typeof sourceRefStatus>
export type SourceRefSentence = z.infer<typeof sourceRefSentence>
export type SourceRefSection = z.infer<typeof sourceRefSection>
export type SourceRefTurn = z.infer<typeof sourceRefTurn>
export type CaptureNoteSourceRefs = z.infer<typeof captureNoteSourceRefsSchema>

export const CAPTURE_NOTE_SOURCE_REFS_PATH =
  "/api/v1/scribe/capture-notes/{note_id}/source-refs"

export function captureNoteSourceRefsUrl(noteId: string, baseUrl?: string) {
  const origin = (baseUrl ?? requireEnv("VITE_PYTHON_URL")).replace(/\/$/, "")
  const path = CAPTURE_NOTE_SOURCE_REFS_PATH.replace(
    "{note_id}",
    encodeURIComponent(noteId),
  )
  return `${origin}${path}`
}

/** Validate a 200 payload; invalid shapes are treated as unavailable. */
export function parseCaptureNoteSourceRefs(
  payload: unknown,
): CaptureNoteSourceRefs | null {
  const parsed = captureNoteSourceRefsSchema.safeParse(payload)
  return parsed.success ? parsed.data : null
}

/**
 * Match a note section heading to source-ref section keys (case-insensitive).
 * Returns null when there is no usable prose for that heading.
 */
export function sourceRefSectionForTitle(
  refs: CaptureNoteSourceRefs,
  sectionTitle: string,
): SourceRefSection | null {
  const key = sectionTitle.trim().toLowerCase()
  const section = refs.sections.find(
    (entry) => entry.section.trim().toLowerCase() === key,
  )
  if (!section || section.sentences.length === 0) return null
  return section
}

export function turnsById(
  refs: CaptureNoteSourceRefs,
): Map<string, SourceRefTurn> {
  return new Map(refs.turns.map((turn) => [turn.turn_id, turn]))
}

/**
 * Fetch source refs for a note. Returns data only on HTTP 200 with a valid
 * contract body. 404, network errors, and malformed payloads all return null
 * so callers keep today's Markdown rendering (feature off in production).
 */
export async function getCaptureNoteSourceRefs(
  noteId: string,
  options: {
    signal?: AbortSignal
    fetch?: typeof fetch
    baseUrl?: string
    getToken?: () => Promise<string | null>
  } = {},
): Promise<CaptureNoteSourceRefs | null> {
  if (!noteId) return null

  try {
    const getToken =
      options.getToken ??
      (async () => {
        // Lazy + optional: never redirect to sign-in for this gated probe.
        const { getOptionalClient } = await import("~/configuration/clerk")
        const clerk = await getOptionalClient()
        return clerk?.session?.getToken() ?? null
      })
    const token = await getToken()
    if (!token) return null

    const fetchImpl = options.fetch ?? internalApiFetch
    const response = await fetchImpl(
      captureNoteSourceRefsUrl(noteId, options.baseUrl),
      {
        method: "GET",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/json",
        },
        signal: options.signal,
        credentials: "include",
        cache: "no-store",
      },
    )

    if (response.status !== 200) return null

    const body: unknown = await response.json()
    return parseCaptureNoteSourceRefs(body)
  } catch {
    return null
  }
}
