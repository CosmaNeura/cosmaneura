from app.utils.email_domain import (
    MCD_EMAIL_DOMAIN,
    email_matches_domain,
    extract_email_domain,
    is_mcd_email,
    is_public_email_domain,
)


def test_extract_and_match() -> None:
    assert extract_email_domain("Clinician-A@Example.Test") == "example.test"
    assert email_matches_domain("np@nashua.example.test", "example.test")
    assert not email_matches_domain("attacker@evil-example.test", "example.test")
    assert not email_matches_domain("doc@other.example", "example.test")
    assert is_mcd_email(f"clinician-a@{MCD_EMAIL_DOMAIN}")
    assert not is_mcd_email(None)
    assert not email_matches_domain("a@b.com", None)


def test_public_email_domain_matching_is_exact_and_normalized() -> None:
    assert is_public_email_domain(" Gmail.COM ")
    assert is_public_email_domain("@outlook.com")
    assert not is_public_email_domain("clinic.example.com")
    assert not is_public_email_domain("clinic.gmail.com")
    assert not is_public_email_domain(None)
