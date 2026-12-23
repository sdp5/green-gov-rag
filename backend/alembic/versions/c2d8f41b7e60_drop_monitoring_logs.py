"""Drop the monitoring_logs table, which nothing uses any more.

Revision ID: c2d8f41b7e60
Revises: a7c31e5d9b42
Create Date: 2026-12-23

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "c2d8f41b7e60"
down_revision = "a7c31e5d9b42"
branch_labels = None
depends_on = None

INDEXED = ("run_id", "source_config_id", "source_type", "status")


def upgrade() -> None:
    for column in INDEXED:
        op.drop_index(f"ix_monitoring_logs_{column}", table_name="monitoring_logs")
    op.drop_table("monitoring_logs")


def downgrade() -> None:
    op.create_table(
        "monitoring_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_type", sa.String(), nullable=False),
        sa.Column("source_config_id", sa.String(), nullable=True),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("documents_checked", sa.Integer(), nullable=False),
        sa.Column("documents_discovered", sa.Integer(), nullable=False),
        sa.Column("documents_updated", sa.Integer(), nullable=False),
        sa.Column("documents_unchanged", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error_message", sa.String(), nullable=True),
        sa.Column("details", sa.JSON(), nullable=True),
    )
    for column in INDEXED:
        op.create_index(f"ix_monitoring_logs_{column}", "monitoring_logs", [column])
