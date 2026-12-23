"""Store chunk embeddings at half precision, which halves their size.

Search quality is practically the same, and it keeps the vectors small enough
for a free 1 GB database. Needs pgvector 0.7 or later.

Revision ID: e4b19c6a3d82
Revises: c2d8f41b7e60
Create Date: 2026-12-23

"""
from alembic import op
from pgvector.sqlalchemy import HALFVEC, Vector


# revision identifiers, used by Alembic.
revision = "e4b19c6a3d82"
down_revision = "c2d8f41b7e60"
branch_labels = None
depends_on = None


def _change_type(old, new, cast: str) -> None:
    with op.batch_alter_table("document_chunks") as batch:
        batch.alter_column(
            "embedding",
            existing_type=old,
            type_=new,
            existing_nullable=True,
            postgresql_using=f"embedding::{cast}",
        )


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        # Databases that created the extension long ago may be on an old version
        op.execute("ALTER EXTENSION vector UPDATE")
    _change_type(Vector(3072), HALFVEC(3072), "halfvec(3072)")


def downgrade() -> None:
    _change_type(HALFVEC(3072), Vector(3072), "vector(3072)")
