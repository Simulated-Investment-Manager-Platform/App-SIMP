"""PM books: book and alpha half-life on PM orders; daily book rows with the paper portfolio

Revision ID: f2b7c4d8e1a6
Revises: e4f1a9c3b7d2
"""

import sqlalchemy as sa
from alembic import op

revision = "f2b7c4d8e1a6"
down_revision = "e4f1a9c3b7d2"
branch_labels = None
depends_on = None

USD = sa.Numeric(24, 6)


def upgrade() -> None:
    op.add_column("pm_order", sa.Column("book_id", sa.String(24)))
    op.add_column("pm_order", sa.Column("alpha_half_life_days", sa.Float()))
    op.create_table(
        "book_daily",
        sa.Column("run_id", sa.String(26), sa.ForeignKey("run.run_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("book_id", sa.String(24), primary_key=True),
        sa.Column("date", sa.Date(), primary_key=True),
        sa.Column("nav", USD, nullable=False),
        sa.Column("flow_usd", USD),
        sa.Column("book_return", sa.Float()),
        sa.Column("paper_nav", USD),
        sa.Column("paper_return", sa.Float()),
        sa.Column("cash", USD),
        sa.Column("long_value", USD),
        sa.Column("short_value", USD),
        sa.Column("fees_usd", USD),
        sa.Column("borrow_usd", USD),
        sa.Column("trading_cost_usd", USD),
        sa.Column("turnover_usd", USD),
    )


def downgrade() -> None:
    op.drop_table("book_daily")
    op.drop_column("pm_order", "alpha_half_life_days")
    op.drop_column("pm_order", "book_id")
