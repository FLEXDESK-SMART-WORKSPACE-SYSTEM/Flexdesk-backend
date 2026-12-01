from alembic import op
import sqlalchemy as sa


revision = "20261201_0006"
down_revision = "20261201_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_feedback" not in inspector.get_table_names():
        op.create_table(
            "user_feedback",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("satisfaction_rating", sa.Integer(), nullable=False),
            sa.Column("ease_rating", sa.Integer(), nullable=False),
            sa.Column("task_completion", sa.String(length=16), nullable=False),
            sa.Column("consent_version", sa.String(length=32), nullable=False),
            sa.Column("submitted_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        inspector = sa.inspect(bind)

    indexes = {index["name"] for index in inspector.get_indexes("user_feedback")}
    if "ix_user_feedback_user_id" not in indexes:
        op.create_index(
            "ix_user_feedback_user_id",
            "user_feedback",
            ["user_id"],
            unique=True,
        )
    if "ix_user_feedback_submitted_at" not in indexes:
        op.create_index(
            "ix_user_feedback_submitted_at",
            "user_feedback",
            ["submitted_at"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    if "user_feedback" in sa.inspect(bind).get_table_names():
        op.drop_table("user_feedback")
