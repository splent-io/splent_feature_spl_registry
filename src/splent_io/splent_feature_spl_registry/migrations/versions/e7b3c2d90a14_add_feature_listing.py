"""Add feature_listing

The feature repositories developers list in the marketplace with their splent
token, which the index builder reads next to its curated registry.toml.

Revision ID: e7b3c2d90a14
Revises: d5e2a7c91f40
Create Date: 2026-11-08

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "e7b3c2d90a14"
down_revision = "d5e2a7c91f40"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "feature_listing",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("repository", sa.String(length=255), nullable=False),
        sa.Column("listed_by_id", sa.Integer(), nullable=True),
        sa.Column("listed", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["listed_by_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_feature_listing_repository", "feature_listing", ["repository"], unique=True
    )
    op.create_index(
        "ix_feature_listing_listed_by_id", "feature_listing", ["listed_by_id"]
    )


def downgrade():
    op.drop_index("ix_feature_listing_listed_by_id", table_name="feature_listing")
    op.drop_index("ix_feature_listing_repository", table_name="feature_listing")
    op.drop_table("feature_listing")
