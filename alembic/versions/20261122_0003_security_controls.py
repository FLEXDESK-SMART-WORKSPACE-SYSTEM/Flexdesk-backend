from alembic import op
import sqlalchemy as sa


revision = "20261122_0003"
down_revision = "20261007_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "auth_sessions" not in tables:
        op.create_table(
            "auth_sessions",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("refresh_token_hash", sa.String(length=64), nullable=False, unique=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
        )
    if "rate_limit_buckets" not in tables:
        op.create_table(
            "rate_limit_buckets",
            sa.Column("key", sa.String(length=64), primary_key=True),
            sa.Column("window_started_at", sa.DateTime(), nullable=False),
            sa.Column("request_count", sa.Integer(), nullable=False, server_default="1"),
        )
    if "admin_audit_logs" not in tables:
        op.create_table(
            "admin_audit_logs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "actor_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("action", sa.String(length=80), nullable=False),
            sa.Column("target_type", sa.String(length=40), nullable=False),
            sa.Column("target_id", sa.String(length=120), nullable=False),
            sa.Column("details", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )

    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    indexes = {
        table: {index["name"] for index in inspector.get_indexes(table)}
        for table in ("auth_sessions", "rate_limit_buckets", "admin_audit_logs", "login_history")
        if table in tables
    }
    for table, index_name, columns in (
        ("login_history", "ix_login_history_created_at", ["created_at"]),
        ("auth_sessions", "ix_auth_sessions_user_id", ["user_id"]),
        ("auth_sessions", "ix_auth_sessions_refresh_token_hash", ["refresh_token_hash"]),
        ("auth_sessions", "ix_auth_sessions_expires_at", ["expires_at"]),
        ("rate_limit_buckets", "ix_rate_limit_buckets_window_started_at", ["window_started_at"]),
        ("admin_audit_logs", "ix_admin_audit_logs_actor_id", ["actor_id"]),
        ("admin_audit_logs", "ix_admin_audit_logs_action", ["action"]),
        ("admin_audit_logs", "ix_admin_audit_logs_created_at", ["created_at"]),
    ):
        if table in indexes and index_name not in indexes[table]:
            op.create_index(index_name, table, columns)


def downgrade() -> None:
    op.drop_index("ix_admin_audit_logs_created_at", table_name="admin_audit_logs")
    op.drop_index("ix_admin_audit_logs_action", table_name="admin_audit_logs")
    op.drop_index("ix_admin_audit_logs_actor_id", table_name="admin_audit_logs")
    op.drop_table("admin_audit_logs")
    op.drop_index(
        "ix_rate_limit_buckets_window_started_at",
        table_name="rate_limit_buckets",
    )
    op.drop_table("rate_limit_buckets")
    op.drop_index("ix_auth_sessions_expires_at", table_name="auth_sessions")
    op.drop_index("ix_auth_sessions_refresh_token_hash", table_name="auth_sessions")
    op.drop_index("ix_auth_sessions_user_id", table_name="auth_sessions")
    op.drop_table("auth_sessions")
    inspector = sa.inspect(op.get_bind())
    if "login_history" in inspector.get_table_names():
        if "ix_login_history_created_at" in {
            index["name"] for index in inspector.get_indexes("login_history")
        }:
            op.drop_index("ix_login_history_created_at", table_name="login_history")
