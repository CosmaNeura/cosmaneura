/**
 * Typed client for capture-note source refs (PR2 Clerk web route).
 * Built against the contract; OpenAPI codegen is not required for this slice.
 */
import { z } from "zod"

import { sha256Hex } from "~/utils/email-allowlist"

const sourceRefStatus = z.enum([
  "supported",
  "quote_fallback",
  "review_required",
])

const sourceRefSentence = z.object({
  text: z.string().trim().min(1),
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

/**
 * Stable content digest for a note's section map. A corrected note changes this
 * key so stale prose cannot stick to the new content.
 */
export function noteContentDigest(
  note: Record<string, string>,
  contentSha256?: string | null,
): string {
  if (contentSha256) return contentSha256
  const stable = Object.keys(note)
    .sort()
    .map((key) => `${JSON.stringify(key)}:${JSON.stringify(note[key] ?? "")}`)
    .join("|")
  return sha256Hex(stable)
}

export function sourceRefsCacheKey(noteId: string, digest: string) {
  return `${noteId}:${digest}`
}

const resolvedCache = new Map<string, CaptureNoteSourceRefs | null>()
const inflightCache = new Map<string, Promise<CaptureNoteSourceRefs | null>>()

/** Test seam: drop memoised source-refs responses. */
export function clearCaptureNoteSourceRefsCache() {
  resolvedCache.clear()
  inflightCache.clear()
}

/** Validate a 200 payload; invalid shapes are treated as unavailable. */
export function parseCaptureNoteSourceRefs(
  payload: unknown,
  expectedNoteId?: string,
): CaptureNoteSourceRefs | null {
  const parsed = captureNoteSourceRefsSchema.safeParse(payload)
  if (!parsed.success) return null
  if (expectedNoteId !== undefined && parsed.data.note_id !== expectedNoteId) {
    return null
  }
  return parsed.data
}

/**
 * Match a note section heading to source-ref section keys (case-insensitive).
 * Returns null when there is no usable prose for that heading (empty / no
 * valid sentences → fall back to Markdown).
 */
export function sourceRefSectionForTitle(
  refs: CaptureNoteSourceRefs,
  sectionTitle: string,
): SourceRefSection | null {
  const key = sectionTitle.trim().toLowerCase()
  const section = refs.sections.find(
    (entry) => entry.section.trim().toLowerCase() === key,
  )
  if (!section) return null
  const sentences = section.sentences.filter(
    (sentence) => sentence.text.trim().length > 0,
  )
  if (sentences.length === 0) return null
  return sentences === section.sentences ? section : { ...section, sentences }
}

/** Unique turn ids in order (avoids duplicate React keys / repeated quotes). */
export function uniqueTurnIds(turnIds: string[]): string[] {
  const seen = new Set<string>()
  const unique: string[] = []
  for (const turnId of turnIds) {
    if (seen.has(turnId)) continue
    seen.add(turnId)
    unique.push(turnId)
  }
  return unique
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

type GetCaptureNoteSourceRefsOptions = {
  /** Content digest; required so corrected notes cannot reuse stale prose. */
  digest: string
  signal?: AbortSignal
  /** Test seam matching hey-api client.get result shape. */
  request?: (args: {
    url: string
    signal?: AbortSignal
  }) => Promise<SourceRefsRequestResult>
  /** Skip memo (tests that assert per-call transport). */
  bypassCache?: boolean
}

async function fetchCaptureNoteSourceRefs(
  noteId: string,
  options: GetCaptureNoteSourceRefsOptions,
): Promise<CaptureNoteSourceRefs | null> {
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
    if (options.signal?.aborted) return null
    if (result.response.status !== 200) return null
    return parseCaptureNoteSourceRefs(result.data, noteId)
  } catch {
    return null
  }
}

/**
 * Fetch source refs for a note via the configured Clerk client.
 * Returns data only on HTTP 200 with a valid contract body whose note_id
 * matches the request. 404, network errors, mismatched ids, and malformed
 * payloads all return null so callers keep today's Markdown rendering
 * (feature off in production). Memoised per note id + content digest.
 */
export async function getCaptureNoteSourceRefs(
  noteId: string,
  options: GetCaptureNoteSourceRefsOptions,
): Promise<CaptureNoteSourceRefs | null> {
  if (!noteId || !options.digest) return null

  const key = sourceRefsCacheKey(noteId, options.digest)
  if (!options.bypassCache) {
    if (resolvedCache.has(key)) return resolvedCache.get(key) ?? null
    const inflight = inflightCache.get(key)
    if (inflight) return inflight
  }

  const pending = fetchCaptureNoteSourceRefs(noteId, options).then((refs) => {
    if (!options.signal?.aborted && !options.bypassCache) {
      resolvedCache.set(key, refs)
    }
    inflightCache.delete(key)
    return refs
  })

  if (!options.bypassCache) inflightCache.set(key, pending)
  return pending
}
