"""Durable, PHI-free receipts so each onboarding email sends at most once."""

from __future__ import annotations

import sqlalchemy as sa
from activemodel import BaseModel
from activemodel.mixins import TimestampsMixin, TypeIDMixin
from activemodel.types import TypeIDType
from sqlmodel import Field

from .practice import Practice

ONBOARDING_EMAIL_KINDS = frozenset({"welcome", "nudge", "first_note"})


class OnboardingEmailReceipt(
    BaseModel,
    TimestampsMixin,
    TypeIDMixin("onboarding_email_receipt"),
    table=True,
):
    """One non-PHI row per practice and email kind."""

    __tablename__ = "onboarding_email_receipt"  # type: ignore[assignment]
    __table_args__ = (
        sa.UniqueConstraint(
            "practice_id",
            "kind",
            name="uq_onboarding_email_receipt_practice_kind",
        ),
        sa.CheckConstraint(
            "kind IN ('welcome', 'nudge', 'first_note')",
            name="ck_onboarding_email_receipt_kind",
        ),
    )

    practice_id: TypeIDType = Practice.foreign_key()
    kind: str = Field(max_length=32)
