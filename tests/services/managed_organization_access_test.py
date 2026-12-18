"""Managed-org discovery: Clerk test identities on RFC 2606 domains.

Synthetic placeholder addresses only — built from parts in each test.
"""

from types import SimpleNamespace
from typing import cast

from app.services import managed_organization_access as managed
from app.utils.email_domain import FIAT_EMAIL_DOMAIN, MCD_EMAIL_DOMAIN

from app.models.doctor import Doctor

# Parts for synthetic identities — never a real-looking personal address.
_SYNTH_LOCAL = "synth-mailbox"
_CLERK_TEST_MARKER = "+clerk_test"
_RFC2606_EXAMPLE = "example.com"
_CONFIGURED_MANAGED = frozenset({MCD_EMAIL_DOMAIN, FIAT_EMAIL_DOMAIN, _RFC2606_EXAMPLE})


def _synth_email(*, local: str, domain: str) -> str:
    return f"{local}@{domain}"


def _doctor(*, email: str | None) -> Doctor:
    """Minimal Doctor stand-in: discovery only reads `.email`."""

    return cast(Doctor, SimpleNamespace(email=email))


def test_clerk_test_identity_on_example_com_is_not_walled(monkeypatch):
    """(1) Synthetic +clerk_test on example.com must not inherit managed routing."""

    monkeypatch.setattr(
        managed, "_configured_managed_domains", lambda: set(_CONFIGURED_MANAGED)
    )
    email = _synth_email(
        local=f"{_SYNTH_LOCAL}{_CLERK_TEST_MARKER}",
        domain=_RFC2606_EXAMPLE,
    )

    assert managed.managed_organization_discovery_domain(email) is None
    doctor = _doctor(email=email)
    assert managed.uses_managed_organization_path(doctor) is False
    assert (
        managed.uses_managed_organization_path(doctor, verified_primary_email=email)
        is False
    )


def test_configured_managed_domain_still_matches(monkeypatch):
    """(2) Existing configured managed domains still discover and route as managed."""

    monkeypatch.setattr(
        managed, "_configured_managed_domains", lambda: set(_CONFIGURED_MANAGED)
    )
    email = _synth_email(local=_SYNTH_LOCAL, domain=MCD_EMAIL_DOMAIN)

    assert managed.managed_organization_discovery_domain(email) == MCD_EMAIL_DOMAIN
    doctor = _doctor(email=email)
    assert managed.uses_managed_organization_path(doctor) is True


def test_normal_non_test_identity_on_managed_domain_unchanged(monkeypatch):
    """(3) A normal non-test identity on a managed domain keeps today's wall."""

    monkeypatch.setattr(
        managed, "_configured_managed_domains", lambda: set(_CONFIGURED_MANAGED)
    )
    email = _synth_email(local=_SYNTH_LOCAL, domain=FIAT_EMAIL_DOMAIN)

    assert managed.managed_organization_discovery_domain(email) == FIAT_EMAIL_DOMAIN
    doctor = _doctor(email=email)
    assert managed.uses_managed_organization_path(doctor) is True
    assert (
        managed.uses_managed_organization_path(
            _doctor(email=None), verified_primary_email=email
        )
        is True
    )


def test_non_test_identity_on_reserved_example_domain_still_matches(monkeypatch):
    """No tightening: if example.com is reserved, non-test identities still match."""

    monkeypatch.setattr(
        managed, "_configured_managed_domains", lambda: set(_CONFIGURED_MANAGED)
    )
    email = _synth_email(local=_SYNTH_LOCAL, domain=_RFC2606_EXAMPLE)

    assert managed.managed_organization_discovery_domain(email) == _RFC2606_EXAMPLE
    assert managed.uses_managed_organization_path(_doctor(email=email)) is True


def test_clerk_test_on_real_managed_domain_still_walled(monkeypatch):
    """Only the RFC 2606 test-domain case is loosened — not real managed domains."""

    monkeypatch.setattr(
        managed, "_configured_managed_domains", lambda: set(_CONFIGURED_MANAGED)
    )
    email = _synth_email(
        local=f"{_SYNTH_LOCAL}{_CLERK_TEST_MARKER}",
        domain=MCD_EMAIL_DOMAIN,
    )

    assert managed.managed_organization_discovery_domain(email) == MCD_EMAIL_DOMAIN
    assert managed.uses_managed_organization_path(_doctor(email=email)) is True
