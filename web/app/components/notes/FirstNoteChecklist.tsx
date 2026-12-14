import { Link } from "react-router"

import { Check, Circle } from "lucide-react"

import { UploadRecordingButton } from "@/components/notes/UploadRecordingButton"
import {
  FIRST_NOTE_CHECKLIST_TITLE,
  type FirstNoteChecklistItem,
  type FirstNoteChecklistSource,
  buildFirstNoteChecklistItems,
  shouldShowFirstNoteChecklist,
} from "~/lib/first-note-checklist"
import { cn } from "~/lib/utils"

export function FirstNoteChecklist({
  source,
}: {
  source: FirstNoteChecklistSource
}) {
  if (!shouldShowFirstNoteChecklist(source)) return null

  const items = buildFirstNoteChecklistItems(source)

  return (
    <section
      aria-label={FIRST_NOTE_CHECKLIST_TITLE}
      className="border-border bg-background mx-auto w-full max-w-lg rounded-lg border p-6 text-left shadow-sm"
      data-testid="first-note-checklist"
    >
      <h2 className="text-xl font-semibold tracking-tight">
        {FIRST_NOTE_CHECKLIST_TITLE}
      </h2>
      <p className="text-muted-foreground mt-1 text-sm">
        A short path from optional setup to your first visit note.
      </p>
      <ol className="mt-5 space-y-3">
        {items.map((item) => (
          <ChecklistRow key={item.id} item={item} />
        ))}
      </ol>
    </section>
  )
}

function ChecklistRow({ item }: { item: FirstNoteChecklistItem }) {
  const content = (
    <>
      <span
        className={cn(
          "mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full",
          item.done
            ? "bg-primary text-primary-foreground"
            : "border-border text-muted-foreground border",
        )}
        aria-hidden="true"
      >
        {item.done ? (
          <Check className="size-3.5" />
        ) : (
          <Circle className="size-2.5" />
        )}
      </span>
      <span className="min-w-0 flex-1">
        <span
          className={cn(
            "block text-sm font-medium",
            item.done && "text-muted-foreground line-through",
          )}
        >
          {item.title}
        </span>
        <span className="text-muted-foreground mt-0.5 block text-xs leading-relaxed">
          {item.description}
        </span>
      </span>
    </>
  )

  if (item.done) {
    return (
      <li
        className="flex gap-3 rounded-md px-2 py-2"
        data-testid={`first-note-checklist-item-${item.id}`}
        data-done="true"
      >
        {content}
        <span className="sr-only">Done</span>
      </li>
    )
  }

  if (item.id === "first_note") {
    return (
      <li
        className="hover:bg-muted/40 flex flex-col gap-3 rounded-md px-2 py-2 sm:flex-row sm:items-center"
        data-testid={`first-note-checklist-item-${item.id}`}
        data-done="false"
      >
        <div className="flex min-w-0 flex-1 gap-3">{content}</div>
        <UploadRecordingButton />
      </li>
    )
  }

  return (
    <li data-testid={`first-note-checklist-item-${item.id}`} data-done="false">
      <Link
        to={item.href}
        className="hover:bg-muted/40 flex gap-3 rounded-md px-2 py-2 transition-colors"
      >
        {content}
      </Link>
    </li>
  )
}
