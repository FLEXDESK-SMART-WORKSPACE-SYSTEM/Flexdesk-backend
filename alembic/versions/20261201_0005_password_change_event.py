from alembic import op
import sqlalchemy as sa


revision = "20261201_0005"
down_revision = "20261201_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "ALTER TYPE flexdesk_login_event ADD VALUE IF NOT EXISTS 'password_change'"
        )


def downgrade() -> None:
    # PostgreSQL enum values cannot be removed safely without rebuilding the type.
    pass
