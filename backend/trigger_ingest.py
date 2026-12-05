import asyncio
import logging
import sys
import os

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# Ensure backend root is on sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.knowledge.knowledge_service import EnterpriseKnowledgeService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("kms_ingest")


async def main():
    print("=" * 65)
    print("🚀 Starting Enterprise KMS Document Chunking & Vector DB Ingestion")
    print("=" * 65)
    
    kms = EnterpriseKnowledgeService()
    success = await kms.initialize_async()
    
    print("\n" + "=" * 65)
    if success:
        print("✅ Ingestion & Vector DB Indexing Completed Successfully!")
        print("-" * 65)
        for coll_name, store in kms.vector_stores.items():
            status = "READY" if kms.is_collection_ready(coll_name) else "FAILED"
            chunk_count = len(store.chunks) if store else 0
            sources = list(store.file_hashes.keys()) if (store and hasattr(store, "file_hashes")) else []
            print(f"📁 Collection: {coll_name:<15} | Status: {status:<7} | Chunks: {chunk_count:>4} | Files: {len(sources)}")
            for src in sources:
                print(f"   └── 📄 {src}")
    else:
        print("❌ Ingestion failed! Please check logs above for details.")
    print("=" * 65)


if __name__ == "__main__":
    asyncio.run(main())

