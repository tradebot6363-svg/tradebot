"""add trigger_window columns to orders

Revision ID: 20261208_0004
Revises: 20261204_0003
"""
from alembic import op
import sqlalchemy as sa

revision = "20261208_0004"
down_revision = "20261204_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "orders" in inspector.get_table_names():
        cols = {c["name"] for c in inspector.get_columns("orders")}
        with op.batch_alter_table("orders") as batch_op:
            if "trigger_window_start" not in cols:
                batch_op.add_column(sa.Column("trigger_window_start", sa.String(length=8), nullable=True))
            if "trigger_window_end" not in cols:
                batch_op.add_column(sa.Column("trigger_window_end", sa.String(length=8), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_column("trigger_window_end")
        batch_op.drop_column("trigger_window_start")
