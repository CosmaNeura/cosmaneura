import { useState } from "react"
import { href, useNavigate, useRevalidator } from "react-router"

import { CalendarPlus } from "lucide-react"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Icons } from "~/components/icons"
import { DateTimePicker } from "~/components/lingua-time/datetime-picker"
import { Input } from "~/components/ui/input"
import { Label } from "~/components/ui/label"
import { type Patient, appointmentCreate, client } from "~/configuration/client"
import { useToast } from "~/hooks/use-toast"
import { useTerminology } from "~/utils/terminology"

import { useQuery } from "@tanstack/react-query"
import { patientListOptions } from "client/@tanstack/react-query.gen"

export function NewAppointmentButton() {
  const t = useTerminology()
  const { toast } = useToast()
  const navigate = useNavigate()
  const revalidator = useRevalidator()
  const [open, setOpen] = useState(false)
  const [patientId, setPatientId] = useState("")
  const [when, setWhen] = useState<Date | undefined>(new Date())
  const [label, setLabel] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const { data: patients, isLoading } = useQuery({
    ...patientListOptions({ client }),
    enabled: open,
  })

  function reset() {
    setPatientId("")
    setWhen(new Date())
    setLabel("")
    setError(null)
  }

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault()
    if (!patientId) {
      setError(`Choose a ${t.patient} before saving`)
      return
    }
    if (!when) {
      setError("Enter an appointment date")
      return
    }
    setSubmitting(true)
    setError(null)
    const { data, error: apiError } = await appointmentCreate({
      client,
      body: {
        patient_id: patientId,
        appointment_date: when.toISOString(),
        appointment_name: label.trim() || null,
      },
    })
    setSubmitting(false)
    if (apiError || !data) {
      toast({
        title: "Could not add appointment",
        description: "Please check your connection and try again.",
        variant: "destructive",
      })
      return
    }
    toast({
      title: "Appointment added",
      description: "Meeting bots are not started by this action.",
    })
    reset()
    setOpen(false)
    void revalidator.revalidate()
    navigate(href("/notes/:id", { id: data.id }))
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        setOpen(next)
        if (!next) reset()
      }}
    >
      <DialogTrigger asChild>
        <Button variant="outline" size="sm" className="size-9 md:h-8 md:w-auto">
          <CalendarPlus className="h-4 w-4 md:mr-2" aria-hidden="true" />
          <span className="sr-only md:not-sr-only">New Appointment</span>
        </Button>
      </DialogTrigger>
      <DialogContent
        className="max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] overflow-y-auto rounded-lg"
        onOpenAutoFocus={(e) => e.preventDefault()}
      >
        <DialogHeader>
          <DialogTitle>New Appointment</DialogTitle>
          <DialogDescription>
            Create a visit for your {t.patientPlural}. Does not enable a meeting
            bot.
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={onSubmit} className="space-y-6">
          <div className="space-y-2">
            <Label htmlFor="new-appointment-patient">{t.patientTitle}</Label>
            <select
              id="new-appointment-patient"
              value={patientId}
              onChange={(event) => setPatientId(event.target.value)}
              disabled={isLoading}
              className="border-input bg-background focus-visible:ring-ring h-11 w-full rounded-md border px-3 text-base shadow-sm focus-visible:ring-1 focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50"
            >
              <option value="" disabled>
                {isLoading
                  ? `Loading ${t.patientPlural}…`
                  : `Select a ${t.patient}`}
              </option>
              {(patients as Patient[] | undefined)?.map((patient) => (
                <option key={patient.id} value={patient.id}>
                  {patient.name}
                </option>
              ))}
            </select>
            {error ? <p className="text-destructive text-sm">{error}</p> : null}
          </div>
          <div className="space-y-2">
            <Label htmlFor="new-appointment-date">Appointment date</Label>
            <DateTimePicker
              id="new-appointment-date"
              value={when}
              onChange={setWhen}
              showTimePicker
              suggestions={["Today", "Tomorrow"]}
              placeholder="Enter or pick a date"
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="new-appointment-label">Label (optional)</Label>
            <Input
              id="new-appointment-label"
              value={label}
              onChange={(event) => setLabel(event.target.value)}
              autoComplete="off"
              placeholder="Follow-up visit"
            />
          </div>
          <Button type="submit" disabled={submitting}>
            {submitting ? (
              <>
                <Icons.spinner className="mr-2 h-4 w-4 animate-spin" />
                Saving…
              </>
            ) : (
              "Add Appointment"
            )}
          </Button>
        </form>
      </DialogContent>
    </Dialog>
  )
}
