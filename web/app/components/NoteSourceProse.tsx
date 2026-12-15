import { useId, useState } from "react"

import {
  type CaptureNoteSourceRefs,
  type SourceRefSentence,
  type SourceRefTurn,
  turnsById,
} from "~/lib/note-source-refs-api"

function SourceTap({
  sentence,
  turns,
}: {
  sentence: SourceRefSentence
  turns: Map<string, SourceRefTurn>
}) {
  const [open, setOpen] = useState(false)
  const panelId = useId()
  const referenced = sentence.turn_ids
    .map((turnId) => turns.get(turnId))
    .filter((turn): turn is SourceRefTurn => Boolean(turn))

  return (
    <div className="mt-1">
      <button
        type="button"
        className="text-muted-foreground hover:text-foreground text-sm underline-offset-2 hover:underline"
        aria-label={`Source for: ${sentence.text}`}
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((value) => !value)}
      >
        Source
      </button>
      {open && (
        <div
          id={panelId}
          className="border-border bg-muted/40 mt-2 space-y-2 border-l-2 py-1 pl-3 text-sm"
          data-note-source-panel=""
        >
          {referenced.length === 0 ? (
            <p className="text-muted-foreground">No source turns available.</p>
          ) : (
            referenced.map((turn) => (
              <figure key={turn.turn_id} className="space-y-0.5">
                <figcaption className="font-medium">{turn.speaker}</figcaption>
                <blockquote className="text-foreground/90">
                  {turn.text}
                </blockquote>
              </figure>
            ))
          )}
        </div>
      )}
    </div>
  )
}

function SentenceRow({
  sentence,
  turns,
}: {
  sentence: SourceRefSentence
  turns: Map<string, SourceRefTurn>
}) {
  const asQuote = sentence.status === "quote_fallback"
  const needsReview = sentence.status === "review_required"

  return (
    <li className="mb-3 list-none" data-sentence-status={sentence.status}>
      {asQuote ? (
        <blockquote className="border-border border-l-2 pl-3 italic">
          {sentence.text}
        </blockquote>
      ) : (
        <p>{sentence.text}</p>
      )}
      {needsReview && (
        <p
          role="status"
          className="text-destructive mt-1 text-sm font-medium"
          data-review-required=""
        >
          Review required
        </p>
      )}
      <SourceTap sentence={sentence} turns={turns} />
    </li>
  )
}

/** Prose renderer for a source-ref section (only used after a 200 response). */
export function NoteSourceProse({
  sectionTitle,
  sentences,
  refs,
}: {
  sectionTitle: string
  sentences: SourceRefSentence[]
  refs: CaptureNoteSourceRefs
}) {
  const turns = turnsById(refs)

  return (
    <div data-note-source-prose="" data-section={sectionTitle}>
      <ul className="m-0 list-none space-y-0 p-0">
        {sentences.map((sentence, index) => (
          <SentenceRow
            key={`${sectionTitle}:${index}:${sentence.text.slice(0, 24)}`}
            sentence={sentence}
            turns={turns}
          />
        ))}
      </ul>
    </div>
  )
}
