import { useEffect, useId, useRef, useState } from "react"
import { useRevalidator } from "react-router"

import { Button } from "@/components/ui/button"
import { ToastAction } from "@/components/ui/toast"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import type {
  PriorNoteOverview,
  PriorNotePreview,
} from "~/configuration/client"
import { toast } from "~/hooks/use-toast"
import { appointmentDateFormat } from "~/lib/date"
import { cn } from "~/lib/utils"

const chipLabels: Record<PriorNotePreview["status"], string> = {
  included: "Included",
  reviewed: "Reviewed",
  needs_review: "Needs review",
  unavailable: "Unavailable",
}

const chipStyles: Record<PriorNotePreview["status"], string> = {
  included: "bg-success/10 text-success",
  reviewed: "bg-primary/10 text-primary",
  needs_review: "bg-warning/10 text-warning",
  unavailable: "bg-muted text-muted-foreground",
}

function selectionKey(overview: PriorNoteOverview): string {
  if (overview.selected_source_fingerprint) {
    return overview.selected_source_fingerprint
  }
  return overview.notes
    .filter((note) => note.status === "included")
    .map((note) => note.note_id)
    .sort()
    .join("|")
}

function reviewedSummary(overview: PriorNoteOverview): {
  reviewed: number
  total: number
} {
  const reviewed = overview.notes.filter(
    (note) => note.status === "included" || note.status === "reviewed",
  ).length
  return { reviewed, total: overview.notes.length }
}

function sessionPrepDisabledReason({
  revalidatorBusy,
  canOpenSessionPrep,
}: {
  revalidatorBusy: boolean
  canOpenSessionPrep: boolean
}): string | null {
  if (revalidatorBusy) {
    return "Wait for the prior notes refresh to finish."
  }
  if (!canOpenSessionPrep) {
    return "Review at least one prior note, then refresh this list to enable Session Prep."
  }
  return null
}

function PriorNoteStatusChip({
  status,
}: {
  status: PriorNotePreview["status"]
}) {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-medium whitespace-nowrap",
        chipStyles[status],
      )}
    >
      {chipLabels[status]}
    </span>
  )
}

