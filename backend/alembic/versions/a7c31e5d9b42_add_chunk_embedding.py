"""Add the embedding column to document_chunks.

Revision ID: a7c31e5d9b42
Revises: d7ed7ff5e711
Create Date: 2026-12-23

"""
from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector


# revision identifiers, used by Alembic.
revision = "a7c31e5d9b42"
down_revision = "d7ed7ff5e711"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.add_column(
        "document_chunks", sa.Column("embedding", Vector(3072), nullable=True)
    )


def downgrade() -> None:
    # The vector extension stays, because other objects may use it.
    op.drop_column("document_chunks", "embedding")
