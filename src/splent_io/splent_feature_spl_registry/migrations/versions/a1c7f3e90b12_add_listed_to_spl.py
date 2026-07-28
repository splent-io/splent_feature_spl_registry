"""Add spl.listed

Whether a product line appears in the public index. It is also the flag that
decides what the publishing endpoint says about a line that is not yours: 403
while the line is listed, because admitting the name is taken tells the caller
nothing they cannot read in GET /api/v1/spls, and 404 once it is withdrawn,
because then it would.

Added as its own revision rather than folded into 67b0eb0c4e87. That revision
has already run on at least one database, and editing a migration that has run
leaves every such database silently short of a column while alembic reports
itself up to date.

Revision ID: a1c7f3e90b12
Revises: 67b0eb0c4e87
Create Date: 2026-07-28

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "a1c7f3e90b12"
down_revision = "67b0eb0c4e87"
branch_labels = None
depends_on = None


def upgrade():
    # Existing lines are public, which is what they already were before the
    # column existed. The server default backfills them in one statement.
    op.add_column(
        "spl",
        sa.Column("listed", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade():
    op.drop_column("spl", "listed")
