import { useEffect, useRef, useState } from "react"

import { AlertCircle } from "lucide-react"

import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"
import { zoomAuthUrl, zoomRevokedAck } from "~/configuration/client"
import { SETTINGS_STALE_TIME } from "~/configuration/tanstack-query"
import { toast } from "~/hooks/use-toast"
import {
  isZoomEnabled,
  shouldShowZoomDisconnectedBanner,
} from "~/utils/zoom-feature"

import { useUser } from "@clerk/clerk-react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { settingsDataOptions } from "client/@tanstack/react-query.gen"

export type ZoomHeaderStatus = "connected" | "not-connected" | "not-available"

const ZOOM_STATUS_LABELS: Record<ZoomHeaderStatus, string> = {
  connected: "Connected",
  "not-connected": "Not connected",
  "not-available": "Not available",
}

const ZOOM_STATUS_TONES: Record<ZoomHeaderStatus, [string, string]> = {
  connected: ["bg-success/10 text-foreground", "bg-success"],
  "not-connected": ["bg-warning/15 text-foreground", "bg-warning"],
  "not-available": ["bg-muted text-muted-foreground", "bg-muted-foreground/60"],
}

/** Derive the Schedule-header Zoom chip from enablement + connection only. */
export function resolveZoomHeaderStatus({
  zoomEnabled,
  zoomConnected,
}: {
  zoomEnabled: boolean
  zoomConnected: boolean | undefined
}): ZoomHeaderStatus {
  if (!zoomEnabled) return "not-available"
  if (zoomConnected === true) return "connected"
  return "not-connected"
}

export function ZoomStatusChip({ status }: { status: ZoomHeaderStatus }) {
  const label = ZOOM_STATUS_LABELS[status]
  const [badgeTone, dotTone] = ZOOM_STATUS_TONES[status]

  return (
    <div
      role="status"
      aria-label={`Zoom ${label}`}
      className={cn(
        "inline-flex shrink-0 items-center rounded-full px-2.5 py-0.5 text-xs font-medium whitespace-nowrap",
        badgeTone,
      )}
    >
      <span
        className={cn("mr-1 h-1.5 w-1.5 rounded-full", dotTone)}
        aria-hidden="true"
      />
      Zoom · {label}
    </div>
  )
}

async function startConnect(onError: () => void) {
  const { data } = await zoomAuthUrl()
  if (data?.url) {
    window.location.href = data.url
  } else {
    onError()
  }
}

export function ZoomConnectionAlert() {
  const { user } = useUser()
  const zoomEnabled = isZoomEnabled(user?.primaryEmailAddress?.emailAddress)
  const queryClient = useQueryClient()
  const { data } = useQuery({
    ...settingsDataOptions(),
    // Match the authenticated-layout loader's staleTime so this reads the
    // prefetched settings from cache instead of firing a second request.
    staleTime: SETTINGS_STALE_TIME,
    enabled: zoomEnabled,
  })
  const ackedRef = useRef(false)
  const [connecting, setConnecting] = useState(false)

  useEffect(() => {
    if (!data || ackedRef.current) return
    if (!data.zoom_revoked) return
    ackedRef.current = true

    toast({
      title: "Zoom integration disconnected",
      description:
        "The Cosmas meeting bot was disconnected. Reconnect to use the bot; Scribe app recording remains available.",
      variant: "destructive",
      duration: 10000,
    })

    zoomRevokedAck()
      .then(() =>
        queryClient.invalidateQueries({
          queryKey: settingsDataOptions().queryKey,
        }),
      )
      .catch(() => {
        // Swallow — next page load still uses the server had-connection
        // signal for the persistent banner.
      })
  }, [data, queryClient])

  if (
    !data ||
    !shouldShowZoomDisconnectedBanner({
      zoomEnabled,
      onboardingCompleted: data.onboarding_completed,
      zoomConnected: data.zoom_connected,
      zoomHadConnection: data.zoom_had_connection,
    })
  ) {
    return null
  }

  async function onConnect() {
    setConnecting(true)
    await startConnect(() => {
      toast({
        title: "Failed to start Zoom connection. Please try again.",
        variant: "destructive",
      })
      setConnecting(false)
    })
  }

  return (
    <div
      role="alert"
      className="border-warning/40 bg-warning/15 text-foreground flex items-center gap-3 border-b px-4 py-2 text-sm"
    >
      <AlertCircle className="h-4 w-4 shrink-0" />
      <span className="flex-1">
        The Cosmas meeting bot is not connected to Zoom. You can still record
        your meeting and prepare notes with the Scribe app.
      </span>
      <Button
        size="sm"
        variant="default"
        onClick={onConnect}
        disabled={connecting}
      >
        {connecting ? "Redirecting…" : "Reconnect Zoom"}
      </Button>
    </div>
  )
}
