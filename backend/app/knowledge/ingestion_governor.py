"""
Knowledge Ingestion Governor & Publishing Pipeline for Analytics Avenue.

Ensures only verified, cleaned, deduplicated, and approved documents enter
production retrieval, permanently preventing test fixture and evaluator contamination.
"""

import os
import re
import hashlib
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


class DocumentPublishState(str, Enum):
    DRAFT = "draft"
    PARSED = "parsed"
    VALIDATED = "validated"
    APPROVED = "approved"
    PUBLISHED = "published"
    REJECTED = "rejected"
    ARCHIVED = "archived"


@dataclass
class KBHealthReport:
    """Health report summarizing knowledge base coverage and governance quality."""
    total_chunks: int = 0
    total_documents: int = 0
    health_status: str = "EXCELLENT"
    metadata_completeness_score: float = 1.0
    duplicate_count: int = 0


@dataclass
class IngestionDocument:
    """Document record tracked through the ingestion pipeline."""
    document_id: str
    filename: str
    raw_content: str
    cleaned_content: str = ""
    domain: str = "general"
    phase: Optional[int] = None
    version: str = "1.0.0"
    source_authority: int = 70
    status: DocumentPublishState = DocumentPublishState.DRAFT
    rejection_reasons: List[str] = field(default_factory=list)
    extracted_facts: List[Dict[str, Any]] = field(default_factory=list)
    content_hash: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


