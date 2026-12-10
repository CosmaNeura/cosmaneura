import { format } from "date-fns"
import { useState } from "react"
import { useRevalidator } from "react-router"

import { UserPlus } from "lucide-react"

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
import { client, patientCreate } from "~/configuration/client"
import { useToast } from "~/hooks/use-toast"
import { useTerminology } from "~/utils/terminology"

export function NewPatientButton() {
  const t = useTerminology()
  const { toast } = useToast()
  const revalidator = useRevalidator()
  const [open, setOpen] = useState(false)
  const [name, setName] = useState("")
  const [dob, setDob] = useState<Date | undefined>()
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)

  function reset() {
    setName("")
    setDob(undefined)
    setError(null)
  }

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault()
    const trimmed = name.trim()
    if (!trimmed) {
      setError(`Enter a ${t.patient} name`)
      return
    }
    setSubmitting(true)
    setError(null)
    const { data, error: apiError } = await patientCreate({
      client,
      body: {
        name: trimmed,
        date_of_birth: dob ? format(dob, "yyyy-MM-dd'T'00:00:00") : null,
      },
    })
    setSubmitting(false)
    if (apiError || !data) {
      toast({
        title: `Could not add ${t.patient}`,
        description: "Please check your connection and try again.",
        variant: "destructive",
      })
      return
    }
    toast({
      title: `${t.patientTitle} added`,
      description: `${data.name} is ready to use.`,
    })
    reset()
    setOpen(false)
    void revalidator.revalidate()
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
          <UserPlus className="h-4 w-4 md:mr-2" aria-hidden="true" />
          <span className="sr-only md:not-sr-only">New {t.patientTitle}</span>
        </Button>
      </DialogTrigger>
      <DialogContent
        className="max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] overflow-y-auto rounded-lg"
        onOpenAutoFocus={(e) => e.preventDefault()}
      >
        <DialogHeader>
          <DialogTitle>New {t.patientTitle}</DialogTitle>
          <DialogDescription>
            Add a {t.patient} owned by your signed-in account.
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={onSubmit} className="space-y-6">
          <div className="space-y-2">
            <Label htmlFor="new-patient-name">{t.patientTitle} name</Label>
            <Input
              id="new-patient-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              autoComplete="off"
            />
            {error ? <p className="text-destructive text-sm">{error}</p> : null}
          </div>
          <div className="space-y-2">
            <Label htmlFor="new-patient-dob">Date of birth (optional)</Label>
            <DateTimePicker
              id="new-patient-dob"
              value={dob}
              onChange={setDob}
              showTimePicker={false}
              suggestions={[]}
              placeholder="Optional date of birth"
            />
          </div>
          <Button type="submit" disabled={submitting}>
            {submitting ? (
              <>
                <Icons.spinner className="mr-2 h-4 w-4 animate-spin" />
                Saving…
              </>
            ) : (
              `Add ${t.patientTitle}`
            )}
          </Button>
        </form>
      </DialogContent>
    </Dialog>
  )
}
