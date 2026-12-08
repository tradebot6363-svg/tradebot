"""Persist the simulated broker independently of the strategy ledger."""
from alembic import op
import sqlalchemy as sa

revision = "20261208_0005"
down_revision = "20261208_0004"
branch_labels = None
depends_on = None

def upgrade():
    if "paper_broker_state" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table("paper_broker_state", sa.Column("account_key", sa.String(128), primary_key=True),
                        sa.Column("snapshot", sa.Text(), nullable=False))

def downgrade():
    raise RuntimeError("Paper broker state must not be deleted by a migration downgrade")
