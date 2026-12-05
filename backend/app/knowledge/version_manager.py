import os
import json
import logging
from datetime import datetime, timezone
from typing import Dict, Any

logger = logging.getLogger(__name__)

class VersionManager:
    """
    Manages versioning and incremental indexing metadata for each knowledge collection.
    """

    @staticmethod
    def get_metadata_path(collection_name: str, store_dir: str) -> str:
        return os.path.join(store_dir, f"{collection_name}_index", "metadata.json")

    @staticmethod
    def read_metadata(collection_name: str, store_dir: str) -> Dict[str, Any]:
        path = VersionManager.get_metadata_path(collection_name, store_dir)
        if os.path.exists(path):
            try:
                with open(path, "r") as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"Error reading index metadata for '{collection_name}': {e}")
        return {}

    @staticmethod
    def update_metadata(
        collection_name: str,
        store_dir: str,
        file_hashes: Dict[str, str],
        current_version: str = "1.0.0",
        increment_version: bool = False
    ) -> Dict[str, Any]:
        """
        Generates or increments index metadata.
        """
        existing = VersionManager.read_metadata(collection_name, store_dir)
        
        # Determine new version
        new_version = current_version
        if existing and increment_version:
            try:
                parts = existing.get("version", "1.0.0").split(".")
                parts[-1] = str(int(parts[-1]) + 1)
                new_version = ".".join(parts)
            except Exception:
                new_version = "1.0.1"

        metadata = {
            "collection": collection_name,
            "version": new_version,
            "file_hashes": file_hashes,
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "chunk_count": len(existing.get("chunks", [])) or existing.get("chunk_count", 0),
            "embedding_model": "BAAI/bge-m3",
            "chunking_strategy": "semantic",
            "source_files": list(file_hashes.keys()) if file_hashes else []
        }
        
        # Save is usually managed by VectorStore.save(), which updates metadata.json
        return metadata
