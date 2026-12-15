import type { PracticeStatus } from "~/lib/practice-api"

type BillingCopyFields = Pick<
  PracticeStatus,
  | "billing_enabled"
  | "subscription_status"
  | "trial_ends_at"
  | "role"
  | "checkout_required"
>

/**
 * Honest pause/setup copy for unentitled practices.
 * Distinguishes billing that never opened from a real lapsed trial or payment.
 * Checkout-required self-serve practices get trial-start wording instead of
 * "billing isn't open yet"; managed and existing practices keep today's copy.
 */
export class PausedAccessCopy {
  static isSetupPending(practice: BillingCopyFields): boolean {
    if (practice.subscription_status != null) return false
    return !practice.billing_enabled || practice.trial_ends_at == null
  }

  static onboardingMessage(practice: BillingCopyFields): string {
    const owner = practice.role === "owner"
    if (PausedAccessCopy.isSetupPending(practice)) {
      if (practice.checkout_required && practice.billing_enabled) {
        return owner
          ? "Your practice is on the Cosmaneura Inc BAA. Start your 14-day trial before clinical tools can open."
          : "Your practice setup is saved. Your practice owner needs to start the 14-day trial before clinical tools can open."
      }
      return owner
        ? "Your practice is on the Cosmaneura Inc BAA. Billing isn't open yet — we'll be in touch to finish setup before clinical tools can open."
        : "Your practice setup is saved. We'll be in touch to finish setup before clinical tools can open."
    }
    return owner
      ? "Your practice is on the Cosmaneura Inc BAA. Billing needs attention before clinical tools can open."
      : "Your practice setup is saved. Your practice owner needs to restore billing before clinical tools can open."
  }

  static panelHeadline(practice: BillingCopyFields): string {
    return PausedAccessCopy.isSetupPending(practice)
      ? "Clinical tools aren't open yet"
      : "Practice access is paused"
  }

  /** Never-started self-serve Checkout — not a lapsed or existing practice. */
  static isNeverStartedCheckout(practice: BillingCopyFields): boolean {
    return (
      practice.checkout_required &&
      practice.billing_enabled &&
      PausedAccessCopy.isSetupPending(practice)
    )
  }

  static panelBody(practice: BillingCopyFields): string {
    const owner = practice.role === "owner"
    if (PausedAccessCopy.isSetupPending(practice)) {
      if (PausedAccessCopy.isNeverStartedCheckout(practice)) {
        return owner
          ? "Start your 14-day trial to finish setup."
          : "Your practice owner needs to start the 14-day trial."
      }
      return owner
        ? "Billing isn't open yet. We'll be in touch to finish setup. Your existing records remain stored and unchanged."
        : "We'll be in touch to finish setup. Your practice owner will hear from us; your existing records remain stored and unchanged."
    }
    return owner
      ? "Billing needs attention before clinical tools can be reopened. Your existing records remain stored and unchanged."
      : "Please contact your practice owner about billing. Only the owner can restore practice access; your existing records remain stored and unchanged."
  }
}
