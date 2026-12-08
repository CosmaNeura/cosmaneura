import { describe, expect, it } from "vitest"

import {
  MCD_EMAIL_DOMAIN,
  emailMatchesDomain,
  extractEmailDomain,
  isMcdEmail,
  isPublicEmailDomain,
} from "./email-domain"

describe("email domain matching", () => {
  it("extracts a normalized domain", () => {
    expect(extractEmailDomain("Clinician-A@Example.Test")).toBe("example.test")
  })

  it("allows exact domain and subdomains, not lookalikes", () => {
    expect(emailMatchesDomain("np@nashua.example.test", "example.test")).toBe(
      true,
    )
    expect(
      emailMatchesDomain("attacker@evil-example.test", "example.test"),
    ).toBe(false)
    expect(emailMatchesDomain("doc@other.example", "example.test")).toBe(false)
  })

  it("identifies MCD inboxes", () => {
    expect(isMcdEmail(`clinician-a@${MCD_EMAIL_DOMAIN}`)).toBe(true)
    expect(isMcdEmail(null)).toBe(false)
    expect(emailMatchesDomain("a@b.com", null)).toBe(false)
  })

  it("identifies shared consumer domains without blocking custom domains", () => {
    expect(isPublicEmailDomain(" Gmail.COM ")).toBe(true)
    expect(isPublicEmailDomain("@outlook.com")).toBe(true)
    expect(isPublicEmailDomain("clinic.example.com")).toBe(false)
    expect(isPublicEmailDomain("clinic.gmail.com")).toBe(false)
  })
})
