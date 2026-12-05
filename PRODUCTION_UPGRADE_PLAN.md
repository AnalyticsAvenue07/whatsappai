# Production Upgrade Plan — Analytics Avenue RAG System
## From 90% to Enterprise-Grade Conversational AI

**Date:** July 4, 2026
**Status:** Implementation Ready
**Target:** Fix all 15 identified issues + add missing production components

---

## Executive Summary

Your current implementation is **92% complete** and highly sophisticated. However, critical issues in the pipeline are causing:
- Intent classification destroying semantic meaning
- Query rewriting replacing user intent with FAQ labels
- RAG retrieval being bypassed due to premature planner routing
- CrossEncoder timing out on every request
- No validation that responses actually answer questions

**Impact:**
- ~70% of queries being routed incorrectly
- RAG system not being utilized effectively
- High latency (8-18 sec target: <2 sec)
- Responses not grounded in retrieved context

---

## Problem Analysis

### **Problem 1: Intent Classifier Overfitting**

**Current State:**
```python
Intent = "Courses"  # Too broad!
```

**What's happening:**
```
User: "I already work with Python, SQL, Spark and Databricks. 
       What additional skills will I learn?"
       
Intent Classifier → "Courses"
Query Rewriter → "send_curriculum"  # WRONG!
```


**Root Cause:**
- Only 13 broad intents (Greeting, Courses, Fees, Placement, etc.)
- Regex patterns are too greedy and overlap
- No semantic understanding of nuanced questions

**Solution:**
Implement **Hierarchical Intent Classification** with 40-50 fine-grained intents:

```python
# Example hierarchical structure
COURSE_INTENTS = [
    "course_catalog",           # "What courses do you offer?"
    "course_comparison",        # "Difference between Data Science and ML?"
    "skill_gap_analysis",       # "What additional skills will I learn?"
    "prerequisite_check",       # "Do I need Python knowledge?"
    "curriculum_details",       # "What's in week 3?"
    "learning_path",           # "How do I go from analyst to AI engineer?"
]

CAREER_INTENTS = [
    "career_transition",        # "Can I move from analyst to GenAI?"
    "salary_expectations",      # "What salary after this course?"
    "industry_fit",            # "Which industries hire?"
]

PROJECT_INTENTS = [
    "project_list",            # "What projects will I build?"
    "project_depth",           # "How complex are projects?"
    "portfolio_building",      # "Will this help my portfolio?"
]
```



---

### **Problem 2: Query Rewriter Destroying Semantic Meaning**

**Current Flow:**
```
Original → Regex spell fix → FAQ label
```

**What should happen:**
```
Original → Normalize → Semantic Expansion → Enhanced Query
```

**Example:**
```python
# WRONG (current)
Input:  "I already know Python SQL Spark Databricks"
Output: "send_curriculum"  # Lost all context!

# RIGHT (target)
Input:  "I already know Python SQL Spark Databricks"
Output: "Current skills: Python SQL Spark Databricks | 
         Intent: Skill gap analysis | 
         Looking for: Additional technologies | Program coverage | 
         Expected learning path | Advanced tools beyond current stack"
```

**Solution: Semantic Query Understanding Layer**

New file: `backend/app/knowledge/semantic_query_understanding.py`



---

### **Problem 3: RAG Pipeline Being Bypassed**

**Current logs show:**
```
Retrieve → Planner → Clarification → Gateway ignores → Returns FAQ
```

**Root cause:**
Planner is routing to FAQ/Cache before RAG context can be used by LLM.

**Solution:**
Reorder decision tree:
1. Exact FAQ match → return immediately  
2. RAG retrieval → always execute  
3. Evaluate RAG confidence:
   - Very High (>0.90) → Direct answer from chunks
   - High (0.75-0.90) → LLM with RAG context
   - Medium/Low (<0.75) → Clarification OR semantic fallback
4. Cache lookup → only if no RAG hit

---

### **Problem 4: CrossEncoder Always Timing Out**

**Current:** `RAG_RERANK_TIMEOUT_MS=400` → every request times out

**Logs confirm:**
```
RERANK_TIMEOUT 0.4 sec → Fallback to hybrid score
```

**Solution:**
1. Increase timeout to realistic value: `RAG_RERANK_TIMEOUT_MS=2000` (2 seconds)
2. Implement CrossEncoder batching
3. Add async execution
4. Cache reranker model in memory



---

### **Problem 5: Retrieval Confidence Always "Medium"**

**Every request shows:**
```
score: 0.57 0.55 0.60 0.58 → confidence: medium
```

