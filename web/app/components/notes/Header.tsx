import { NewAppointmentButton } from "@/components/notes/NewAppointmentButton"
import { NewPatientButton } from "@/components/notes/NewPatientButton"
import { UploadRecordingButton } from "@/components/notes/UploadRecordingButton"
import { PageHeader } from "~/components/shared/PageHeader"

export function Header({ title }: { title?: string }) {
  return (
    <PageHeader
      title={title ?? "Notes"}
      isPageTitle={title === undefined}
      actions={
        <div className="flex items-center gap-2">
          <NewPatientButton />
          <NewAppointmentButton />
          <UploadRecordingButton />
        </div>
      }
    />
  )
}
