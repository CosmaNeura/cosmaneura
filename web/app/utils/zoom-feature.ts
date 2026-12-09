// Preserve the existing beta cohort. The two synthetic lab accounts are a
// Zoom-only staging addition; they do not receive unrelated beta features.
// Production opens Zoom for every account via isBetaUserEnabled's everyone-on
// latch, but staging-only accounts stay out of production (second-bot risk).
import { getDeploymentEnvironment } from "./deployment-environment"
import { isBetaUserEnabled } from "./beta-access"

const STAGING_ZOOM_LAB_EMAILS = new Set([
  "scribe-lab-a+clerk_test@cosmaneura.com",
  "scribe-lab-b+clerk_test@cosmaneura.com",
])

// Staging reviewer + lab accounts. Mirrored from app/services/zoom_webhooks.py
// STAGING_ZOOM_EMAILS. Never enable these in production.
const STAGING_ONLY_ZOOM_EMAILS = new Set([
  "zoom-reviewer@cosmaneura.com",
  ...STAGING_ZOOM_LAB_EMAILS,
])

function isExactStagingOrigin(): boolean {
  try {
    const url = new URL(import.meta.env.VITE_PYTHON_URL ?? "")
    return (
      url.origin === "https://staging-app.cosmaneura.com" &&
      url.username === "" &&
      url.password === "" &&
      url.pathname === "/" &&
      url.search === "" &&
      url.hash === ""
    )
  } catch {
    return false
  }
}

export const ZOOM_HAD_CONNECTION_STORAGE_PREFIX = "cosmas.zoom.had-connection:"

export function zoomHadConnectionStorageKey(doctorId: string): string {
  return `${ZOOM_HAD_CONNECTION_STORAGE_PREFIX}${doctorId}`
}

/** Persist that this account had a live Zoom connection (banner signal). */
export function rememberZoomConnection(doctorId: string): void {
  try {
    window.localStorage.setItem(zoomHadConnectionStorageKey(doctorId), "1")
  } catch {
    // Private mode / quota — banner stays hidden rather than false-positive.
  }
}

/** True when this browser previously saw zoom_connected for this doctor. */
export function hasRememberedZoomConnection(doctorId: string): boolean {
  try {
    return (
      window.localStorage.getItem(zoomHadConnectionStorageKey(doctorId)) ===
      "1"
    )
  } catch {
    return false
  }
}

/** Persistent banner: only after a prior live connection dropped. */
export function shouldShowZoomDisconnectedBanner(input: {
  zoomEnabled: boolean
  onboardingCompleted: boolean
  zoomConnected: boolean
  doctorId: string | null | undefined
}): boolean {
  if (!input.zoomEnabled) return false
  if (!input.onboardingCompleted) return false
  if (input.zoomConnected) return false
  if (!input.doctorId) return false
  return hasRememberedZoomConnection(input.doctorId)
}

export function isZoomEnabled(email: string | null | undefined): boolean {
  const normalized = (email ?? "").trim().toLowerCase()
  if (!normalized) return false

  if (STAGING_ONLY_ZOOM_EMAILS.has(normalized)) {
    // Labs require the exact staging origin; the reviewer uses the staging
    // beta path. Neither account is enabled in production.
    if (getDeploymentEnvironment() === "production") return false
    if (STAGING_ZOOM_LAB_EMAILS.has(normalized)) {
      return isExactStagingOrigin()
    }
    return isBetaUserEnabled(email)
  }

  return isBetaUserEnabled(email)
}
