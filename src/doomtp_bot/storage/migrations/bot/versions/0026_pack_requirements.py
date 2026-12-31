"""Pack requirements (ADR-0042): the other packs and commands a pack's own commands and triggers may call.

A row names a pack (every public command in it), one command, or one command as it is reached through a
pack, which keeps that pack's helpers in its reach.

Revision ID: 0026
Revises: 0025
"""

from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE custom_command_pack_requirements (
            pack_id             text NOT NULL REFERENCES custom_command_packs(id) ON DELETE CASCADE,
            requires_pack_id    text REFERENCES custom_command_packs(id) ON DELETE CASCADE,
            requires_command_id text REFERENCES custom_commands(id) ON DELETE CASCADE,
            added_at            bigint NOT NULL,
            CHECK (requires_pack_id IS NOT NULL OR requires_command_id IS NOT NULL),
            UNIQUE NULLS NOT DISTINCT (pack_id, requires_pack_id, requires_command_id)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE custom_command_pack_requirements")
