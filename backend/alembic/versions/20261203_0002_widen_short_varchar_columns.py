"""widen determined_bias and positions.expiry columns for postgresql

Revision ID: 20261203_0002
Revises: 20261128_0001
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_0002"
down_revision = "20261128_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("market_open_prices") as batch_op:
        batch_op.alter_column(
            "determined_bias",
            existing_type=sa.String(length=16),
            type_=sa.String(length=32),
            existing_nullable=False,
        )
    with op.batch_alter_table("positions") as batch_op:
        batch_op.alter_column(
            "expiry",
            existing_type=sa.String(length=16),
            type_=sa.String(length=32),
            existing_nullable=True,
        )


def downgrade() -> None:
    pass
