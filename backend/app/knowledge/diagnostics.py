import os
import logging
from typing import Dict, Any, List
from datetime import datetime, timezone
from app.knowledge.version_manager import VersionManager

logger = logging.getLogger(__name__)

class KMSDiagnostics:
    """
    Diagnostics provider for index stats, size, versions, and system health.
    """

    @staticmethod
    def run_health_check(store_dir: str, registry: Dict[str, Any]) -> Dict[str, Any]:
        """
        Runs health inspection across all registered indices.
        """
        health = {
            "status": "healthy",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "collections": {}
        }
        
        for coll_name, coll_conf in registry.items():
            index_path = os.path.join(store_dir, f"{coll_name}_index")
            meta = VersionManager.read_metadata(coll_name, store_dir)
            
            coll_status = {
                "built": False,
                "version": "None",
                "chunk_count": 0,
                "index_size_bytes": 0,
                "issues": []
            }
            
            if os.path.exists(index_path):
                coll_status["built"] = True
                coll_status["version"] = meta.get("version", "1.0.0")
                coll_status["chunk_count"] = meta.get("chunk_count", 0)
                
                faiss_file = os.path.join(index_path, "index.faiss")
                if os.path.exists(faiss_file):
                    coll_status["index_size_bytes"] = os.path.getsize(faiss_file)
                else:
                    coll_status["issues"].append("Missing index.faiss")
                    health["status"] = "degraded"
                    
                mapping_file = os.path.join(index_path, "mapping.pkl")
                if not os.path.exists(mapping_file):
                    coll_status["issues"].append("Missing mapping.pkl")
                    health["status"] = "degraded"
            else:
                coll_status["issues"].append("Index directory not found")
                health["status"] = "degraded"
                
            health["collections"][coll_name] = coll_status
            
        return health

    @staticmethod
    def get_index_statistics(store_dir: str, registry: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Gathers detailed index build files statistics.
        """
        stats = []
        for coll_name in registry.keys():
            index_path = os.path.join(store_dir, f"{coll_name}_index")
            meta = VersionManager.read_metadata(coll_name, store_dir)
            
            size = 0
            faiss_file = os.path.join(index_path, "index.faiss")
            if os.path.exists(faiss_file):
                size = os.path.getsize(faiss_file)
                
            stats.append({
                "collection": coll_name,
                "version": meta.get("version", "0.0.0"),
                "chunk_count": meta.get("chunk_count", 0),
                "index_size_kb": round(size / 1024.0, 2),
                "last_updated": meta.get("last_updated", "never"),
                "indexed_files": list(meta.get("file_hashes", {}).keys())
            })
            
        return stats

    @staticmethod
    def run_knowledge_coverage(all_chunks: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Runs Task 5 diagnostic check on knowledge base chunks to detect missing topics,
        weak chunks, sparse metadata, and structural recommendation guides.
        """
        topics = [
            "python", "sql", "spark", "databricks", "machine_learning", "deep_learning",
            "computer_vision", "generative_ai", "prompt_engineering", "langchain", "langgraph",
            "vector_databases", "faiss", "chroma", "rag", "ai_agents", "model_deployment",
            "aws", "docker", "fastapi", "projects", "resume", "interview_preparation",
            "career_transition", "placement", "certification", "mentorship"
        ]
        
        covered_topics = set()
        topic_chunk_counts = {t: 0 for t in topics}
        weak_chunks = []
        sparse_metadata_chunks = []
        overlapping_chunks = []
        
        for c in all_chunks:
            text = c.get("text", "")
            meta = c.get("metadata", {})
            t = meta.get("topic")
            if t in topics:
                covered_topics.add(t)
                topic_chunk_counts[t] += 1
            
            # Weak chunks (less than 40 words)
            words = text.split()
            if len(words) < 40:
                weak_chunks.append({
                    "chunk_id": meta.get("chunk_id", "unknown"),
                    "text_preview": text[:60] + "...",
                    "word_count": len(words)
                })
                
            # Sparse metadata (missing keywords, technologies, or heading info)
            missing_fields = []
            for f in ["keywords", "technologies", "chapter", "heading"]:
                val = meta.get(f)
                if not val:
                    missing_fields.append(f)
            if missing_fields:
                sparse_metadata_chunks.append({
                    "chunk_id": meta.get("chunk_id", "unknown"),
                    "missing_fields": missing_fields,
                    "text_preview": text[:60] + "..."
                })
                
        # Calculate coverage %
        coverage_pct = round((len(covered_topics) / len(topics)) * 100.0, 2)
        missing_topics = [t for t in topics if t not in covered_topics]
        
        # Recommendations
        rec_chunk_additions = [f"Add focused learning material and course content for topic: '{t}'" for t in missing_topics]
        rec_faq_additions = []
        for t in missing_topics:
            rec_faq_additions.append(f"Add common learner FAQ query and answers for topic: '{t}' to the FAQ database")
            
        rec_restructuring = []
        if len(weak_chunks) > len(all_chunks) * 0.2:
            rec_restructuring.append("Restructure documents to combine short, low-information-density paragraphs into unified topic sections")
        if len(sparse_metadata_chunks) > len(all_chunks) * 0.2:
            rec_restructuring.append("Re-index all documents to regenerate complete metadata schemas (keywords, technologies, headers)")
            
        return {
            "coverage_pct": coverage_pct,
            "missing_topics": missing_topics,
            "topic_chunk_counts": topic_chunk_counts,
            "total_chunks_analyzed": len(all_chunks),
            "weak_chunks_count": len(weak_chunks),
            "sparse_metadata_chunks_count": len(sparse_metadata_chunks),
            "overlapping_chunks_count": len(overlapping_chunks),
            "recommended_chunk_additions": rec_chunk_additions,
            "recommended_faq_additions": rec_faq_additions,
            "recommended_document_restructuring": rec_restructuring
        }

