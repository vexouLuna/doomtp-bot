"""Web sign-ins that outlive a restart (ADR-0046). Only the cookie's hash is kept, and no role: what the user
may do is worked out again when a session comes back.

Revision ID: 0028
Revises: 0027
"""

from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE web_sessions (
            token_hash text PRIMARY KEY,
            user_id    text NOT NULL,
            user_login text NOT NULL,
            vex_sid    text NOT NULL,
            created_at bigint NOT NULL
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE web_sessions")
