"""fill models: child-order fill estimates and order-level fill TCA columns

Revision ID: e4f1a9c3b7d2
Revises: d7a1e5b2c9f0
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "e4f1a9c3b7d2"
down_revision = "d7a1e5b2c9f0"
branch_labels = None
depends_on = None

QTY = sa.Numeric(20, 4)
TCA_COLUMNS = [
    ("fill_model", sa.String(32)),
    ("passive_posted_qty", QTY),
    ("passive_filled_qty", QTY),
    ("passive_fill_rate", sa.Float()),
    ("pred_fill_rate", sa.Float()),
    ("cleanup_qty", QTY),
    ("nonfill_cost_bps", sa.Float()),
    ("spread_capture_bps", sa.Float()),
    ("passive_markout_60s", sa.Float()),
]


def upgrade() -> None:
    op.add_column("child_order", sa.Column("fill_estimate", sa.JSON().with_variant(JSONB(), "postgresql")))
    for name, typ in TCA_COLUMNS:
        op.add_column("tca_order", sa.Column(name, typ))


def downgrade() -> None:
    for name, _ in reversed(TCA_COLUMNS):
        op.drop_column("tca_order", name)
    op.drop_column("child_order", "fill_estimate")
