import { useState } from "react"
import { Link, href, useNavigate, useRouteLoaderData } from "react-router"
import { useRevalidator } from "react-router"

import { Route } from "./+types/detail"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import { SidebarInset } from "@/components/ui/sidebar"
import { ScheduleLoadBoundary } from "~/components/ScheduleLoadBoundary"
import {
  ZoomStatusChip,
  resolveZoomHeaderStatus,
} from "~/components/ZoomConnectionAlert"
import { ConfirmDialog } from "~/components/shared/ConfirmDialog"
import { InnerScrollableContent } from "~/components/shared/InnerScrollableContent"
import { PageHeader } from "~/components/shared/PageHeader"
import { authorizeZoomCapture, cancelMeeting } from "~/configuration/client"
import type {
  Appointment,
  Patient,
  ZoomMeetingResponse,
} from "~/configuration/client"
import { toast } from "~/hooks/use-toast"
import {
  type MeetingNoteAvailability,
  loadMeetingNoteAvailability,
} from "~/lib/meeting-note-availability"
import { loadSchedule, scheduleLoadFailure } from "~/lib/schedule-load"
import { useTerminology } from "~/utils/terminology"
import { isZoomEnabled } from "~/utils/zoom-feature"

import { useUser } from "@clerk/clerk-react"

export function ErrorBoundary({ error }: { error: unknown }) {
  return <ScheduleLoadBoundary error={error} />
}

function formatDateTime(isoString: string): string {
  return new Date(isoString).toLocaleString(undefined, {
    weekday: "short",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  })
}

function formatDateOfBirth(isoString: string | null | undefined): string {
  if (!isoString) return "not provided"
  const calendarDate = isoString.slice(0, 10)
  return new Date(`${calendarDate}T00:00:00Z`).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  })
}

/** When to surface CaptureAuthorization terminal warnings on schedule detail. */
class CaptureStatusAlert {
  /** Normal meeting end sets capture_status "ended"; that is not a dropout. */
  static shouldShow(meeting: ZoomMeetingResponse): boolean {
    if (!meeting.capture_status) return false
    if (meeting.capture_status === "ended" && meeting.status === "ended") {
      return false
    }
    return true
  }
}

