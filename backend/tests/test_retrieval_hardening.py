import pytest
import asyncio
from app.knowledge.knowledge_service import EnterpriseKnowledgeService

def test_curriculum_phase_returns_multi_chunks():
    ks = EnterpriseKnowledgeService()
    res = asyncio.run(ks.retrieve_context_async(
        query='What is covered in Phase 2 Machine Learning curriculum and projects?',
        intent_path='COURSE.curriculum_phase2'
    ))
    assert 'final_chunks' in res
    assert len(res['final_chunks']) >= 3
    assert len(res['evidence_registry']) >= 3

def test_course_catalog_returns_multi_chunks():
    ks = EnterpriseKnowledgeService()
    res = asyncio.run(ks.retrieve_context_async(
        query='What programs do you offer in your organization?',
        intent_path='COURSE.catalog'
    ))
    assert 'final_chunks' in res
    assert len(res['final_chunks']) >= 3

def test_technical_concept_returns_multi_chunks():
    ks = EnterpriseKnowledgeService()
    res = asyncio.run(ks.retrieve_context_async(
        query='Explain core concept in sql',
        intent_path='TECHNICAL.sql'
    ))
    assert 'final_chunks' in res
    assert len(res['final_chunks']) >= 3