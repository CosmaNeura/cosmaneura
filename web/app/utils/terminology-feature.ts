// The terminology setting (doctor/patient vs therapist/client vs
// counselor/client role labels) shares the beta gate (see beta-access.ts).
// Only the settings-page picker is gated — reading the label catalog is always
// safe because the stored value defaults to doctor/patient. Production
// everyone-on opens the picker for every account; staging keeps today's list.
import { isBetaUserEnabled } from "./beta-access"

export function isTerminologyEnabled(
  email: string | null | undefined,
): boolean {
  return isBetaUserEnabled(email)
}
