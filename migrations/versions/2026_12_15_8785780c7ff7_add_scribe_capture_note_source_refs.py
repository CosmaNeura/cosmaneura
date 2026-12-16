"""add_scribe_capture_note_source_refs

Revision ID: 8785780c7ff7
Revises: ccb83d9e0dbd
Create Date: 2026-12-15 23:30:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import activemodel


revision: str = "8785780c7ff7"
down_revision: Union[str, None] = "ccb83d9e0dbd"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "scribe_capture_note_source_refs",
        sa.Column(
            "id",
            activemodel.types.typeid.TypeIDType(prefix="scribe_note_source_refs"),
            nullable=False,
            comment="TypeID with prefix: scribe_note_source_refs",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=True,
        ),
        sa.Column(
            "binding_id",
            activemodel.types.typeid.TypeIDType(prefix="scribe_capture_binding"),
            nullable=False,
        ),
        sa.Column(
            "note_id",
            activemodel.types.typeid.TypeIDType(prefix="visit_note"),
            nullable=False,
        ),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["binding_id"],
            ["scribe_capture_binding.id"],
            name=op.f("scribe_capture_note_source_refs_binding_id_fkey"),
        ),
        sa.ForeignKeyConstraint(
            ["note_id"],
            ["ai_visit_note.id"],
            name=op.f("scribe_capture_note_source_refs_note_id_fkey"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("scribe_capture_note_source_refs_pkey")),
        sa.UniqueConstraint("note_id", name="uq_scribe_note_source_refs_note"),
    )
    op.execute(
        """CREATE FUNCTION reject_scribe_note_source_refs_change() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'scribe prose source refs are immutable';
        END $$"""
    )
    op.execute(
        """CREATE TRIGGER scribe_note_source_refs_immutable
        BEFORE UPDATE OR DELETE ON scribe_capture_note_source_refs
        FOR EACH ROW EXECUTE FUNCTION reject_scribe_note_source_refs_change()"""
    )


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(
        sa.text("SELECT count(*) FROM scribe_capture_note_source_refs")
    ).scalar_one()
    if count:
        raise RuntimeError(
            "Disable prose notes; retain validated source-ref history "
            f"(row_count={count})"
        )
    op.execute(
        "DROP TRIGGER IF EXISTS scribe_note_source_refs_immutable "
        "ON scribe_capture_note_source_refs"
    )
    op.execute("DROP FUNCTION IF EXISTS reject_scribe_note_source_refs_change()")
    op.drop_table("scribe_capture_note_source_refs")
