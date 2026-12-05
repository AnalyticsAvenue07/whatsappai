# Implementation Checklist

## ✅ Phase 1: Critical Fixes (Week 1)

### Day 1: CrossEncoder & Answer Validation

- [ ] **Fix 1: CrossEncoder Timeout (5 min)**
  - [ ] Edit `.env`: Change `RAG_RERANK_TIMEOUT_MS=400` to `2000`
  - [ ] Restart backend: `docker-compose restart`
  - [ ] Test: Check logs for `RERANK_SUCCESS` instead of `RERANK_TIMEOUT`
  - [ ] Expected: 0% → 95% success rate

- [ ] **Fix 2: Answer Validation (15 min)**
  - [ ] Copy `answer_validator.py` to `backend/app/services/`
  - [ ] Edit `ai_gateway.py`: Add answer validation step after grounding validation
  - [ ] Test: Send query and check for `ANSWER_VALIDATION` logs
  - [ ] Expected: Bad responses regenerated or blocked

### Day 2: Query Processing

- [ ] **Fix 3: Query Rewriter (15 min)**
  - [ ] Edit `query_rewriter.py`: Change threshold from 5 to 3 words
  - [ ] Preserve semantic meaning, only rewrite very short queries
  - [ ] Test: Complex queries maintain original words
  - [ ] Expected: "I know Python SQL" NOT converted to "send_curriculum"

- [ ] **Fix 4: Planner Routing (20 min)**
  - [ ] Edit `planner.py`: Update priority order
  - [ ] FAQ only for confidence >0.95
  - [ ] Lower RAG threshold from 0.75 to 0.70
  - [ ] Cache has lower priority than RAG
  - [ ] Test: Check planner logs for `RAG` route increase
  - [ ] Expected: 20% → 60%+ RAG utilization



### Day 3: Dynamic Retrieval

- [ ] **Fix 5: Dynamic top_k (30 min)**
  - [ ] Edit `retriever.py`: Add `_get_adaptive_top_k()` method
  - [ ] Update `search_async()` to use adaptive strategy
  - [ ] Pass intent parameter from `knowledge_service.py`
  - [ ] Test: Check logs for different top_k values
  - [ ] Expected: Simple queries top_k=5, complex queries top_k=15

### Day 4-5: Testing & Validation

- [ ] **Run Test Suite**
  - [ ] Execute: `python backend/test_critical_fixes.py`
  - [ ] All 6 tests should pass
  - [ ] Fix any failures before proceeding

- [ ] **Manual Testing**
  - [ ] Test: "I know Python SQL. What more will I learn?"
  - [ ] Verify: Response mentions "additional" technologies
  - [ ] Test: "What technologies?" after "Tell me about GenAI"
  - [ ] Verify: Context maintained
  - [ ] Test: "What are the fees?"
  - [ ] Verify: Fast response, top_k=5 in logs

- [ ] **Monitor Metrics (24 hours)**
  - [ ] CrossEncoder success rate
  - [ ] RAG utilization rate
  - [ ] Average latency
  - [ ] Answer validation pass rate
  - [ ] User feedback/escalations

---

## ✅ Phase 2: Query Understanding (Week 2)

### Day 1-2: Hierarchical Intent Classifier

- [ ] **Create new classifier**
  - [ ] File: `backend/app/services/hierarchical_intent_classifier.py`
  - [ ] Define 40-50 fine-grained intents in hierarchy
  - [ ] Implement `classify()` method
  - [ ] Add confidence scoring

- [ ] **Intent categories to implement:**
  - [ ] COURSE: catalog, comparison, skill_gap, prerequisites, curriculum, duration
  - [ ] CAREER: transition, salary, placement, industry, success_stories
  - [ ] PROJECT: list, complexity, portfolio
  - [ ] ENROLLMENT: fees, batch_timing, registration, eligibility
  - [ ] SUPPORT: consultation, contact, callback

- [ ] **Integration**
  - [ ] Update `ai_gateway.py` to use new classifier
  - [ ] Test on 100 sample queries
  - [ ] Target: 85%+ accuracy



### Day 3-4: Semantic Query Understanding

- [ ] **Create semantic query enhancer**
  - [ ] File: `backend/app/knowledge/semantic_query_understanding.py`
  - [ ] Implement entity extraction
  - [ ] Implement query type detection
  - [ ] Implement semantic expansion (NOT replacement!)

- [ ] **Integration**
  - [ ] Replace current `query_rewriter.py` logic
  - [ ] Test preservation of original meaning
  - [ ] Validate expansion quality

### Day 5: Topic Tracker

- [ ] **Create topic tracker**
  - [ ] File: `backend/app/services/topic_tracker.py`
  - [ ] Implement topic extraction from messages and RAG
  - [ ] Implement context maintenance across turns
  - [ ] Implement query expansion for contextual questions

- [ ] **Integration**
  - [ ] Add to `ai_gateway.py` pipeline
  - [ ] Store in lead memory
  - [ ] Test multi-turn conversations

---

## ✅ Phase 3: Optimization (Week 3)

### Day 1-2: Metadata Enrichment

- [ ] **Add metadata fields to chunks**
  - [ ] section: Curriculum, Projects, Placement, etc.
  - [ ] topic: Generative AI, Data Science, ML, etc.
  - [ ] audience: Fresher, Professional, Non-IT
  - [ ] difficulty: Beginner, Intermediate, Advanced
  - [ ] chunk_type: factual, procedural, conceptual
  - [ ] heading_path: Full heading hierarchy