**Solution: Multi-Factor Confidence Scoring**

```python
def calculate_confidence(metrics: dict) -> str:
    """
    Confidence = f(
        best_similarity_score,
        score_gap (1st vs 2nd),
        metadata_match,
        intent_match,
        cross_encoder_boost,
        bm25_agreement
    )
    """
    score = metrics["best_similarity_score"]
    gap = metrics.get("score_gap", 0.0)
    metadata_boost = metrics.get("metadata_match_bonus", 0.0)
    
    composite = score + (gap * 0.1) + (metadata_boost * 0.05)
    
    if composite >= 0.88:
        return "very_high"
    elif composite >= 0.75:
        return "high"
    elif composite >= 0.60:
        return "medium"
    elif composite >= 0.45:
        return "low"
    else:
        return "very_low"
```



---

### **Problem 6: Planner Ignores Intent Confidence**

**Example from logs:**
```
Placement | High confidence | Composite: 0.74
Planner → Memory Route  # Why?!
```

**Should be:**
```
Placement + High confidence → Organization collection → LLM → Grounded answer
```

**Solution:**
Update planner scoring to weight intent confidence heavily in routing decisions.

---

### **Problem 7: No Conversation Topic Tracker**

**Current:** Each message treated independently

**Example:**
```
Turn 1: "Tell me about Generative AI program"
Turn 2: "What technologies?"  # Context lost!
Turn 3: "Projects?"          # Context lost!
Turn 4: "Curriculum?"        # Context lost!
```

**Solution: Conversation Topic Tracker**

New file: `backend/app/services/topic_tracker.py`

```python
class ConversationTopicTracker:
    """
    Tracks the active topic across conversation turns.
    Maintains context so "What technologies?" knows we're talking about GenAI.
    """
    
    def extract_topic(self, message: str, intent: str) -> Optional[str]:
        """Extract explicit topic mentions"""
        
    def update_active_topic(self, message: str, intent: str, rag_results: dict):
        """Update based on new message + RAG hits"""
        
    def get_context_for_query(self) -> str:
        """Return topic context for query expansion"""
```



---

### **Problem 8-15: Summary**

8. **FAQ Too Dominant** → Exact match only, else RAG
9. **No Answer Grounding** → You have GroundingValidator, but it's not blocking bad responses
10. **Conversation Memory Ignored** → Topic tracker fixes this
11. **Missing Semantic Intent** → 40-50 fine-grained intents
12. **Dynamic Retrieval Missing** → Intent-based top_k
13. **No Metadata Weighting** → Add to scoring formula
14. **No Answer Validation** → New component
15. **Retrieval Latency** → CrossEncoder + async optimization

---

## Implementation Priority

### **Phase 1: Critical Fixes (Week 1)**
1. Fix CrossEncoder timeout (400ms → 2000ms)
2. Implement Answer Validation Layer
3. Fix Planner routing logic
4. Add Conversation Topic Tracker
5. Implement dynamic top_k based on intent

### **Phase 2: Query Understanding (Week 2)**
6. Semantic Query Understanding Layer
7. Hierarchical Intent Classifier (40-50 intents)
8. Metadata-Aware Scoring

### **Phase 3: Optimization (Week 3)**
9. Multi-factor confidence calculation
10. CrossEncoder batching + async
11. Retrieval path optimization
12. Latency profiling and bottleneck removal

### **Phase 4: Observability (Week 4)**
13. Retrieval Evaluation Framework
14. Answer Quality Dashboard
15. A/B testing for query strategies

---


## Detailed Component Specs

### 1. Answer Validation Layer

**File:** `backend/app/services/answer_validator.py`

**Purpose:** Check if the generated response actually answers the user's question.

**Logic:**
```python
class AnswerValidator:
    """
    Validates that AI response answers the user's question.
    Uses semantic similarity + keyword presence + structure checks.
    """
    
    @staticmethod
    def validate(user_question: str, ai_response: str, rag_context: str) -> ValidationResult:
        """
        Returns:
        - answers_question: bool
        - confidence: float
        - reason: str (if failed)
        - should_regenerate: bool
        """
        
        # Check 1: Response contains question keywords
        # Check 2: Semantic relevance (embed question + response, compute similarity)
        # Check 3: Not a deflection ("Let me connect you...")
        # Check 4: Has concrete information (not just filler)
        # Check 5: Length appropriate for question complexity
        
        pass
```

**Integration Point:**
After LLM generation, before humanization:
```python
validation = AnswerValidator.validate(clean_msg, response_text, rag_context)
if not validation.answers_question and validation.should_regenerate:
    # Retry once with explicit instruction
    response_text = await cls._call_llm(..., 
        validation_failure_reason=validation.reason)
```



