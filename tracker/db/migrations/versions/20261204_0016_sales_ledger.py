"""sales ledger

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-04 00:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tracker.db.types import UTCDateTime

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sales",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("variant_id", sa.Integer(), nullable=True),
        sa.Column("comp_id", sa.Integer(), nullable=True),
        sa.Column("sold_at", UTCDateTime(), nullable=False),
        sa.Column("units", sa.Integer(), nullable=False),
        sa.Column("sale_cents", sa.Integer(), nullable=False),
        sa.Column("fees_cents", sa.Integer(), nullable=False),
        sa.Column("cost_cents", sa.Integer(), nullable=False),
        sa.Column("label_cents", sa.Integer(), nullable=False),
        sa.Column("estimate_net_cents", sa.Integer(), nullable=True),
        sa.Column("note", sa.String(length=300), nullable=True),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["variant_id"], ["variants.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["comp_id"], ["market_comps.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sales_variant_id", "sales", ["variant_id"])
    op.create_index("ix_sales_sold_at", "sales", ["sold_at"])


def downgrade() -> None:
    op.drop_index("ix_sales_sold_at", table_name="sales")
    op.drop_index("ix_sales_variant_id", table_name="sales")
    op.drop_table("sales")
