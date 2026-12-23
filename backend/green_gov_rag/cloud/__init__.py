"""Cloud abstraction layer for GreenGovRAG.

Provides cloud-agnostic interfaces for storage, secrets, and other cloud services.
"""

from __future__ import annotations

from green_gov_rag.cloud.storage import StorageBackend, create_storage_backend

__all__ = ["StorageBackend", "create_storage_backend"]
