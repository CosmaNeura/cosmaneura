/**
 * Typed client for capture-note source refs (PR2 Clerk web route).
 * Built against the contract; OpenAPI codegen is not required for this slice.
 */
import { z } from "zod"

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

/** Clerk/internal path from Core PR2 #1154 (same JSON as the agent reader). */
export const CAPTURE_NOTE_SOURCE_REFS_PATH =
  "/internal/v1/scribe/capture-notes/{note_id}/source-refs"

export function captureNoteSourceRefsPath(noteId: string) {
  return CAPTURE_NOTE_SOURCE_REFS_PATH.replace(
    "{note_id}",
    encodeURIComponent(noteId),
  )
}

/** @deprecated Prefer captureNoteSourceRefsPath; kept for absolute-URL test seams. */
export function captureNoteSourceRefsUrl(noteId: string, baseUrl?: string) {
  const path = captureNoteSourceRefsPath(noteId)
  if (!baseUrl) return path
  return `${baseUrl.replace(/\/$/, "")}${path}`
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

type SourceRefsRequestResult = {
  data?: unknown
  response: { status: number }
}

/**
 * Fetch source refs for a note via the configured Clerk client.
 * Returns data only on HTTP 200 with a valid contract body. 404, network
 * errors, and malformed payloads all return null so callers keep today's
 * Markdown rendering (feature off in production).
 */
export async function getCaptureNoteSourceRefs(
  noteId: string,
  options: {
    signal?: AbortSignal
    /** Test seam matching hey-api client.get result shape. */
    request?: (args: {
      url: string
      signal?: AbortSignal
    }) => Promise<SourceRefsRequestResult>
  } = {},
): Promise<CaptureNoteSourceRefs | null> {
  if (!noteId) return null

  const url = captureNoteSourceRefsPath(noteId)

  try {
    const request: (args: {
      url: string
      signal?: AbortSignal
    }) => Promise<SourceRefsRequestResult> =
      options.request ??
      (async (args) => {
        // Lazy: same configured Clerk + internalApiFetch client as noteDetail.
        const { client } = await import("~/configuration/client")
        const result = (await client.get({
          security: [{ scheme: "bearer", type: "http" }],
          url: args.url,
          signal: args.signal,
          throwOnError: false,
          cache: "no-store",
        } as Parameters<typeof client.get>[0])) as SourceRefsRequestResult
        return result
      })

    const result = await request({ url, signal: options.signal })
    if (result.response.status !== 200) return null
    return parseCaptureNoteSourceRefs(result.data)
  } catch {
    return null
  }
}
