import os
import logging
import pickle
import json
import faiss
import numpy as np
from typing import List, Dict, Any, Tuple

logger = logging.getLogger(__name__)

class FAISSVectorStore:
    """
    Production wrapper around a local FAISS index, text chunks mapping, and metadata.
    """

    def __init__(self, collection_name: str, store_dir: str, dimension: int = 1024) -> None:
        self.collection_name = collection_name
        self.store_dir = os.path.join(store_dir, f"{collection_name}_index")
        self.dimension = dimension
        
        self.index_file = os.path.join(self.store_dir, "index.faiss")
        self.mapping_file = os.path.join(self.store_dir, "mapping.pkl")
        self.metadata_file = os.path.join(self.store_dir, "metadata.json")
        
        self.index = None
        self.chunks: List[Dict[str, Any]] = []
        self.version = "1.0.0"
        self.file_hashes: Dict[str, str] = {}
        self.last_updated = ""

    def load(self) -> bool:
        """Loads index, mappings, and metadata from disk. Returns True if successful."""
        if not (os.path.exists(self.index_file) and 
                os.path.exists(self.mapping_file) and 
                os.path.exists(self.metadata_file)):
            logger.info(f"Index files missing for collection '{self.collection_name}'. Need rebuild.")
            return False
            
        try:
            # 1. Load FAISS index
            self.index = faiss.read_index(self.index_file)
            
            # 2. Load text chunks mapping
            with open(self.mapping_file, "rb") as f:
                self.chunks = pickle.load(f)
                
            # 3. Load metadata
            with open(self.metadata_file, "r") as f:
                metadata = json.load(f)
                self.version = metadata.get("version", "1.0.0")
                self.file_hashes = metadata.get("file_hashes", {})
                self.last_updated = metadata.get("last_updated", "")
                
            logger.info(f"Successfully loaded index '{self.collection_name}' with {len(self.chunks)} chunks (v{self.version}).")
            return True
        except Exception as e:
            logger.error(f"Failed to load index files for '{self.collection_name}': {e}")
            return False

    def save(self) -> None:
        """Saves index, mappings, and metadata to disk."""
        os.makedirs(self.store_dir, exist_ok=True)
        try:
            # 1. Save FAISS index
            if self.index is not None:
                faiss.write_index(self.index, self.index_file)
            
            # 2. Save text chunks mapping
            with open(self.mapping_file, "wb") as f:
                pickle.dump(self.chunks, f)
                
            # 3. Save metadata
            metadata = {
                "collection": self.collection_name,
                "version": self.version,
                "file_hashes": self.file_hashes,
                "last_updated": self.last_updated,
                "chunk_count": len(self.chunks),
                "embedding_model": "BAAI/bge-m3",
                "chunking_strategy": "semantic",
                "source_files": list(self.file_hashes.keys()) if self.file_hashes else []
            }
            with open(self.metadata_file, "w") as f:
                json.dump(metadata, f, indent=2)
                
            logger.info(f"Successfully saved index '{self.collection_name}' to {self.store_dir}.")
        except Exception as e:
            logger.error(f"Failed to save index files for '{self.collection_name}': {e}")
            raise e

    def add_documents(self, chunks: List[Dict[str, Any]], embeddings: np.ndarray) -> None:
        """Adds a list of chunks and their corresponding embeddings to the index."""
        if len(chunks) == 0:
            return
            
        if self.index is None:
            # Initialize index flat inner product (cosine similarity since embeddings are normalized)
            self.index = faiss.IndexFlatIP(self.dimension)
            
        # Verify alignment
        if len(chunks) != len(embeddings):
            raise ValueError(f"Mismatch: {len(chunks)} chunks vs {len(embeddings)} embeddings.")
            
        self.index.add(embeddings)
        self.chunks.extend(chunks)

    def search(self, query_embedding: np.ndarray, top_k: int = 10) -> List[Tuple[Dict[str, Any], float]]:
        """
        Searches the index for similar query embedding.
        Returns list of tuples (chunk, score)
        """
        if self.index is None or len(self.chunks) == 0:
            return []
            
        # Reshape query embedding if single dimension
        if len(query_embedding.shape) == 1:
            query_embedding = query_embedding.reshape(1, -1)
            
        # Search index
        scores, indices = self.index.search(query_embedding, min(top_k, len(self.chunks)))
        
        results = []
        for score, idx in zip(scores[0], indices[0]):
            if idx == -1 or idx >= len(self.chunks):
                continue
            results.append((self.chunks[idx], float(score)))
            
        return results

    def clear(self) -> None:
        """Reset index and chunks list."""
        self.index = None
        self.chunks = []
        self.file_hashes = {}
        self.version = "1.0.0"

    def get_document_count(self) -> int:
        return len(self.chunks)