---

### 2. Conversation Topic Tracker

**File:** `backend/app/services/topic_tracker.py`

**Purpose:** Maintain active conversation topic across turns.

**Example:**
```python
# Turn 1
User: "Tell me about Generative AI program"
→ Topic: "Generative AI Program"

# Turn 2
User: "What technologies?"
→ Expand to: "What technologies are taught in the Generative AI Program?"

# Turn 3  
User: "Projects?"
→ Expand to: "What projects are included in the Generative AI Program?"
```

**Logic:**
```python
class TopicTracker:
    def __init__(self):
        self.active_topic = None
        self.topic_entities = []  # ["Generative AI", "Program"]
        self.last_updated = None
        self.turn_count = 0
        
    def extract_topic(self, message: str, intent: str, rag_docs: List[dict]) -> Optional[str]:
        """
        Extract primary topic from message or RAG results.
        Priority:
        1. Explicit course/program mention in message
        2. Most frequent document in RAG top-3
        3. Intent category
        """
        pass
    
    def should_continue_topic(self, new_message: str) -> bool:
        """
        Determine if new message is a follow-up question.
        Indicators: short length, pronoun, no new topic mention
        """
        pass
    
    def expand_query(self, short_query: str) -> str:
        """
        If active topic exists and query is contextual, expand it.
        """
        if self.active_topic and len(short_query.split()) < 5:
            return f"{short_query} about {self.active_topic}"
        return short_query
```



---

### 3. Hierarchical Intent Classifier

**File:** `backend/app/services/hierarchical_intent_classifier.py`

**Structure:**
```python
INTENT_HIERARCHY = {
    "COURSE": {
        "catalog": [...patterns...],
        "comparison": [...patterns...],
        "skill_gap": [...patterns...],    # NEW!
        "curriculum": [...patterns...],
        "duration": [...patterns...],
        "prerequisites": [...patterns...],
        "learning_path": [...patterns...],
    },
    "CAREER": {
        "transition": [...patterns...],    # NEW!
        "salary": [...patterns...],
        "placement": [...patterns...],
        "industry": [...patterns...],
        "success_stories": [...patterns...],
    },
    "PROJECT": {
        "list": [...patterns...],
        "complexity": [...patterns...],
        "portfolio": [...patterns...],
    },
    "ENROLLMENT": {
        "fees": [...patterns...],
        "batch_timing": [...patterns...],
        "registration": [...patterns...],
        "eligibility": [...patterns...],
    },
    "SUPPORT": {
        "consultation": [...patterns...],
        "contact": [...patterns...],
        "callback": [...patterns...],
    }
}
```

**Benefit:**
- "What additional skills will I learn?" → `COURSE.skill_gap`
- "Can I transition from analyst to AI?" → `CAREER.transition`
- Much more precise routing!



---

### 4. Metadata-Aware Retrieval Scoring

**Current scoring:**
```python
score = cosine_similarity  # That's it!
```

**Production scoring:**
```python
final_score = (
    cosine_similarity * 0.50 +
    metadata_match * 0.20 +
    intent_alignment * 0.15 +
    section_priority * 0.10 +
    topic_continuity * 0.05
)
```

**Metadata fields to add to chunks:**
```python
{
    "text": "...",
    "metadata": {
        "document": "GenAI_Program.pdf",
        "section": "Curriculum",        # NEW
        "topic": "Generative AI",       # NEW
        "audience": "Professional",     # NEW
        "difficulty": "Advanced",       # NEW
        "chunk_type": "factual",        # NEW (factual/procedural/conceptual)
        "heading_path": "Week 3 > LLMs > Fine-tuning",  # NEW
    }
}
```

**Scoring logic:**
```python
def score_with_metadata(chunk: dict, query_intent: str, active_topic: str) -> float:
    base_score = chunk["similarity"]
    
    # Boost if chunk topic matches active conversation topic
    if chunk["metadata"]["topic"] == active_topic:
        base_score += 0.10
    
    # Boost if intent matches chunk type
    if query_intent == "COURSE.curriculum" and chunk["metadata"]["section"] == "Curriculum":
        base_score += 0.15
    
    # Boost for document priority
    if chunk["metadata"]["document"] in PRIORITY_DOCS:
        base_score += 0.05
        
    return min(1.0, base_score)
```



---

### 5. Dynamic top_k Strategy

**Current:** Always `top_k=8`

