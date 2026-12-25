"""`streams`: when each stream started and ended, for the log's `stream` entries (ADR-0041). `seen_at` moves
every minute while the stream is live, so one that ends while the bot is down still gets an end.

Revision ID: 0011
Revises: 0010
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE streams ("
        " channel_id text NOT NULL,"
        " started_at bigint NOT NULL,"
        " seen_at bigint NOT NULL,"
        " ended_at bigint,"
        " PRIMARY KEY (channel_id, started_at)"
        ")"
    )


def downgrade() -> None:
    op.execute("DROP TABLE streams")
