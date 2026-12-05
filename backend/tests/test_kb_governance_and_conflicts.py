import pytest
from app.knowledge.metadata import ChunkMetadata, AUTHORITY_STRUCTURED_FACT, AUTHORITY_WEBSITE, AUTHORITY_FAQ
from app.knowledge.conflict_resolver import ConflictResolver, FactAssertion
from app.knowledge.ingestion_governor import IngestionGovernor, KBHealthReport


def test_chunk_metadata_schema_governance():
    """Verify ChunkMetadata instantiates with all governance, temporal, and authority fields."""
    meta = ChunkMetadata(
        chunk_id="chk_sql_01",
        document_id="doc_curriculum_2026",
        document_version="2026.1",
        source_type="curriculum",
        source_authority=AUTHORITY_STRUCTURED_FACT,
        effective_from="2026-01-01",
        is_current=True,
        program="data_analytics",
        program_slug="data_analytics",
        content_type="curriculum",
        entity_ids=["sql", "mysql"],
        topic="sql"
    )
    d = meta.to_dict()
    assert d["chunk_id"] == "chk_sql_01"
    assert d["source_authority"] == 100
    assert d["is_current"] is True
    assert d["approved"] is True
    
    valid, missing = IngestionGovernor.validate_chunk_metadata(d)
    assert valid is True
    assert len(missing) == 0


def test_ingestion_governor_cleaner_and_deduplication():
    """Verify IngestionGovernor cleans boilerplate and deduplicates near-identical chunks."""
    raw_text_1 = "Voices that reflect our work: Best institute ever! Analytics Avenue provides Python training covering loops, functions, and OOP."
    raw_text_2 = "Analytics Avenue provides Python training covering loops, functions, and OOP. Best institute."
    
    cleaned_1 = IngestionGovernor.clean_document_text(raw_text_1)
    assert "Voices that reflect our work" not in cleaned_1
    assert "Python training" in cleaned_1

    chunks = [
        {
            "chunk_id": "c1",
            "content": "Python training covering loops, functions, OOP, and data structures.",
            "metadata": {"source_authority": 80, "document_id": "d1", "source_type": "website", "effective_from": "2026-01-01", "is_current": True, "content_type": "curriculum", "language": "en", "approved": True, "document_version": "2026.1"}
        },
        {
            "chunk_id": "c2",
            "content": "Python training covering loops, functions, OOP, and data structures.",
            "metadata": {"source_authority": 50, "document_id": "d2", "source_type": "faq", "effective_from": "2026-01-01", "is_current": True, "content_type": "faq", "language": "en", "approved": True, "document_version": "2026.1"}
        }
    ]

    deduped = IngestionGovernor.deduplicate_chunks(chunks)
    assert len(deduped) == 1
    assert deduped[0]["chunk_id"] == "c1", "Should keep higher authority chunk (80 vs 50)"


def test_conflict_resolver_authority_and_temporal_precedence():
    """Verify ConflictResolver resolves competing facts in favor of higher authority and newer date."""
    fact_stale = FactAssertion(
        fact_type="duration",
        entity="data_analytics",
        value="12 weeks",
        source="brochure_2025.pdf",
        authority=50,
        effective_date="2025-01-01",
        conflict_group="da_duration"
    )
    fact_current = FactAssertion(
        fact_type="duration",
        entity="data_analytics",
        value="16 weeks",
        source="curriculum_2026.pdf",
        authority=100,
        effective_date="2026-01-01",
        conflict_group="da_duration"
    )

    resolved = ConflictResolver.resolve_facts([fact_stale, fact_current])
    assert len(resolved) == 1
    assert resolved[0].value == "16 weeks"
    assert resolved[0].authority == 100


def test_conflict_resolver_chunk_filtering():
    """Verify resolve_chunk_conflicts filters out superseded chunks in conflict groups."""
    chunks = [
        {
            "chunk_id": "c_curriculum_dur",
            "content": "Data Analytics program duration is 16 weeks (4 months) with live weekend batches.",
            "conflict_group": "da_duration",
            "score": 0.85,
            "metadata": {"source_authority": 100, "effective_date": "2026-01-01", "is_current": True}
        },
        {
            "chunk_id": "c_old_faq_dur",
            "content": "Data Analytics duration is 12 weeks.",
            "conflict_group": "da_duration",
            "score": 0.90,  # Higher semantic similarity but lower authority
            "metadata": {"source_authority": 50, "effective_date": "2025-01-01", "is_current": True}
        }
    ]

    filtered = ConflictResolver.resolve_chunk_conflicts(chunks)
    assert len(filtered) == 1
    assert filtered[0]["chunk_id"] == "c_curriculum_dur"


def test_contradiction_detection():
    """Verify detection of forbidden business contradictions (e.g. Bangalore vs Chennai HQ, job guarantees)."""
    text_bad_loc = "Our main headquarters is located in Bangalore near Koramangala."
    has_contra, errors = ConflictResolver.check_for_contradictions(text_bad_loc, fact_type="location")
    assert has_contra is True
    assert any("Bangalore" in e for e in errors)

    text_bad_placement = "We offer a 100% placement guarantee or complete money back."
    has_contra_p, errors_p = ConflictResolver.check_for_contradictions(text_bad_placement, fact_type="placement")
    assert has_contra_p is True
    assert any("guarantee" in e for e in errors_p)

    text_good = "Analytics Avenue is headquartered in Chennai, Tamil Nadu, India. We provide dedicated placement assistance and mock interviews."
    has_contra_good, _ = ConflictResolver.check_for_contradictions(text_good)
    assert has_contra_good is False


def test_kb_health_report():
    """Verify KB health scanner calculates coverage, duplicate rates, and status."""
    sample_chunks = [
        {
            "chunk_id": f"c_{i}",
            "content": f"Curriculum content for topic {i}",
            "metadata": {
                "document_id": "doc_1",
                "document_version": "2026.1",
                "source_type": "curriculum",
                "source_authority": 80,
                "effective_from": "2026-01-01",
                "is_current": True,
                "content_type": "curriculum",
                "language": "en",
                "approved": True,
                "program_slug": prog
            }
        }
        for i, prog in enumerate(["data_analytics", "data_engineering", "generative_ai", "machine_learning"])
    ]

    report = IngestionGovernor.evaluate_kb_health(sample_chunks)
    assert report.total_chunks == 4
    assert report.total_documents == 1
    assert report.health_status == "EXCELLENT"
    assert report.metadata_completeness_score == 1.0
