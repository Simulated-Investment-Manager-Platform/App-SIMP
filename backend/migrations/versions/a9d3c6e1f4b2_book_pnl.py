"""Book P&L: realised, unrealised and income per book per session (multi-book runs)

Revision ID: a9d3c6e1f4b2
Revises: f2b7c4d8e1a6
"""

import sqlalchemy as sa
from alembic import op

revision = "a9d3c6e1f4b2"
down_revision = "f2b7c4d8e1a6"
branch_labels = None
depends_on = None

USD = sa.Numeric(24, 6)


def upgrade() -> None:
    op.add_column("book_daily", sa.Column("realised_pnl_usd", USD))
    op.add_column("book_daily", sa.Column("unrealised_pnl_usd", USD))
    op.add_column("book_daily", sa.Column("income_usd", USD))


def downgrade() -> None:
    op.drop_column("book_daily", "income_usd")
    op.drop_column("book_daily", "unrealised_pnl_usd")
    op.drop_column("book_daily", "realised_pnl_usd")
