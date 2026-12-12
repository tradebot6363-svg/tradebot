"""Persist the fixed underlying reference and direction locks for each window start."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_0006"
down_revision = "20261208_0005"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("trading_window_state"):
        op.create_table("trading_window_state",
                        sa.Column("trading_date", sa.String(10), primary_key=True),
                        sa.Column("exchange", sa.String(16), primary_key=True),
                        sa.Column("underlying", sa.String(64), primary_key=True),
                        sa.Column("window_start", sa.String(8), primary_key=True),
                        sa.Column("reference", sa.Numeric(20, 8), nullable=False),
                        sa.Column("ce_aborted", sa.Boolean(), nullable=False),
                        sa.Column("pe_aborted", sa.Boolean(), nullable=False))


def downgrade():
    raise RuntimeError("Window references must survive rollback")