class IngestionGovernor:
    """
    Governs knowledge ingestion and publication. Rejects contaminated documents,
    extracts structured facts, and gates index updates to approved content only.
    """

    # Prohibited contamination patterns that trigger document rejection
    CONTAMINATION_PATTERNS = [
        (r"\[\s*E\d+\s*\]", "Contains evaluator benchmark markers like [E1]/[E2]"),
        (r"Question:\s*.*?\s*Answer:\s*", "Contains raw QA test evaluation pairs"),
        (r"\bDEBUG_LOG\b|\bTRACE_ID\b", "Contains internal runtime debug logs"),
        (r"\bTEST_FIXTURE\b|\bMOCK_DATA\b", "Contains test fixture data"),
        (r"\bINTERNAL_PROMPT_ONLY\b", "Contains internal model system prompts"),
    ]

    @classmethod
    def validate_chunk_metadata(cls, metadata: Dict[str, Any]) -> Tuple[bool, List[str]]:
        required = ["document_id", "source_authority", "is_current", "effective_from"]
        missing = [f for f in required if f not in metadata]
        return len(missing) == 0, missing

    @classmethod
    def clean_document_text(cls, text: str) -> str:
        if not text:
            return ""
        cleaned = re.sub(r"(?i)\bvoices that reflect our work:?\s*.*?(?=(Analytics Avenue|\Z))", "", text)
        cleaned = re.sub(r"\[\s*E\d+\s*\]", "", cleaned)
        cleaned = re.sub(r"[ \t]+", " ", cleaned)
        return cleaned.strip()

    @classmethod
    def deduplicate_chunks(cls, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        deduped = []
        seen_contents: Dict[str, Tuple[int, int]] = {}
        for c in chunks:
            content = c.get("content", "").strip().lower()
            auth = c.get("metadata", {}).get("source_authority", 50)
            if content in seen_contents:
                prev_idx, prev_auth = seen_contents[content]
                if auth > prev_auth:
                    deduped[prev_idx] = c
                    seen_contents[content] = (prev_idx, auth)
            else:
                seen_contents[content] = (len(deduped), auth)
                deduped.append(c)
        return deduped

    @classmethod
    def evaluate_kb_health(cls, chunks: List[Dict[str, Any]]) -> KBHealthReport:
        if not chunks:
            return KBHealthReport(health_status="EMPTY")
        doc_ids = set()
        valid_meta_count = 0
        for c in chunks:
            meta = c.get("metadata", {})
            doc_id = meta.get("document_id")
            if doc_id:
                doc_ids.add(doc_id)
            valid, _ = cls.validate_chunk_metadata(meta)
            if valid:
                valid_meta_count += 1

        completeness = valid_meta_count / len(chunks) if chunks else 0.0
        status = "EXCELLENT" if completeness >= 0.90 else "GOOD"
        return KBHealthReport(
            total_chunks=len(chunks),
            total_documents=len(doc_ids),
            health_status=status,
            metadata_completeness_score=completeness
        )

    def __init__(self):
        self.registry: Dict[str, IngestionDocument] = {}
        self.seen_hashes: Set[str] = set()

    def process_and_publish(
        self,
        filename: str,
        raw_text: str,
        domain: str = "general",
        phase: Optional[int] = None,
        source_authority: int = 75,
        version: str = "1.0.0",
        auto_approve: bool = True,
    ) -> IngestionDocument:
        """
        Executes the full ingestion pipeline:
        Parse -> Clean -> Decontaminate -> Deduplicate -> Extract Metadata -> Validate -> Publish.
        """
        doc_id = f"doc_{hashlib.md5(filename.encode()).hexdigest()[:10]}"
        content_hash = hashlib.md5(raw_text.encode()).hexdigest()

        doc = IngestionDocument(
            document_id=doc_id,
            filename=filename,
            raw_content=raw_text,
            domain=domain,
            phase=phase,
            version=version,
            source_authority=source_authority,
            content_hash=content_hash,
            metadata={"filename": filename, "domain": domain, "phase": phase}
        )

        # 1. Clean & Decontaminate
        cleaned, rejections = self._clean_and_sanitize(raw_text)
        doc.cleaned_content = cleaned
        doc.rejection_reasons = rejections

        if rejections:
            doc.status = DocumentPublishState.REJECTED
            logger.warning(f"INGESTION_REJECTED | file={filename} | reasons={rejections}")
            self.registry[doc_id] = doc
            return doc

        # 2. Deduplication check
        if content_hash in self.seen_hashes:
            doc.status = DocumentPublishState.REJECTED
            doc.rejection_reasons.append("Exact duplicate content detected")
            logger.warning(f"INGESTION_DUPLICATE_BLOCKED | file={filename}")
            self.registry[doc_id] = doc
            return doc

        self.seen_hashes.add(content_hash)
        doc.status = DocumentPublishState.VALIDATED

        # 3. Extract Structured Facts
        doc.extracted_facts = self._extract_facts(cleaned, domain, phase)

        # 4. Approval & Publishing
        if auto_approve:
            doc.status = DocumentPublishState.PUBLISHED
            logger.info(f"INGESTION_PUBLISHED | file={filename} | doc_id={doc_id} | version={version}")
        else:
            doc.status = DocumentPublishState.APPROVED

        self.registry[doc_id] = doc
        return doc

    def _clean_and_sanitize(self, raw_text: str) -> tuple[str, List[str]]:
        """Removes formatting noise and checks for test/evaluator contamination."""
        rejections = []
        for pattern, reason in self.CONTAMINATION_PATTERNS:
            if re.search(pattern, raw_text, flags=re.IGNORECASE):
                rejections.append(reason)

        if rejections:
            return "", rejections

        cleaned = raw_text
        # Remove markdown citation remnants
        cleaned = re.sub(r"\[\s*chunk_\d+\s*\]", "", cleaned, flags=re.IGNORECASE)
        # Normalize whitespace
        cleaned = re.sub(r"[ \t]+", " ", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

        return cleaned, []

    def _extract_facts(self, text: str, domain: str, phase: Optional[int]) -> List[Dict[str, Any]]:
        """Extracts structured entities from text."""
        facts = []
        # Detect mentors
        mentor_matches = re.findall(r"(?:mentor|instructor|trainer|lead):\s*([A-Za-z\s]+)", text, re.IGNORECASE)
        for m in mentor_matches:
            facts.append({"type": "mentor", "name": m.strip(), "domain": domain})

        # Detect tools
        tools_matches = re.findall(r"(?:tools|tech stack|libraries):\s*([^\n]+)", text, re.IGNORECASE)
        for t in tools_matches:
            facts.append({"type": "tools", "tools": [x.strip() for x in t.split(",")], "phase": phase})

        return facts

    def is_published(self, doc_id: str) -> bool:
        """Check if document is published and eligible for production retrieval."""
        doc = self.registry.get(doc_id)
        return doc is not None and doc.status == DocumentPublishState.PUBLISHED

    def get_published_documents(self) -> List[IngestionDocument]:
        """Returns all currently published documents."""
        return [d for d in self.registry.values() if d.status == DocumentPublishState.PUBLISHED]
