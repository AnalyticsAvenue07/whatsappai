import pytest
from app.knowledge.canonical_fact_engine import CanonicalFactResolutionEngine
from app.knowledge.conflict_resolver import ConflictResolver, FactAssertion


def test_conflict_resolver_authority_hierarchy():
    # Assertions about headquarters
    assertions = [
        FactAssertion(
            fact_type="headquarters",
            entity="analytics_avenue",
            value="Chennai, Tamil Nadu, India",
            source="official_website_contact_page",
            authority=80,
            effective_date="2026-01-01",
            conflict_group="location_headquarters"
        ),
        FactAssertion(
            fact_type="headquarters",
            entity="analytics_avenue",
            value="Bangalore, Karnataka, India",
            source="unverified_marketing_blog",
            authority=30,
            effective_date="2026-02-01",
            conflict_group="location_headquarters"
        )
    ]

    resolved = ConflictResolver.resolve_facts(assertions)
    assert len(resolved) == 1
    assert resolved[0].value == "Chennai, Tamil Nadu, India"
    assert resolved[0].authority == 80


def test_canonical_fact_engine_location_resolution():
    loc = CanonicalFactResolutionEngine.get_canonical_location_profile()
    assert loc["headquarters"]["city"] == "Chennai"
    assert "Chennai" in loc["formatted_summary"]
    assert "4th floor, Awfis Rajkamal Pinnacle, Nungambakkam High Road" in loc["registered_office"]["address"]


def test_canonical_fact_engine_mentors():
    mentors = CanonicalFactResolutionEngine.get_all_mentors()
    assert len(mentors) >= 6
    names = [m.name for m in mentors]
    assert "Subramani" in names
    assert "Prasanna" in names
    assert "Deepak Raj Bala" in names