function CaptureAuthorization({
  appointments,
  meeting,
  patients,
}: {
  appointments: Appointment[]
  meeting: ZoomMeetingResponse
  patients: Patient[]
}) {
  const t = useTerminology()

  const [open, setOpen] = useState(false)
  const [selectedAppointmentId, setSelectedAppointmentId] = useState("")
  const [submitting, setSubmitting] = useState(false)
  const { revalidate } = useRevalidator()
  const patientsById = new Map(patients.map((patient) => [patient.id, patient]))
  const selectableAppointments = appointments.filter((appointment) =>
    patientsById.has(appointment.patient_id),
  )

  function resetForm() {
    setSelectedAppointmentId("")
  }

  function handleOpenChange(nextOpen: boolean) {
    if (submitting) return
    setOpen(nextOpen)
    if (!nextOpen) resetForm()
  }

  if (CaptureStatusAlert.shouldShow(meeting)) {
    return (
      <div
        role="status"
        className="border-warning/30 bg-warning/10 rounded-lg border p-4"
      >
        <p className="text-foreground font-medium">
          {meeting.capture_status === "permission_denied"
            ? "Zoom recording permission denied"
            : meeting.capture_status === "failed"
              ? "Meeting bot could not continue"
              : "Meeting bot has left the meeting"}
        </p>
        <p className="text-foreground mt-1 text-sm">
          Do not rely on the bot to capture the rest of this meeting. Check the
          linked visit for any partial notes. You can continue with Scribe after
          confirming consent. The bot will not restart automatically.
        </p>
        {meeting.appointment_id && (
          <Button variant="outline" asChild className="mt-3 w-full sm:w-auto">
            <Link to={href("/notes/:id", { id: meeting.appointment_id })}>
              Open linked visit
            </Link>
          </Button>
        )}
      </div>
    )
  }

  if (meeting.capture_authorized) {
    return (
      <div className="border-success/30 bg-success/10 rounded-lg border p-4">
        <p className="text-foreground font-medium">
          Cosmas meeting bot enabled
        </p>
        <p className="text-foreground mt-1 text-sm">
          Cosmas is authorized to join this Zoom meeting and prepare notes.
        </p>
      </div>
    )
  }

  async function handleAuthorize(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()

    if (!selectedAppointmentId) return

    setSubmitting(true)
    try {
      const { data, error } = await authorizeZoomCapture({
        path: { zoom_meeting_id: meeting.zoom_meeting_id },
        body: {
          appointment_id: selectedAppointmentId,
        },
      })

      if (error || !data) {
        toast({
          title: "Could not enable the meeting bot",
          description: "Please verify the selected appointment and try again.",
          variant: "destructive",
        })
        return
      }

      setOpen(false)
      resetForm()
      toast(
        data.state === "armed"
          ? { title: "Cosmas meeting bot enabled" }
          : {
              title: "Meeting bot authorization saved",
              description:
                "The bot will be armed automatically when Zoom starts this meeting.",
            },
      )
      revalidate()
    } catch {
      toast({
        title: "Could not enable the meeting bot",
        description: "Please try again.",
        variant: "destructive",
      })
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="rounded-lg border p-4">
      <p className="font-medium">Enable the Cosmas meeting bot</p>
      <p className="text-muted-foreground mt-1 text-sm">
        Link this Zoom meeting to an existing Cosmas appointment. Your{" "}
        {t.patient} will still be asked for recording consent in Zoom.
      </p>
      <Dialog open={open} onOpenChange={handleOpenChange}>
        <DialogTrigger asChild>
          <Button className="mt-4 w-full sm:w-auto">Enable meeting bot</Button>
        </DialogTrigger>
        <DialogContent
          className="max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] overflow-y-auto rounded-lg sm:max-w-md"
          data-ph-no-capture=""
          data-sentry-block=""
        >
          <DialogHeader>
            <DialogTitle>Select the appointment</DialogTitle>
            <DialogDescription>
              Choose the existing Cosmas appointment that belongs to this Zoom
              visit. This does not replace your {t.patientPossessive} in-meeting
              recording consent.
            </DialogDescription>
          </DialogHeader>
          <form onSubmit={handleAuthorize} className="space-y-5">
            {selectableAppointments.length ? (
              <div className="space-y-2">
                <Label htmlFor="capture-appointment">Cosmas appointment</Label>
                <select
                  id="capture-appointment"
                  value={selectedAppointmentId}
                  onChange={(event) =>
                    setSelectedAppointmentId(event.target.value)
                  }
                  required
                  disabled={submitting}
                  className="border-input bg-background focus-visible:ring-ring h-11 w-full rounded-md border px-3 text-base shadow-sm focus-visible:ring-1 focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <option value="" disabled>
                    Select an appointment
                  </option>
                  {selectableAppointments.map((appointment) => {
                    const patient = patientsById.get(appointment.patient_id)
                    if (!patient) return null

                    return (
                      <option key={appointment.id} value={appointment.id}>
                        {patient.name} — DOB{" "}
                        {formatDateOfBirth(patient.date_of_birth)} —{" "}
                        {formatDateTime(appointment.appointment_date)}
                      </option>
                    )
                  })}
                </select>
              </div>
            ) : (
              <p className="text-muted-foreground rounded-md border p-3 text-sm">
                No existing Cosmas appointments are available to link.
              </p>
            )}
            <p className="text-muted-foreground text-sm">
              Confirm that the selected appointment is for this Zoom visit
              before enabling the bot.
            </p>
            <DialogFooter className="gap-2 sm:gap-0">
              <Button
                type="button"
                variant="outline"
                onClick={() => handleOpenChange(false)}
                disabled={submitting}
                className="w-full sm:w-auto"
              >
                Cancel
              </Button>
              <Button
                type="submit"
                disabled={submitting || !selectedAppointmentId}
                className="w-full sm:w-auto"
              >
                {submitting ? "Enabling..." : "Confirm and enable"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  )
}

export function MeetingDetail({
  appointments,
  captureEnabled,
  meeting,
  noteAvailability = null,
  patients,
}: {
  appointments: Appointment[]
  captureEnabled: boolean
  meeting: ZoomMeetingResponse
  noteAvailability?: MeetingNoteAvailability | null
  patients: Patient[]
}) {
  const t = useTerminology()
  const { revalidate } = useRevalidator()
  const navigate = useNavigate()

  const [confirmingCancel, setConfirmingCancel] = useState(false)
  const [cancelling, setCancelling] = useState(false)

  const isScheduled = meeting.status === "scheduled"
  const isActive =
    meeting.status === "scheduled" || meeting.status === "started"
  const isEnded = meeting.status === "ended"

  async function handleCancel() {
    setCancelling(true)
    const { error } = await cancelMeeting({
      path: { zoom_meeting_id: meeting.zoom_meeting_id },
    })

    if (error) {
      toast({
        title: "Couldn't cancel the meeting",
        description: "The meeting is still scheduled. Please try again.",
        variant: "destructive",
      })
      setCancelling(false)
      return
    }

    setCancelling(false)
    setConfirmingCancel(false)
    toast({ title: "Meeting cancelled" })
    revalidate()
    navigate(href("/schedule"))
  }

  return (
    <div>
      <div className="mb-6">
        <h1
          className="mb-1 text-2xl font-semibold"
          data-ph-no-capture=""
          data-sentry-block=""
        >
          {meeting.topic}
        </h1>
        <p className="text-muted-foreground text-sm">
          {formatDateTime(meeting.start_time)} · {meeting.duration} min
        </p>
      </div>

      <div className="flex gap-3">
        {isActive && meeting.join_url && (
          <Button
            asChild
            className="bg-[#0E72ED] text-white hover:bg-[#0E72ED]/90"
          >
            <a
              href={meeting.join_url}
              target="_blank"
              rel="noopener noreferrer"
              data-ph-no-capture=""
              data-sentry-block=""
            >
              Join Meeting
            </a>
          </Button>
        )}

        {isScheduled && (
          <ConfirmDialog
            trigger={<Button variant="outline">Cancel meeting</Button>}
            open={confirmingCancel}
            onOpenChange={setConfirmingCancel}
            title={`Cancel your ${formatDateTime(meeting.start_time)} meeting?`}
            description={`The meeting link will stop working for your ${t.patient}. This can't be undone.`}
            cancelLabel="Keep meeting"
            confirmLabel="Yes, cancel meeting"
            pendingLabel="Cancelling..."
            pending={cancelling}
            onConfirm={handleCancel}
          />
        )}
      </div>

      {captureEnabled &&
        (isActive || CaptureStatusAlert.shouldShow(meeting)) && (
          <div className="mt-6">
            <CaptureAuthorization
              meeting={meeting}
              appointments={appointments}
              patients={patients}
            />
          </div>
        )}

      {isEnded && (
        <div className="mt-6 border-t pt-6">
          {meeting.appointment_id ? (
            <div>
              <p className="text-muted-foreground mb-2 text-sm">
                This meeting has ended.{" "}
                {noteAvailability === "ready"
                  ? "Notes are available for the linked visit."
                  : noteAvailability === "missing"
                    ? "No note is available for the linked visit yet."
                    : "Note availability could not be checked."}
              </p>
              <Button variant="outline" asChild>
                <Link to={href("/notes/:id", { id: meeting.appointment_id })}>
                  {noteAvailability === "ready"
                    ? "View notes →"
                    : "Open visit →"}
                </Link>
              </Button>
            </div>
          ) : (
            <p className="text-muted-foreground text-sm italic">
              This meeting has ended. No visit is linked.
            </p>
          )}
        </div>
      )}

      {!isEnded && (
        <div className="mt-6 border-t pt-6">
          <p className="text-muted-foreground text-sm italic">
            After the meeting, open the linked visit to check for notes.
          </p>
        </div>
      )}
    </div>
  )
}

export async function clientLoader(args: Route.ClientLoaderArgs) {
  const { noteList, patientList } = await import("~/configuration/client")
  const data = await loadSchedule(args.request)
  const captureEnabled = data.capture_available ?? false

  const meeting = data.meetings.find(
    (m) => m.zoom_meeting_id === args.params.zoom_meeting_id,
  )

  if (!meeting) {
    throw scheduleLoadFailure("unavailable")
  }

  const needsAppointmentOptions =
    captureEnabled &&
    !meeting.capture_authorized &&
    (meeting.status === "scheduled" || meeting.status === "started")
  if (!needsAppointmentOptions) {
    const noteAvailability =
      meeting.status === "ended" && meeting.appointment_id
        ? await loadMeetingNoteAvailability(
            meeting.appointment_id,
            args.request,
          )
        : null
    return {
      appointments: [],
      appointmentsUnavailable: false,
      captureEnabled,
      meeting,
      noteAvailability,
      patients: [],
    }
  }

  const [
    { data: noteData, error: noteError },
    { data: patientData, error: patientError },
  ] = await Promise.all([noteList(), patientList()])

  return {
    appointments: noteData?.appointments ?? [],
    appointmentsUnavailable: Boolean(noteError || patientError),
    captureEnabled,
    meeting,
    noteAvailability: null,
    patients: patientData ?? [],
  }
}

export default function ScheduleDetailPage({
  loaderData,
}: Route.ComponentProps) {
  const {
    appointments,
    appointmentsUnavailable,
    captureEnabled,
    meeting,
    noteAvailability,
    patients,
  } = loaderData
  const scheduleLoaderData = useRouteLoaderData("layouts/schedule") as
    | { zoom_connected: boolean }
    | undefined
  const { user } = useUser()
  const zoomEnabled = isZoomEnabled(user?.primaryEmailAddress?.emailAddress)
  const zoomStatus = resolveZoomHeaderStatus({
    zoomEnabled,
    zoomConnected: scheduleLoaderData?.zoom_connected,
  })

  return (
    <SidebarInset>
      <PageHeader
        title={meeting.topic}
        actions={<ZoomStatusChip status={zoomStatus} />}
      />
      <InnerScrollableContent>
        {appointmentsUnavailable ? (
          <p className="text-muted-foreground mb-4 rounded-md border p-3 text-sm">
            Appointments could not be loaded. Refresh the page and try again.
          </p>
        ) : null}
        <MeetingDetail
          meeting={meeting}
          noteAvailability={noteAvailability}
          appointments={appointments}
          captureEnabled={captureEnabled}
          patients={patients}
        />
      </InnerScrollableContent>
    </SidebarInset>
  )
}
