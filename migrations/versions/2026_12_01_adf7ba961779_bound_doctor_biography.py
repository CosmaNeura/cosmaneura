"""bound_doctor_biography

doctor.biography is copied into every intake and visit-note model prompt, so
the column is capped at 4000 characters. Any longer stored value is trimmed to
its first 4000 characters so the type change cannot fail on existing rows.

Revision ID: adf7ba961779
Revises: 5708b4399768
Create Date: 2026-12-01 14:45:00.000000
"""

from typing import Sequence, Union

import sqlmodel
from alembic import op

revision: str = "adf7ba961779"
down_revision: Union[str, None] = "5708b4399768"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MAX_BIOGRAPHY_LENGTH = 4000


def upgrade() -> None:
    op.alter_column(
        "doctor",
        "biography",
        existing_type=sqlmodel.sql.sqltypes.AutoString(),
        type_=sqlmodel.sql.sqltypes.AutoString(length=MAX_BIOGRAPHY_LENGTH),
        existing_nullable=True,
        postgresql_using=f"left(biography, {MAX_BIOGRAPHY_LENGTH})",
    )


def downgrade() -> None:
    op.alter_column(
        "doctor",
        "biography",
        existing_type=sqlmodel.sql.sqltypes.AutoString(length=MAX_BIOGRAPHY_LENGTH),
        type_=sqlmodel.sql.sqltypes.AutoString(),
        existing_nullable=True,
    )
