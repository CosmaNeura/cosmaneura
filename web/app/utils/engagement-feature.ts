// The engagement-role ("personality") badge on the note detail page shares the
// beta gate with Zoom (see beta-access.ts). In production the everyone-on latch
// opens it for every account; staging keeps today's allowlist.
import { isBetaUserEnabled } from "./beta-access"

export function isEngagementEnabled(email: string | null | undefined): boolean {
  return isBetaUserEnabled(email)
}
