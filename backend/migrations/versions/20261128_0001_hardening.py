"""production hardening fields and identity constraints

Revision ID: 20261128_0001
Revises: None
"""
from alembic import op
import sqlalchemy as sa

revision = "20261128_0001"
down_revision = None
branch_labels = None
depends_on = None

def upgrade() -> None:
    bind = op.get_bind()
    from src.storage.models import Base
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
    if "fills" in inspector.get_table_names():
        cols = {c["name"] for c in inspector.get_columns("fills")}
        for name, typ in [
            ("broker_name", sa.String(length=24)),
            ("account_key", sa.String(length=96)),
            ("side", sa.String(length=8)),
            ("product_type", sa.String(length=16)),
            ("actual_charges", sa.Numeric(10, 2)),
            ("charge_source", sa.String(length=24)),
        ]:
            if name not in cols:
                op.add_column("fills", sa.Column(name, typ, nullable=True))
        if "charge_source" not in cols:
            op.execute("UPDATE fills SET charge_source = 'PROVISIONAL' WHERE charge_source IS NULL")

    inspector = sa.inspect(bind)
    if "broker_events" in inspector.get_table_names():
        names = {c["name"] for c in inspector.get_indexes("broker_events")}
        if "uq_broker_event_identity" not in names:
            op.create_unique_constraint("uq_broker_event_identity", "broker_events",
                                        ["broker_name", "account_key", "event_id"])

def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "broker_events" in inspector.get_table_names():
        op.drop_constraint("uq_broker_event_identity", "broker_events", type_="unique")