export function SessionPrepPriorNotes({
  overview,
  onOpenSessionPrep,
  preparationState,
}: {
  overview: PriorNoteOverview
  onOpenSessionPrep?: () => void
  preparationState?: string | null
}) {
  const revalidator = useRevalidator()
  const disabledReasonId = useId()
  const previousOverviewRef = useRef(overview)
  const awaitingRefreshRef = useRef(false)
  const [displayOverview, setDisplayOverview] = useState(overview)

  useEffect(() => {
    const previous = previousOverviewRef.current
    const selectionChanged =
      awaitingRefreshRef.current &&
      selectionKey(previous) !== selectionKey(overview)

    if (selectionChanged) {
      const snapshot = previous
      toast({
        title: "Selection updated",
        description: "Prior note selection changed after refresh.",
        action: (
          <ToastAction
            altText="Undo selection change"
            onClick={() => setDisplayOverview(snapshot)}
          >
            Undo
          </ToastAction>
        ),
      })
    }

    awaitingRefreshRef.current = false
    setDisplayOverview(overview)
    previousOverviewRef.current = overview
  }, [overview])

  const hasReviewedSources = displayOverview.included_count > 0
  const hasPreparedBrief = preparationState === "ready"
  const canOpenSessionPrep = hasReviewedSources || hasPreparedBrief
  const revalidatorBusy = revalidator.state !== "idle"
  const sessionPrepDisabled = revalidatorBusy || !canOpenSessionPrep
  const disabledReason = onOpenSessionPrep
    ? sessionPrepDisabledReason({
        revalidatorBusy,
        canOpenSessionPrep,
      })
    : null
  const sessionPrepAction =
    preparationState === "update_needed"
      ? "Update Session Prep"
      : hasPreparedBrief
        ? "View Session Prep"
        : "Open Session Prep"
  const sourceStatus =
    preparationState === "pending" && hasReviewedSources
      ? "Session Prep is being prepared from " +
        displayOverview.included_count +
        " reviewed " +
        (displayOverview.included_count === 1 ? "note" : "notes") +
        ". Open it to follow progress."
      : displayOverview.included_count === 0
        ? "No reviewed prior notes are available for this visit yet."
        : displayOverview.included_count +
          " reviewed " +
          (displayOverview.included_count === 1 ? "note is" : "notes are") +
          " available for this visit."
  const { reviewed, total } = reviewedSummary(displayOverview)
  const selectionHelp = [
    "Included notes are the reviewed sources used for the next preparation.",
    hasReviewedSources
      ? "Review additional notes, then refresh this list when you want to change the selection."
      : hasPreparedBrief
        ? "The existing brief remains available to view. Review a prior note and refresh this list before preparing an update."
        : "Review at least one prior note, then refresh this list when you are ready to prepare Session Prep.",
  ].join(" ")

  function refreshPriorNotes() {
    awaitingRefreshRef.current = true
    previousOverviewRef.current = displayOverview
    void revalidator.revalidate()
  }

  const openButton = onOpenSessionPrep ? (
    <Button
      size="sm"
      onClick={onOpenSessionPrep}
      disabled={sessionPrepDisabled}
      aria-describedby={
        sessionPrepDisabled && disabledReason ? disabledReasonId : undefined
      }
    >
      {sessionPrepAction}
    </Button>
  ) : null

  return (
    <section
      aria-labelledby="prior-notes-title"
      className="mb-6 rounded-lg border p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 id="prior-notes-title" className="text-lg font-semibold">
            Prior visits for Session Prep
          </h2>
          {total > 0 && (
            <p className="text-muted-foreground mt-1 text-sm" role="status">
              {reviewed} of {total} reviewed
            </p>
          )}
        </div>
        <div className="flex flex-wrap gap-2">
          {openButton &&
            (sessionPrepDisabled && disabledReason ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="inline-flex">{openButton}</span>
                </TooltipTrigger>
                <TooltipContent>
                  <p className="max-w-xs">{disabledReason}</p>
                </TooltipContent>
              </Tooltip>
            ) : (
              openButton
            ))}
          <Button
            variant="outline"
            size="sm"
            disabled={revalidatorBusy}
            onClick={refreshPriorNotes}
          >
            {revalidatorBusy ? "Refreshing…" : "Refresh prior notes"}
          </Button>
        </div>
      </div>
      {sessionPrepDisabled && disabledReason && (
        <p
          id={disabledReasonId}
          className="text-muted-foreground mt-2 text-sm"
          role="status"
        >
          {disabledReason}
        </p>
      )}
      {preparationState === "update_needed" && (
        <p className="mt-2 text-sm font-medium" role="status">
          {hasReviewedSources
            ? "Reviewed prior notes changed. Update Session Prep to use the latest selection."
            : "Reviewed prior notes changed, but none are currently available. Review at least one prior note and refresh this list before updating Session Prep."}
        </p>
      )}
      <p className="mt-2 text-sm" role="status">
        {sourceStatus}
      </p>
      <p className="text-muted-foreground mt-1 text-sm">
        Session Prep uses up to five reviewed notes from prior visits in the
        last 18 months.{" "}
        <details className="mt-1 inline">
          <summary className="text-foreground cursor-pointer text-sm font-medium underline underline-offset-4">
            How selection works
          </summary>
          <span className="text-muted-foreground mt-1 block text-sm">
            {selectionHelp}
            {hasPreparedBrief
              ? " Previous Session Prep answers remain in the conversation view. Choose Show conversation in the panel to return to them and save an answer as Markdown."
              : null}
          </span>
        </details>
      </p>
      {displayOverview.notes.length ? (
        <ul className="mt-3 divide-y">
          {displayOverview.notes.map((note) => (
            <li
              key={note.note_id}
              className="flex flex-wrap items-center justify-between gap-2 py-3"
            >
              <div className="flex flex-wrap items-center gap-2">
                <p className="text-sm font-medium">
                  {note.note_type} ·{" "}
                  {appointmentDateFormat(note.appointment_date)}
                </p>
                <PriorNoteStatusChip status={note.status} />
              </div>
              <a
                className="text-primary text-sm underline underline-offset-4"
                href={`/notes/${encodeURIComponent(note.appointment_id)}?reviewNote=${encodeURIComponent(note.note_id)}#note-${encodeURIComponent(note.note_id)}`}
                target="_blank"
                rel="noopener noreferrer"
              >
                Open note{" "}
                <span className="sr-only">
                  {note.note_type} ·{" "}
                  {appointmentDateFormat(note.appointment_date)} in a new tab
                </span>
              </a>
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-muted-foreground mt-3 text-sm">
          No prior visit notes were found in this period.
        </p>
      )}
      {displayOverview.more_notes && (
        <p className="text-muted-foreground mt-2 text-sm">
          Showing the 20 most recent notes plus any older notes included in
          preparation.
        </p>
      )}
      {displayOverview.selection_limited && (
        <p className="text-muted-foreground mt-2 text-sm">
          Additional reviewed notes are outside the current preparation
          selection.
        </p>
      )}
    </section>
  )
}
