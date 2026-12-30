"""`channels.tier` says only what the broadcaster granted: basic, elevated or full (ADR-0007).

The probe rewrites a joined channel's tier when the bot starts; this also reaches the ones it left.

Revision ID: 0025
Revises: 0024
"""

from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None
data_only = True

CHANGES = """capabilities LIKE '%"broadcast"%' OR capabilities LIKE '%"raids"%'"""
READS = """capabilities LIKE '%"redemptions"%' OR capabilities LIKE '%"subs"%' OR capabilities LIKE '%"bits"%'"""
MODDED = """capabilities LIKE '%"moderate"%' OR capabilities LIKE '%"followers"%'"""


def upgrade() -> None:
    op.execute(
        f"UPDATE channels SET tier = CASE WHEN {CHANGES} THEN 'full' WHEN {READS} THEN 'elevated' ELSE 'basic' END"
    )


def downgrade() -> None:
    op.execute(
        f"UPDATE channels SET tier = CASE WHEN {CHANGES} OR {READS} THEN 'full'"
        f" WHEN {MODDED} THEN 'moderator' ELSE 'basic' END"
    )
