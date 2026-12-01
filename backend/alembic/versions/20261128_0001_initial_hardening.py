"""initial complete schema and hardening fields

Revision ID: 20261128_0001
Revises: None
"""
from alembic import op
import sqlalchemy as sa
from src.storage.models import Base

revision = "20261128_0001"
down_revision = None
branch_labels = None
depends_on = None

def upgrade() -> None:
    bind = op.get_bind()
    for table in Base.metadata.sorted_tables:
        table.create(bind, checkfirst=True)

    inspector = sa.inspect(bind)
    if "positions" in inspector.get_table_names():
        cols = {c["name"] for c in inspector.get_columns("positions")}
        if "initial_quantity" not in cols:
            op.add_column("positions", sa.Column("initial_quantity", sa.Integer(), nullable=True))
            op.execute("UPDATE positions SET initial_quantity = quantity WHERE initial_quantity IS NULL")
    if "engine_leases" in inspector.get_table_names():
        cols = {c["name"] for c in inspector.get_columns("engine_leases")}
        if "fencing_token" not in cols:
            op.add_column("engine_leases", sa.Column("fencing_token", sa.BigInteger(), nullable=False, server_default="1"))

def downgrade() -> None:
    # Intentionally non-destructive: downgrade does not delete trading records.
    pass
