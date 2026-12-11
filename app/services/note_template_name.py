"""Bounds shared by every route and job that stores a note template name."""

import unicodedata
from typing import Annotated, Any

from pydantic import AfterValidator, Field

from sqlalchemy import func

NOTE_TEMPLATE_NAME_MAX_LENGTH = 160


def has_control_characters(value: str) -> bool:
    return any(unicodedata.category(character) == "Cc" for character in value)


def is_valid_note_template_name(value: str) -> bool:
    return len(value) <= NOTE_TEMPLATE_NAME_MAX_LENGTH and not has_control_characters(
        value
    )


def reject_control_characters(value: str) -> str:
    if has_control_characters(value):
        raise ValueError("Template names cannot contain control characters")
    return value


NoteTemplateName = Annotated[
    str,
    Field(max_length=NOTE_TEMPLATE_NAME_MAX_LENGTH),
    AfterValidator(reject_control_characters),
]


def note_template_name_within_limit(column: Any) -> Any:
    """SQL predicate so rows stored before the limit are never loaded."""

    return func.char_length(column) <= NOTE_TEMPLATE_NAME_MAX_LENGTH
