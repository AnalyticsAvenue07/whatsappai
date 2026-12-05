import os
import logging
import hashlib
from typing import Dict, Any, Tuple
import pypdf

logger = logging.getLogger(__name__)

class DocumentLoader:
    """
    Manages safe reading, hash validation, and size limit checks on PDF files.
    """

    MAX_FILE_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB limit for security/performance

    @staticmethod
    def compute_md5(file_path: str) -> str:
        """Computes MD5 hash of a file."""
        hash_md5 = hashlib.md5()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(4096), b""):
                hash_md5.update(chunk)
        return hash_md5.hexdigest()

    @staticmethod
    def validate_pdf_safety(file_path: str) -> Tuple[bool, str]:
        """
        Validates size, safety, and readability of the PDF.
        Returns (is_safe, error_reason)
        """
        if not os.path.exists(file_path):
            return False, "File does not exist"
            
        # 1. Size Limit Check
        file_size = os.path.getsize(file_path)
        if file_size > DocumentLoader.MAX_FILE_SIZE_BYTES:
            return False, f"File size ({file_size} bytes) exceeds safety limit of {DocumentLoader.MAX_FILE_SIZE_BYTES} bytes"
            
        # 2. Corruption &safe parsing check
        try:
            reader = pypdf.PdfReader(file_path)
            # Try to read page count
            _ = len(reader.pages)
            # Try to extract a snippet from first page to ensure not password protected or corrupted
            if len(reader.pages) > 0:
                _ = reader.pages[0].extract_text()
        except Exception as e:
            return False, f"Failed safe parsing check / Corrupted PDF: {e}"
            
        return True, ""

    @staticmethod
    def get_collection_hashes(folder_path: str) -> Tuple[Dict[str, str], bool]:
        """
        Scans a collection folder for PDFs, checks their safety, and returns a map of {filename: md5}.
        Also returns a flag if any file is unsafe/failed parsing.
        """
        file_hashes = {}
        has_errors = False
        
        if not os.path.exists(folder_path):
            return file_hashes, False
            
        for file in os.listdir(folder_path):
            if file.lower().endswith(".pdf"):
                full_path = os.path.join(folder_path, file)
                is_safe, reason = DocumentLoader.validate_pdf_safety(full_path)
                
                if not is_safe:
                    logger.error(f"Security/Parsing block on {file}: {reason}")
                    has_errors = True
                    continue
                    
                file_hashes[file] = DocumentLoader.compute_md5(full_path)
                
        return file_hashes, has_errors

    @staticmethod
    def check_needs_rebuild(collection_name: str, folder_path: str, store_dir: str) -> Tuple[bool, Dict[str, str]]:
        """
        Compares active folder PDF hashes with stored index metadata.
        Returns:
            needs_rebuild: bool
            active_hashes: Dict[str, str] (hashes of files currently in the directory)
        """
        active_hashes, has_errors = DocumentLoader.get_collection_hashes(folder_path)
        
        # Load existing index metadata
        from app.knowledge.version_manager import VersionManager
        meta = VersionManager.read_metadata(collection_name, store_dir)
        
        if not meta:
            logger.info(f"No existing metadata for '{collection_name}'. Index must be built.")
            return True, active_hashes
            
        stored_hashes = meta.get("file_hashes", {})
        
        # Compare
        if active_hashes != stored_hashes:
            logger.info(f"Hashes changed for '{collection_name}'. Stored: {stored_hashes}, Active: {active_hashes}. Rebuild needed.")
            return True, active_hashes
            
        # Verify index files actually exist
        index_file = os.path.join(store_dir, f"{collection_name}_index", "index.faiss")
        mapping_file = os.path.join(store_dir, f"{collection_name}_index", "mapping.pkl")
        if not (os.path.exists(index_file) and os.path.exists(mapping_file)):
            logger.info(f"FAISS index files are missing for '{collection_name}'. Rebuild needed.")
            return True, active_hashes

        return False, active_hashes
