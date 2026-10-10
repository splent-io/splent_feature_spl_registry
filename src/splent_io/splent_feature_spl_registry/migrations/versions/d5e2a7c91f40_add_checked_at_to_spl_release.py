"""Add checked_at to spl_release

When the registry last asked UVLHub whether an undetermined release minted a
DOI. A publication now runs in the background and its publisher polls for the
outcome, so the question is asked on their behalf, and this is what keeps it
to once a minute however often they poll.

Nullable and not backfilled: NULL reads as "never asked", which is true of
every row that predates it.

Revision ID: d5e2a7c91f40
Revises: c4d81a5f2e30
Create Date: 2026-10-10

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "d5e2a7c91f40"
down_revision = "c4d81a5f2e30"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("spl_release", sa.Column("checked_at", sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column("spl_release", "checked_at")
