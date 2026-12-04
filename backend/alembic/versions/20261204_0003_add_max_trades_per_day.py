"""add max_trades_per_day to settings_versions

Revision ID: 20261204_0003
Revises: 20261203_0002
"""
from alembic import op
import sqlalchemy as sa

revision = "20261204_0003"
down_revision = "20261203_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "settings_versions" in inspector.get_table_names():
        cols = {c["name"] for c in inspector.get_columns("settings_versions")}
        if "max_trades_per_day" not in cols:
            with op.batch_alter_table("settings_versions") as batch_op:
                batch_op.add_column(
                    sa.Column("max_trades_per_day", sa.Integer(), nullable=False, server_default="1")
                )


def downgrade() -> None:
    with op.batch_alter_table("settings_versions") as batch_op:
        batch_op.drop_column("max_trades_per_day")