- [ ] **Rebuild vector stores with metadata**
  - [ ] Run embedding generation with new metadata
  - [ ] Verify all chunks have metadata
  - [ ] Test retrieval with metadata filters



### Day 3: Metadata-Aware Scoring

- [ ] **Implement scoring enhancements**
  - [ ] File: `backend/app/knowledge/metadata_scorer.py`
  - [ ] Topic match bonus
  - [ ] Intent alignment bonus
  - [ ] Section priority bonus
  - [ ] Conversation topic continuity bonus

- [ ] **Integration**
  - [ ] Update `retriever.py` to use metadata scoring
  - [ ] Test: Verify better ranking
  - [ ] Target: +10-15% retrieval precision

### Day 4-5: CrossEncoder & Latency Optimization

- [ ] **CrossEncoder optimization**
  - [ ] Implement batching (process multiple chunks at once)
  - [ ] Implement async execution
  - [ ] Add model caching
  - [ ] Profile performance

- [ ] **Latency optimization**
  - [ ] Profile entire pipeline with timestamps
  - [ ] Identify bottlenecks
  - [ ] Optimize parallel execution
  - [ ] Target: <2 sec P95 latency

- [ ] **Confidence calibration**
  - [ ] Implement multi-factor confidence scoring
  - [ ] Very High (>0.88), High (0.75-0.88), Medium (0.60-0.75), etc.
  - [ ] Test distribution
  - [ ] Adjust thresholds based on performance

---

## ✅ Phase 4: Observability (Week 4)

### Day 1-2: Evaluation Framework

- [ ] **Build retrieval evaluation**
  - [ ] File: `backend/app/knowledge/evaluation.py`
  - [ ] Implement Recall@K calculation
  - [ ] Implement MRR (Mean Reciprocal Rank)
  - [ ] Implement NDCG (Normalized Discounted Cumulative Gain)
  - [ ] Create test dataset with ground truth

- [ ] **Grounding evaluation**
  - [ ] Track grounding ratio distribution
  - [ ] Identify common grounding failures
  - [ ] Create alerts for low grounding



### Day 3-4: Monitoring Dashboard

- [ ] **Answer quality tracking**
  - [ ] Track validation pass/fail rates
  - [ ] Track grounding ratios
  - [ ] Track quality scores
  - [ ] Track regeneration frequency

- [ ] **Performance monitoring**
  - [ ] Latency metrics (P50, P95, P99)
  - [ ] Component-level latency breakdown
  - [ ] CrossEncoder performance
  - [ ] Cache hit rates

- [ ] **Business metrics**
  - [ ] Conversion rate tracking
  - [ ] Escalation rate
  - [ ] User satisfaction indicators
  - [ ] Cost per conversation

### Day 5: A/B Testing Framework

- [ ] **Setup A/B testing**
  - [ ] Test different confidence thresholds
  - [ ] Test different top_k strategies
  - [ ] Test prompt variants
  - [ ] Track performance of each variant

- [ ] **Analysis & reporting**
  - [ ] Compare variant performance
  - [ ] Statistical significance testing
  - [ ] Document winning strategies
  - [ ] Implement winners in production

---

## 🎯 Success Criteria

### Phase 1 (Week 1)
- [x] CrossEncoder success >90%
- [x] RAG utilization >50%
- [x] Answer validation active
- [x] Latency <3 sec
- [x] Query meaning preserved

### Phase 2 (Week 2)
- [ ] Intent accuracy >85%
- [ ] Topic continuity >80%
- [ ] Query enhancement >95%
- [ ] Context maintained across turns

### Phase 3 (Week 3)
- [ ] Metadata scoring active
- [ ] Confidence calibrated
- [ ] Latency <2 sec
- [ ] Retrieval precision +15%

### Phase 4 (Week 4)
- [ ] Evaluation dashboard live
- [ ] A/B testing framework active
- [ ] Monitoring alerts configured
- [ ] Documentation complete

---

## 📊 Weekly Review Meetings

### Week 1 Review
- [ ] Demo quick fixes working
- [ ] Show test results
- [ ] Present metrics improvement
- [ ] Discuss Phase 2 priorities

### Week 2 Review
- [ ] Demo hierarchical intents
- [ ] Show topic continuity working
- [ ] Review query understanding quality
- [ ] Plan Phase 3 optimization

### Week 3 Review
- [ ] Show latency improvements
- [ ] Demo metadata-aware retrieval
- [ ] Review confidence calibration
- [ ] Plan Phase 4 observability

### Week 4 Review
- [ ] Demo evaluation dashboard
- [ ] Show A/B testing results
- [ ] Review overall improvements
- [ ] Plan ongoing optimization

---

## 🔧 Rollback Plan

If issues arise:

### Quick Rollback
- [ ] Revert `.env` changes
- [ ] Comment out new validation code
- [ ] Restart services
- [ ] Monitor logs

### Gradual Rollback
- [ ] Disable one fix at a time
- [ ] Identify problematic component
- [ ] Fix and re-enable
- [ ] Continue implementation

---

## 📝 Documentation Updates

As you implement:

- [ ] Update API documentation
- [ ] Document new configuration options
- [ ] Create runbooks for common issues
- [ ] Update troubleshooting guides
- [ ] Document metrics and KPIs

---

## ✅ Final Verification

Before considering implementation complete:

- [ ] All tests passing
- [ ] Latency targets met
- [ ] Quality targets met
- [ ] Documentation updated
- [ ] Team trained on new features
- [ ] Monitoring in place
- [ ] Rollback plan tested
- [ ] Production deployment successful

---

**Pro Tip:** Check off items as you complete them. Use this as your daily/weekly tracker throughout the 4-week implementation.
