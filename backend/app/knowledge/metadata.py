from typing import Optional, Dict, Any, List
from pydantic import BaseModel, Field
from datetime import datetime, timezone

# ── SOURCE AUTHORITY HIERARCHY ───────────────────────────────────────────────
AUTHORITY_STRUCTURED_FACT = 100 # Tier 1: Authoritative canonical fact engine registry
AUTHORITY_WEBSITE = 80          # Tier 2: Official Website Knowledge Base
AUTHORITY_CURRICULUM = 75       # Tier 2: Official Curriculum / Syllabus Document
AUTHORITY_BROCHURE = 70         # Tier 3: Official Nationwide Brochure
AUTHORITY_FAQ = 50              # Tier 4: Official Chatbot & QC FAQ Documents
AUTHORITY_MARKETING = 30        # Tier 5: Marketing / Promotional Content
AUTHORITY_LEGACY = 10           # Deprecated / Historical Content


class ChunkMetadata(BaseModel):
    # Core Document Identity & Lineage
    chunk_id: Optional[str] = None
    document: Optional[str] = None
    document_id: str = "doc_default"
    document_version: str = "2026.1"
    parent_chunk_id: Optional[str] = None
    supersedes_document_id: Optional[str] = None
    source_date: str = "2026-01-01"
    source_version: str = "2026.1"
    domain: Optional[str] = None
    phase: Optional[int] = None
    
    # Collection & Ingestion Lineage
    collection: str = "curriculum"
    source_file: str = "knowledge_base.pdf"
    source_type: str = "curriculum"  # "canonical_registry", "curriculum", "website", "brochure", "faq", "policy"
    source_authority: int = Field(default=AUTHORITY_FAQ)
    approved: bool = True
    language: str = "en"
    
    # Temporal & Validity Range
    effective_from: str = "2026-01-01"
    effective_to: Optional[str] = None
    effective_date: str = "2026-01-01"
    effective_until: Optional[str] = None
    is_current: bool = True
    status: str = "active"  # "active", "superseded", "deprecated", "draft"
    
    # Domain Categorization & Classification
    topic: Optional[str] = None
    subtopic: Optional[str] = None
    intent: Optional[str] = None
    intent_tags: List[str] = Field(default_factory=list)
    program: Optional[str] = None      # "data_analytics", "data_engineering", "generative_ai", "machine_learning", "all"
    program_slug: Optional[str] = None
    content_type: Optional[str] = None # "curriculum", "project", "technical", "fees", "admission", "certification", "company", "location", "faq"
    
    # Entities & Conflict Resolution
    entity_id: Optional[str] = None
    entity_name: Optional[str] = None
    entity_ids: List[str] = Field(default_factory=list)
    conflict_group: Optional[str] = None
    
    # Hierarchical Structure
    section: Optional[str] = None
    parent_section: Optional[str] = None
    chapter: Optional[str] = None
    heading: Optional[str] = None
    subheading: Optional[str] = None
    page: Optional[int] = None
    subcategory: Optional[str] = None
    contextual_header: Optional[str] = None
    
    # Rich Taxonomies
    keywords: List[str] = Field(default_factory=list)
    technologies: List[str] = Field(default_factory=list)
    difficulty: Optional[str] = "general"
    career_stage: Optional[str] = "all"
    course_module: Optional[str] = None
    course: Optional[str] = None
    type: str = "info"  # "template", "faq", "info", "project", "canonical_fact"
    
    # Global Versioning
    version: str = "7.0.0-production-remediated"
    knowledge_version: str = "7.0.0-production-remediated"
    created_date: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_updated: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    created_time: Optional[str] = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_time: Optional[str] = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return self.model_dump()
