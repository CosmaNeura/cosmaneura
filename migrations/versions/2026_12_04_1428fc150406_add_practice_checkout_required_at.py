"""add_practice_checkout_required_at

Expand-only: nullable practice.checkout_required_at with no backfill.
Existing practices remain NULL and keep today's access.

Revision ID: 1428fc150406
Revises: 5708b4399768
Create Date: 2026-12-04 17:15:03.794177
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "1428fc150406"
down_revision: Union[str, None] = "5708b4399768"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "practice",
        sa.Column(
            "checkout_required_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment=(
                "Set only at create_practice when public onboarding is "
                "configured; NULL means never offered Checkout while entitled"
            ),
        ),
    )


def downgrade() -> None:
    op.drop_column("practice", "checkout_required_at")
