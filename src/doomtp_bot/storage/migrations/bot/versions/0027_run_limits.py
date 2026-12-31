"""The run limits a bot admin set (ADR-0043). No row until one is changed: the code's defaults apply.

Revision ID: 0027
Revises: 0026
"""

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE run_limits (
            id         boolean PRIMARY KEY DEFAULT true CHECK (id),
            commands   integer NOT NULL CHECK (commands >= 1),
            nesting    integer NOT NULL CHECK (nesting >= 1),
            updated_at bigint NOT NULL,
            updated_by text
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE run_limits")
