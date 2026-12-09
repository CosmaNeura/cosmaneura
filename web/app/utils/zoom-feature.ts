// Preserve the existing beta cohort. The two synthetic lab accounts are a
// Zoom-only staging addition; they do not receive unrelated beta features.
// Production opens Zoom for every account via isBetaUserEnabled's everyone-on
// latch, but staging-only accounts stay out of production (second-bot risk).
import { isBetaUserEnabled } from "./beta-access"
import { getDeploymentEnvironment } from "./deployment-environment"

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

/** Persistent banner: only after a prior live connection dropped on the server. */
export function shouldShowZoomDisconnectedBanner(input: {
  zoomEnabled: boolean
  onboardingCompleted: boolean
  zoomConnected: boolean
  // Optional so mixed web/API versions stay safe: missing field => no banner.
  zoomHadConnection?: boolean | null
}): boolean {
  if (!input.zoomEnabled) return false
  if (!input.onboardingCompleted) return false
  if (input.zoomConnected) return false
  return input.zoomHadConnection === true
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