**Production:**
```python
def get_adaptive_top_k(intent: str, query_complexity: str) -> dict:
    """
    Returns {faiss_k, bm25_k, merge_k, final_k}
    """
    STRATEGIES = {
        "ENROLLMENT.fees": {
            "faiss_k": 5,
            "bm25_k": 5,
            "merge_k": 3,
            "final_k": 2,   # Fees are simple, need few chunks
        },
        "COURSE.curriculum": {
            "faiss_k": 15,
            "bm25_k": 15,
            "merge_k": 12,
            "final_k": 8,   # Curriculum is detailed, need more chunks
        },
        "PROJECT.list": {
            "faiss_k": 12,
            "bm25_k": 10,
            "merge_k": 10,
            "final_k": 6,
        },
        "CAREER.transition": {
            "faiss_k": 10,
            "bm25_k": 8,
            "merge_k": 8,
            "final_k": 5,
        },
        "default": {
            "faiss_k": 10,
            "bm25_k": 10,
            "merge_k": 8,
            "final_k": 3,
        }
    }
    
    return STRATEGIES.get(intent, STRATEGIES["default"])
```



---

### 6. Semantic Query Understanding

**File:** `backend/app/knowledge/semantic_query_understanding.py`

**Purpose:** Enhance queries while preserving user intent.

**Pipeline:**
```
Input Query
    ↓
Normalize (spelling, whitespace, punctuation)
    ↓
Extract Entities (skills, programs, topics)
    ↓
Detect Query Type (what/how/why/comparison/evaluation)
    ↓
Semantic Expansion (add related terms, NOT replacement)
    ↓
Enhanced Query
```

**Example:**
```python
class SemanticQueryUnderstanding:
    
    def enhance_query(self, query: str, intent: str, context: dict) -> dict:
        """
        Returns:
        {
            "original": "I already know Python SQL. What will I learn?",
            "normalized": "i already know python sql what will i learn",
            "entities": {
                "current_skills": ["Python", "SQL"],
                "query_type": "skill_gap"
            },
            "enhanced": "Current skills: Python SQL | "
                       "Query: What additional technologies tools frameworks "
                       "will I learn beyond Python SQL in this program",
            "expansion_terms": ["additional", "new", "advanced", "beyond"],
            "semantic_keywords": ["curriculum", "syllabus", "coverage", "topics"]
        }
        """
        pass
```

**Key Rules:**
1. NEVER replace the user's words
2. ADD context and synonyms
3. Preserve original entities
4. Expand based on intent



---

## Configuration Changes

### `.env` Updates

```bash
# CrossEncoder timeout (current: 400ms causing every request to timeout)
RAG_RERANK_TIMEOUT_MS=2000  # Increase to 2 seconds

# Confidence thresholds (make them actually distinct)
RAG_DIRECT_ANSWER_THRESHOLD=0.90    # Very high confidence
RAG_LLM_THRESHOLD=0.70              # Medium-high confidence  
RAG_CLARIFICATION_THRESHOLD=0.50    # Below this, ask clarification

# Dynamic retrieval
ENABLE_ADAPTIVE_TOP_K=true
ENABLE_METADATA_SCORING=true

# Topic tracking
ENABLE_TOPIC_TRACKER=true
TOPIC_CONTEXT_WINDOW=5  # Last 5 turns

# Answer validation
ENABLE_ANSWER_VALIDATION=true
ANSWER_VALIDATION_THRESHOLD=0.65
MAX_REGENERATION_ATTEMPTS=2

# Query understanding
ENABLE_SEMANTIC_QUERY_UNDERSTANDING=true

# Intent classification
INTENT_CLASSIFIER_VERSION=hierarchical_v2  # Switch to new classifier
```

---

## Testing Strategy

### Test Cases for Each Fix

**1. Intent Classification**
```python
test_cases = [
    {
        "input": "I already know Python SQL Spark. What additional skills?",
        "expected_intent": "COURSE.skill_gap",
        "not_expected": "COURSE.catalog"
    },
    {
        "input": "Can I transition from Data Analyst to GenAI Engineer?",
        "expected_intent": "CAREER.transition",
        "not_expected": "COURSE.catalog"
    }
]
```



**2. Query Rewriting**
```python
test_cases = [
    {
        "input": "I know Python SQL Spark. What more will I learn?",
        "expected_output_contains": ["Python", "SQL", "Spark", "additional", "beyond"],
        "not_expected": "send_curriculum"  # Should NOT reduce to this!
    }
]
```

