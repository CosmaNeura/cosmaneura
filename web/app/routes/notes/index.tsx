import { useRouteLoaderData } from "react-router"

import { SidebarInset } from "@/components/ui/sidebar"
import { FirstNoteChecklist } from "~/components/notes/FirstNoteChecklist"
import { Header } from "~/components/notes/Header"
import {
  type FirstNoteChecklistSource,
  shouldShowFirstNoteChecklist,
} from "~/lib/first-note-checklist"
import type { NotesLayoutData } from "~/lib/notes-list"
import { useTerminology } from "~/utils/terminology"

import { useQuery } from "@tanstack/react-query"
import { settingsDataOptions } from "client/@tanstack/react-query.gen"

export const meta = () => {
  return [
    { title: "Notetaking" },
    {
      name: "description",
      content: "Your visit notes",
    },
  ]
}

export function EmptySelectionState() {
  const t = useTerminology()
  return (
    <div className="text-muted-foreground text-center">
      <h2 className="mb-2 text-xl font-semibold">Select a {t.patient}</h2>
      <p className="text-sm">
        Choose a {t.patient} from the list to view their details
      </p>
    </div>
  )
}

export default function NotePage() {
  const layoutData = useRouteLoaderData("layouts/notes") as
    | NotesLayoutData
    | undefined
  const { data: settings } = useQuery({
    ...settingsDataOptions(),
  })
  const hasVisit = (layoutData?.appointments?.length ?? 0) > 0
  const checklistSource: FirstNoteChecklistSource | null = settings
    ? {
        eligible: settings.first_note_checklist_eligible === true,
        biography: settings.biography,
        notesSchema: settings.notes_schema,
        zoomConnected: settings.zoom_connected === true,
        onboardingCompleted: settings.onboarding_completed === true,
        hasVisit,
      }
    : null
  const showChecklist =
    checklistSource !== null && shouldShowFirstNoteChecklist(checklistSource)

  // the nested route will fill in the main content, so we can assume empty state here
  return (
    <SidebarInset>
      <Header />
      <div className="flex h-[calc(100vh-5rem)] flex-col items-center justify-center gap-8 px-5 py-8">
        {showChecklist && checklistSource ? (
          <FirstNoteChecklist source={checklistSource} />
        ) : (
          <EmptySelectionState />
        )}
      </div>
    </SidebarInset>
  )
}
