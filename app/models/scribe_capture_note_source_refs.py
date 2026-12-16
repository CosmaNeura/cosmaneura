"""Immutable validated prose source-ref payload for a saved Core capture draft."""

import sqlalchemy as sa
from activemodel import BaseModel
from activemodel.mixins import TimestampsMixin, TypeIDMixin
from activemodel.types import TypeIDType
from app.models.ai_visit_note import AIVisitNote
from app.models.scribe_capture_binding import ScribeCaptureBinding
from sqlmodel import Field


class ScribeCaptureNoteSourceRefs(
    BaseModel, TimestampsMixin, TypeIDMixin("scribe_note_source_refs"), table=True
):
    __table_args__ = (
        sa.UniqueConstraint("note_id", name="uq_scribe_note_source_refs_note"),
    )
    binding_id: TypeIDType = ScribeCaptureBinding.foreign_key()
    note_id: TypeIDType = AIVisitNote.foreign_key()
    payload: dict = Field(sa_type=sa.JSON, nullable=False)
