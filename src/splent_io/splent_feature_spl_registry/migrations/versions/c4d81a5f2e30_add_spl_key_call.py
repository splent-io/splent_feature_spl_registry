"""Add spl_key_call

The ledger of what has been spent of the marketplace's single UVLHub key. One
row per invocation, written immediately before the call and never updated.

It exists because the quotas were counting the wrong table. They counted
spl_release rows, and a model UVLHub refuses is RE-ARMED in place when it is
sent again rather than inserted a second time, so one row stood for any number
of calls and every ceiling stayed frozen at 1. A developer whose model was
refused could retry against the shared key without limit.

No foreign keys, on purpose. This is an audit record of what was spent and it
has to outlive the line or the release it describes, rather than be deleted
along with them.

Nothing backfills the existing releases into it. A backfill would be a guess
about how many calls each row cost, the rows that predate this are outside
every rolling window anyway, and inventing spend that never happened would
refuse publications that should be allowed.

Revision ID: c4d81a5f2e30
Revises: a1c7f3e90b12
Create Date: 2026-07-28

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "c4d81a5f2e30"
down_revision = "a1c7f3e90b12"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "spl_key_call",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("spl_id", sa.Integer(), nullable=False),
        sa.Column("release_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_spl_key_call_spl_id", "spl_key_call", ["spl_id"])
    op.create_index("ix_spl_key_call_user_id", "spl_key_call", ["user_id"])
    # Every quota is a count over a rolling window, so this is the index they
    # all run through.
    op.create_index("ix_spl_key_call_created_at", "spl_key_call", ["created_at"])


def downgrade():
    op.drop_index("ix_spl_key_call_created_at", table_name="spl_key_call")
    op.drop_index("ix_spl_key_call_user_id", table_name="spl_key_call")
    op.drop_index("ix_spl_key_call_spl_id", table_name="spl_key_call")
    op.drop_table("spl_key_call")
