"""PostgreSQL (pgvector) vector store implementation."""

from __future__ import annotations

import logging
from typing import Any

from langchain.docstore.document import Document
from sqlalchemy import and_, ColumnElement, cast, false, func, literal, or_, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Session, col, select

from green_gov_rag.models.base import engine
from green_gov_rag.models.chunk import EMBEDDING_DIMENSIONS, Chunk
from green_gov_rag.rag.vector_store_interface import VectorStoreInterface

logger = logging.getLogger(__name__)


class PgVectorStore(VectorStoreInterface):
    """Vector store that keeps embeddings on the document_chunks rows.

    Needs no server besides the application's own database. Indexing a chunk
    sets its embedding and removing it from the index clears it, so the chunk
    text is stored once and can't get out of step with the database.

    Searches compare the query with every embedding that passes the filters.
    That is exact, and takes about 0.2 seconds for 33,000 chunks on one CPU.
    """

    def add_documents(self, docs: list[Document]) -> None:
        """Index documents whose chunks are already in the database."""
        self.add_chunks(
            [{"content": doc.page_content, "metadata": doc.metadata} for doc in docs]
        )

    def build_store(
        self, chunks: list[dict], batch_size: int = 100, recreate: bool = False
    ) -> None:
        """Embed chunks and save the vectors on their database rows.

        Args:
            chunks: Chunks that `db load-chunks` has already loaded
            batch_size: Number of chunks to embed per batch
            recreate: Clear every other embedding first

        Raises:
            ValueError: If a chunk isn't in the database, or the embedding model
                doesn't fit the database column
        """
        row_ids = self._find_rows(chunks)

        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            vectors = self.embeddings.embed_documents([c["content"] for c in batch])
            if len(vectors[0]) != EMBEDDING_DIMENSIONS:
                raise ValueError(
                    f"The embedding model gives {len(vectors[0])} dimensions, but "
                    f"the database column holds {EMBEDDING_DIMENSIONS}. Use a "
                    f"matching EMBEDDING_MODEL, such as text-embedding-3-large."
                )
            with Session(engine) as session:
                # Only once embedding works, so bad settings can't empty the index
                if recreate and start == 0:
                    self._clear(session, col(Chunk.embedding).is_not(None))
                session.execute(
                    update(Chunk),
                    [
                        {"id": row_id, "embedding": vector}
                        for row_id, vector in zip(
                            row_ids[start : start + batch_size], vectors, strict=True
                        )
                    ],
                )
                session.commit()
            logger.info("Embedded %d/%d chunks", start + len(batch), len(chunks))

    def add_chunks(self, chunks: list[dict]) -> None:
        """Index more chunks."""
        self.build_store(chunks)

    def _find_rows(self, chunks: list[dict]) -> list[int | None]:
        """Return the database row ID of each chunk."""
        keys = [
            (meta.get("file_id"), meta.get("chunk_id", meta.get("chunk_index")))
            for meta in (chunk.get("metadata", {}) for chunk in chunks)
        ]
        with Session(engine) as session:
            rows = session.exec(
                select(Chunk.file_id, Chunk.chunk_index, Chunk.id).where(
                    col(Chunk.file_id).in_({file_id for file_id, _ in keys})
                )
            ).all()
        found = {(file_id, index): row_id for file_id, index, row_id in rows}
        missing = sum(key not in found for key in keys)
        if missing:
            raise ValueError(
                f"{missing} of {len(chunks)} chunks are not in the database. "
                "Run 'greengovrag-cli db load-chunks' first."
            )
        return [found[key] for key in keys]

    def similarity_search(
        self,
        query: str,
        k: int = 4,
        metadata_filters: dict | None = None,
    ) -> list[Document]:
        """Return the chunks closest to a query, best first."""
        vector = self.embeddings.embed_query(query)
        with Session(engine) as session:
            rows = session.exec(
                select(Chunk.text, Chunk.metadata_)
                .where(
                    col(Chunk.embedding).is_not(None),
                    *self._conditions(metadata_filters or {}),
                )
                .order_by(col(Chunk.embedding).cosine_distance(vector))  # type: ignore[attr-defined]
                .limit(k)
            ).all()
        return [
            Document(page_content=text, metadata=metadata or {})
            for text, metadata in rows
        ]

    @staticmethod
    def _conditions(metadata_filters: dict) -> list[ColumnElement[bool]]:
        """Translate metadata filters to SQL, with the same meaning as in Qdrant.

        Every filter must match. A list matches if any of its values does, and a
        value matches a metadata list that contains it. Dots reach into nested
        metadata. "any_of" is a list of filters of which at least one must match.
        """
        metadata: Any = cast(col(Chunk.metadata_), JSONB)
        conditions = []
        for key, value in metadata_filters.items():
            if key == "any_of":
                options = (and_(*PgVectorStore._conditions(option)) for option in value)
                conditions.append(or_(false(), *options))
                continue
            path = "spatial_metadata.lga_names" if key == "lga_names" else key
            field = metadata[tuple(path.split("."))]
            values = value if isinstance(value, list) else [value]
            conditions.append(
                or_(false(), *(field.contains(literal(v, JSONB)) for v in values))
            )
        return conditions

    @staticmethod
    def _clear(session: Session, *conditions: ColumnElement[bool]) -> int:
        """Remove matching chunks from the index, keeping their text."""
        result: Any = session.execute(
            update(Chunk)
            .where(col(Chunk.embedding).is_not(None), *conditions)
            .values(embedding=None)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount

    def delete_by_id(self, ids: list[str]) -> None:
        """Remove chunks from the index by database row ID."""
        with Session(engine) as session:
            self._clear(session, col(Chunk.id).in_([int(i) for i in ids]))
            session.commit()

    def delete_by_metadata(self, metadata_filters: dict) -> int:
        """Remove matching chunks from the index and return how many there were."""
        with Session(engine) as session:
            count = self._clear(session, *self._conditions(metadata_filters))
            session.commit()
        return count

    def list_metadata(self) -> list[dict]:
        """List the metadata of every indexed chunk."""
        with Session(engine) as session:
            rows = session.exec(
                select(Chunk.metadata_).where(col(Chunk.embedding).is_not(None))
            ).all()
        return [dict(metadata or {}) for metadata in rows]

    def get_store_info(self) -> dict:
        """Return the size and capabilities of the index."""
        with Session(engine) as session:
            count = session.exec(select(func.count(col(Chunk.embedding)))).one()
        return {
            "backend": "pgvector",
            "status": "active",
            "document_count": count,
            "vector_size": EMBEDDING_DIMENSIONS,
            "supports_metadata_listing": True,
            "supports_deletion": True,
            "supports_updates": True,
        }

    def persist(self, path: str | None = None) -> None:
        """Do nothing, because the database persists every change."""

    def load(self, path: str) -> None:
        """Do nothing, because the database is always available."""