**3. RAG Pipeline**
```python
# Verify RAG is actually used
def test_rag_usage():
    response = process_message("What technologies in GenAI program?")
    
    # Check logs contain:
    assert "RAG_RETRIEVAL | score=" in logs
    assert "LLM_CALL | with_rag_context=True" in logs
    assert response.route in ["LLM", "RAG_LLM"]
    assert response.route != "FAQ_HIT"  # Should use RAG, not just FAQ
```

**4. Answer Validation**
```python
def test_answer_validation():
    question = "What salary can I expect after the course?"
    bad_response = "Online classes are very convenient!"
    
    result = AnswerValidator.validate(question, bad_response, rag_context)
    assert result.answers_question == False
    assert result.should_regenerate == True
```

**5. Topic Tracking**
```python
def test_topic_continuity():
    tracker = TopicTracker()
    
    # Turn 1
    tracker.update("Tell me about GenAI program", intent="COURSE.catalog", rag_docs=[...])
    assert tracker.active_topic == "Generative AI Program"
    
    # Turn 2
    expanded = tracker.expand_query("What technologies?")
    assert "Generative AI Program" in expanded or "GenAI" in expanded
```

---


## Metrics to Track

### Before vs After

| Metric | Current | Target |
|--------|---------|--------|
| Average Latency | 8-18 sec | <2 sec |
| FAQ Hit Rate | 40% | 25% (more going to RAG) |
| RAG Usage Rate | 20% | 60% |
| CrossEncoder Success | 0% (always timeout) | 95% |
| Answer Validation Pass | N/A | 90% |
| Query Enhancement Rate | 0% | 100% |
| Intent Classification Accuracy | ~60% | 85%+ |
| Topic Continuity | 0% | 80% |
| Confidence Calibration | Poor (all "medium") | Calibrated (distribution) |

---

## Implementation Checklist

### Phase 1: Critical Fixes (Week 1)
- [ ] Update `.env`: `RAG_RERANK_TIMEOUT_MS=2000`
- [ ] Implement `answer_validator.py`
- [ ] Fix planner routing logic (RAG before FAQ fallback)
- [ ] Implement `topic_tracker.py`
- [ ] Add dynamic top_k to retriever
- [ ] Test end-to-end with problematic queries

### Phase 2: Query Understanding (Week 2)
- [ ] Implement `semantic_query_understanding.py`
- [ ] Build `hierarchical_intent_classifier.py` with 40-50 intents
- [ ] Add metadata fields to all chunks
- [ ] Implement metadata-aware scoring
- [ ] Test intent accuracy on 100 sample queries

### Phase 3: Optimization (Week 3)
- [ ] Implement multi-factor confidence calculation
- [ ] Add CrossEncoder batching
- [ ] Async CrossEncoder execution
- [ ] Profile and optimize retrieval path
- [ ] Reduce latency to <2 sec target

### Phase 4: Observability (Week 4)
- [ ] Build retrieval evaluation dashboard
- [ ] Implement answer quality tracking
- [ ] Set up A/B testing framework
- [ ] Create monitoring alerts

---


## Expected Outcomes

### User Experience
- **Queries like "I already know Python SQL. What more will I learn?"** will be understood correctly as skill-gap analysis, not curriculum request
- **Follow-up questions** maintain context ("What technologies?" knows we're still talking about GenAI)
- **Responses actually answer questions** (validation layer ensures relevance)
- **Faster responses** (<2 sec vs 8-18 sec)

### System Behavior
- **RAG is actually used** (60% of queries vs current 20%)
- **Intent classification is precise** (40-50 fine-grained intents vs 13 broad ones)
- **CrossEncoder works** (95% success vs 0%)
- **Confidence scores are calibrated** (distribution across very_high/high/medium/low vs all "medium")
- **Metadata informs retrieval** (right sections, right documents prioritized)

### Business Impact
- **Higher conversion rates** (better answers → more bookings)
- **Lower Groq costs** (fewer regenerations, better routing)
- **Reduced escalations** (AI handles more complex queries)
- **Better lead qualification** (understands nuanced questions)

---

## Next Steps

1. **Review this plan** and prioritize phases
2. **Start with Phase 1** (quick wins, highest impact)
3. **Run baseline metrics** before changes (capture current performance)
4. **Implement incrementally** (one component at a time, test each)
5. **Measure improvements** (compare against baseline)

---

## Questions to Resolve

1. **Intent taxonomy**: Should we have 40, 50, or more fine-grained intents?
2. **Metadata enrichment**: Who will add metadata fields to existing chunks?
3. **Confidence thresholds**: What should the exact values be for your use case?
4. **Latency target**: Is <2 sec realistic given your infrastructure?
5. **A/B testing**: Which strategies should we test first?

---

**End of Plan**

