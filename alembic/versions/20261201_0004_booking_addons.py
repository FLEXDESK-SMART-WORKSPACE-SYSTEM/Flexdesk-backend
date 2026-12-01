from alembic import op
import sqlalchemy as sa


revision = "20261201_0004"
down_revision = "20261122_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "bookings" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("bookings")}
    if "lunch" not in columns:
        op.add_column(
            "bookings",
            sa.Column("lunch", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    if "snacks" not in columns:
        op.add_column(
            "bookings",
            sa.Column("snacks", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "bookings" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("bookings")}
    if "snacks" in columns:
        op.drop_column("bookings", "snacks")
    if "lunch" in columns:
        op.drop_column("bookings", "lunch")
