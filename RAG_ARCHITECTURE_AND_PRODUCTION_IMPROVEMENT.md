# RAG Architecture, Agents, Orchestration, and Production-Grade Improvement Plan

**System:** Analytics Avenue WhatsApp / CRM AI assistant (Avy)  
**Codebase version observed:** Knowledge index `7.2.0-retrieval-remediated`  
**Primary code:** `backend/app/knowledge/*`, `backend/app/services/langgraph_orchestrator.py`, `backend/app/services/agent_state.py`

This document explains what RAG architecture is used, how each stage actually works in this repo, which agents exist and why, how LangGraph orchestrates them, why answers today are only **partially correct**, and what must change to reach production-grade “ask anything in domain, get a complete verified answer.”

---

## 1. What architecture is actually used

This is **not** a simple “embed question → top-k chunks → LLM” RAG.

It is a **hybrid, multi-layer, agent-orchestrated RAG system** with a **structured knowledge overlay**:

| Layer | Pattern in this project | Purpose |
|---|---|---|
| Ingestion | PDF load → parse → semantic chunk → embed → FAISS persist | Build a searchable knowledge index from the Knowledge Base |
| Sparse retrieval | BM25 over chunk text | Catch exact terms (fees, EMI, mentor names, SQL) that dense search misses |
| Dense retrieval | FAISS `IndexFlatIP` + BGE-M3 embeddings | Semantic similarity (curriculum vs “what will I learn”) |
| Fusion | Reciprocal Rank Fusion (RRF, k=60) | Combine FAISS + BM25 without mixing incompatible score scales |
| Rerank | BGE CrossEncoder (`bge-reranker-base`) | Re-score query–chunk pairs for relevance |
| Structured overlay | Canonical Fact / FAQ / Mentor / Project registries | Bypass RAG for high-stakes facts (location, identity, known FAQs) |
| Planning | Query planner + requirement decomposition | Split compound questions into atomic needs (R1, R2, …) |
| Generation | Groq LLM with evidence-bound prompts | Write customer-facing WhatsApp text from selected evidence |
| Control | LangGraph StateGraph + QA gates | Route, validate, retry, fallback, format, deliver |

**Architecture name (accurate):** *Hybrid dense+sparse RAG with canonical-fact overlay, requirement-first planning, and LangGraph multi-agent orchestration.*

There is **no** remote vector DB (Pinecone / Qdrant / Weaviate). The store is **local FAISS** on disk under `backend/knowledge_store/{collection}_index/`.

```
Inbound message (WhatsApp / chat)
        │
        ▼
LangGraph main graph (policy → conversation → intent → memory)
        │
        ├── greeting / identity / exact FAQ / cache  → skip RAG
        ├── sales / escalation subgraphs             → skip RAG
        └── information subgraph (true RAG path)
                │
                ▼
        Canonical FAQ/fact match? ──yes──► emit deterministic answer
                │ no
                ▼
        Query rewrite + synonym expand
                │
                ▼
        Embed query (BGE-M3) ──► FAISS (dense)
        Tokenize query        ──► BM25 (sparse)
                │
                ▼
        RRF fusion + authority + metadata
                │
                ▼
        CrossEncoder rerank (top 3–4)
                │
                ▼
        Evidence selector + coverage / answerability
                │
                ▼
        PromptBuilder + LLM generate
                │
                ▼
        QA gates (grounding, coverage, quality)
                │
                ▼
        Formatter → WhatsApp / email
```

---

## 2. How RAG is used in this product

RAG is used as the **informational brain** of Avy: course syllabus, projects, placements, fees policy, mentors, location, company identity, and technical explanations.

It is **not** used for:

- Greetings and acknowledgements (hardcoded fast paths)
- Prompt-injection / identity attacks (policy agent)
- Discount negotiation, complaints, legal, refunds (handoff / escalation)
- Consultation booking (sales subgraph)

That split is intentional: RAG is for **facts from documents + registries**. Conversation control is for **sales process and safety**.

The live retrieval entry point is:

- Agent: `retriever_agent` in `langgraph_orchestrator.py`
- Service: `EnterpriseKnowledgeService.retrieve_context_async()` in `knowledge_service.py`

Collections (from `knowledge_registry.json`):

| Collection | Folder | Chunking declared | Typical content |
|---|---|---|---|
| `organization` | Organisation Details | hierarchical | Brochure / website knowledge |
| `faq` | Faq | faq_independent | FAQ Q&A pairs (kept atomic) |
| `email` | Email Template | email_template | Email templates |
| `whatsapp` | Whatsapp Template | whatsapp_template | WhatsApp templates |

Most conversational answers search **`faq` + `organization`**. Templates exist for outbound copy, not as the primary Q&A index.

---

## 3. Chunking — techniques used and how they work

Implementation: `backend/app/knowledge/chunker.py` (`SemanticChunker`).

### 3.1 Pipeline before chunking

1. **Load** (`loader.py`): PDF safety checks (15 MB cap, readable, not password-locked), MD5 hashes for rebuild detection.
2. **Parse** (`parser.py`): Category-specific extraction:
   - Organization: brochure page-by-page + heading structure; website noise (testimonials, nav, newsletter) stripped.
   - FAQ: keep Q&A blocks as independent units.
3. **Chunk** (`chunker.py`): Convert parsed sections into embedding units with metadata.

### 3.2 Chunking techniques in use

**A. Semantic / sentence-boundary splitting (not naive character windows)**

`_split_into_semantic_chunks` splits on sentence terminals (`[.!?]`) and newlines, then packs sentences until ~**180 words**, with ~**25-word sentence overlap** (~10–15%).

Why: arbitrary 500-character cuts split “Phase 2 includes X. Phase 3 includes Y.” into two incomplete facts. Sentence packing keeps a claim together.

**B. Atomic FAQ preservation**

If text starts with `Topic / Inquiry:` or `Question:`, or metadata type is `faq`, the whole Q&A is **one chunk**. Overlap is 0. This is **document-structure-aware chunking**.

Why: splitting “Q: What is the fee? A: …” would put the question in one vector and the answer in another. Retrieval would match the question and miss the answer.

**C. Contextual header enrichment (late-interaction style context, not HyDE)**

Each chunk stores:

- `text`: clean body shown to the customer / LLM
- `embed_text`: `Program | Content-Type | Topic | Section` header **prepended** for embedding only

Example embed text:

```
Program: Data Analytics | Content-Type: Fees | Topic: Fees | Section: Enrollment
The program fee is ...
```

Why: dense models otherwise treat “Chennai” in an address the same as “Chennai meetup.” The header injects **structural bias** into the vector without polluting the displayed answer.

**D. Topic tagging with regex configs**

`TOPIC_CONFIGS` maps python, sql, power_bi, spark, ML, GenAI, projects, fees, location, etc. First matching topic becomes `subcategory` / keywords / technologies / `course_module`.

Why: later retrieval can boost metadata match for intent `TECHNICAL.sql` vs a generic brochure intro.

**E. Source authority scoring at ingest**

Approximate authority:

- vs_major files → 95
- website → 80
- brochure → 70
- FAQ → 70 (unless metadata overrides)

This is **not** a ranking model. It is a **static trust prior** used during RRF merge (25% of combined score).

**F. Entity / program normalization**

`EntityNormalizer.normalize_program` stamps `program` and `program_slug` so later filters can scope “data engineering” vs “data analytics.”

### 3.3 Chunking gaps that cause partial answers

1. **Registry vs code mismatch:** registry says organization max_tokens 350 / overlap 20; chunker hardcodes **180 words / 25 overlap**. Config is documentation, not runtime.
2. **Regex topic tagging is brittle:** “What all will you teach?” may not match `curriculum` patterns, so the chunk is tagged `general`.
3. **Page-level brochure chunks** can still be mixed (fees + placement + testimonials leftover) if parser grouping is coarse.
4. **No parent-child / hierarchical index:** child chunks are not linked back to a full “Phase 1–3 syllabus” parent document at query time except a light header in `EvidenceSelector.expand_parent_context`.
5. **No table-aware chunking:** fee tables, mentor lists, and project catalogues in PDFs often become flattened prose. Entity-set questions then retrieve a generic intro instead of the full list.

---

## 4. Embedding — techniques used and how they work

Implementation: `backend/app/knowledge/embedding_service.py`.

| Setting | Value |
|---|---|
| Model | `BAAI/bge-m3` via SentenceTransformers |
| Dimension | 1024 |
| Max sequence length | 512 tokens |
| Normalization | L2 (`normalize_embeddings=True`) so inner product = cosine |
| Device | CUDA if available, else CPU |
| Query instruction (BGE) | `Represent this sentence for searching relevant passages: {query}` |
| Document instruction | no BGE prefix; E5 models would use `passage:` |
| Batch size | 64 |
| Loading | singleton + thread lock; prefer local HF cache |

### 4.1 Techniques

**Asymmetric embedding.** Queries and documents are formatted differently. BGE was trained that way: a short question should sit near a longer passage, not near another question.

**Normalized IndexFlatIP.** FAISS uses inner product on unit vectors = cosine similarity. No HNSW/IVF. Search is **exact**, good for a small corpus (thousands of chunks), slower if the index grows huge.

**Empty-query guard.** Blank text returns a zero vector so FAISS does not crash, but those queries will not retrieve well.

### 4.2 Embedding gaps

1. **512-token truncation:** a 180-word chunk + header is usually fine; long FAQ dumps and brochure pages can be truncated, losing the actual answer at the tail.
2. **Single vector per chunk:** BGE-M3 supports multi-vector / sparse signals; this project uses **dense-only** from the model, then a **separate BM25**. That is good, but not full BGE-M3 hybrid.
3. **No query-time HyDE** (hypothetical document embeddings). Short user texts (“fees?”, “mentors?”) remain short even after synonym expand.
4. **Same model for cache lookup and retrieval.** Semantic cache at 0.95 cosine can return a **wrong previous answer** if two questions are close (“fee” vs “EMI discount”).

---

## 5. Retrieval — techniques used and how they work

Implementation: `retriever.py` (`HybridRetriever`, `BM25Retriever`), plus `knowledge_service.py` orchestration.

### 5.1 Step-by-step retrieval

**1. Query rewrite (`query_rewriter.py`)**

- Spell map (`fess` → `fee`, `syabllus` → `syllabus`)
- Synonym expansion via `SemanticQueryUnderstanding`
- Follow-up resolution: “yes” / “tell me more” becomes “Tell me about {active_topic}”
- LLM rewriter is **off by default** (`ENABLE_LLM_QUERY_REWRITER`)

**2. Multi-query expansion (`multi_query.py`)**

- Original query
- Synonym-augmented query (`fee` + `cost`, `price`)
- Noun-phrase query (strip “what is / tell me”)

This is **rule-based**, not LLM-generated sub-questions.

**3. Retrieval plan (`knowledge_service._build_retrieval_plan`)**

Chooses collections, content type, and metadata filters from intent (fees → faq+organization, technical → organization+faq, location → canonical).

**4. Canonical overlay (runs BEFORE vectors)**

`CanonicalFactResolutionEngine.match_canonical_faq` plus hard-coded location / company / project / mentor paths. If it hits, **FAISS is skipped**. This is why some questions look “perfect” and others look “RAG-ish.”

**5. Parallel dense + sparse**

- FAISS: `vector_store.search(query_embedding, top_k=faiss_k)`
- BM25: Okapi BM25 (`k1=1.5`, `b=0.75`), stopwords stripped, tokens `[a-z0-9_+-]+`

Dynamic top-k examples:

- technical / SQL / Python / Power BI → FAISS 8, BM25 8, merge 6
- projects → 12 / 12 / 10
- curriculum → 10 / 10 / 8
- fees / location → 4 / 4 / 4

**6. Reciprocal Rank Fusion**

For each candidate:

```
dense_rrf  = 0.65 / (60 + faiss_rank)
sparse_rrf = 0.35 / (60 + bm25_rank)
combined   = 0.60 * normalized_rrf + 0.25 * source_authority + 0.15 * metadata_intent_match
```

Chunks below `RAG_CHUNK_MIN_SCORE` (default 0.30) are dropped.

**7. Diversity**

- Max **3 chunks per source document**
- Jaccard word overlap > 0.70 treated as near-duplicate

**8. CrossEncoder rerank (`reranker.py`)**

`BAAI/bge-reranker-base`, max length 256, timeout ~2.5s, pair scoring `(query, chunk)`. Calibrated confidence mixes top-1 score, second-candidate bonus, and authority.

**9. Context build (`context_builder.py`)**

- Drop chunks below min_score (~0.45–0.505 depending on call site)
- Strip section headings
- Dedup Jaccard > 0.85
- Pack ~450 words with a min_chunks floor so complementary chunks are not all discarded

**10. Evidence selection (`evidence_selector.py`)**

Dedup (hash + Jaccard 0.80), parent header attach, answer-type constraints, support status: FULLY_SUPPORTED / PARTIAL / CONFLICTING / INSUFFICIENT.

**11. Answerability gate (`knowledge_service`)**

States: ANSWERABLE, PARTIALLY_ANSWERABLE, INSUFFICIENT_EVIDENCE, CONFLICTING_EVIDENCE, OUT_OF_DOMAIN, ABSTAIN.

**12. Adaptive second pass**

If evidence is insufficient on attempt 1, `retriever_agent` re-queries with `resolved_query.expanded_query`.

### 5.2 Retrieval techniques — what each is for

| Technique | What it solves | Failure mode if used alone |
|---|---|---|
| Dense FAISS | Paraphrase (“how long is the program” ≈ duration) | Misses rare keywords (mentor names, EMI) |
| BM25 | Exact tokens | Misses semantic paraphrases |
| RRF | Merge without score calibration | Still ranks “about the topic” not “answers the question” |
| Metadata filters | Program / content_type scoping | Over-filter if tags are wrong → empty recall |
| Authority weighting | Prefer website over marketing | High-authority generic intro can beat the specific answer |
| CrossEncoder | Better relevance than cosine | Measures topical proximity, **not completeness** |
| Multi-query | Cover synonyms | Still one fused list; compound questions can starve one requirement |
| Canonical overlay | Zero-hallucination facts | Regex/FAQ match can fire on the wrong intent |

---

## 6. Augmentation and generation — techniques used

### 6.1 Augmentation

“Retrieval-augmented” here means: selected chunk text is inserted into the system prompt as **VERIFIED KNOWLEDGE BASE EVIDENCE**. The user question is marked **IMMUTABLE**. Memory/history is trimmed by `TokenBudgetManager`.

`PromptBuilder` (`prompt_builder.py`) enforces:

- Answer **only** from evidence
- No invented fees, programs, placements
- WhatsApp bullets, 40–100 words target
- No JSON, no `<think>`, no `[E1]` citations in customer text
- If evidence is empty: honest handoff sentence, do not guess

That is **grounded generation**, not open-book Wikipedia style.

### 6.2 Generation paths (important)

Generation is **not always an LLM**.

| Path | When | What happens |
|---|---|---|
| Canonical emission | `hit_type` is CANONICAL_FAQ / CANONICAL_FACT | Copy registry answer; skip Groq |
| Deterministic extraction | Evidence exists but LLM gate fails | `CustomerResponseValidator.extract_deterministic_evidence_answer` stitches sentences from chunks |
| LLM generation | Evidence sufficient | Groq via circuit breaker, A/B prompt variant |
| Safe fallback | No evidence / QA failed | Generic “connect you with a consultant” |

So users sometimes get a **perfect canned FAQ**, sometimes a **lossy extract from a chunk**, sometimes a **fluent LLM rewrite of incomplete evidence**. That mix is a major reason quality feels “partially correct.”

### 6.3 Post-generation gates

- `GroundingValidator` — claims must appear in evidence
- `QuestionCoverageValidator` — required topics present in the answer
- `AnswerValidator` / `QualityGate` / `CustomerResponseValidator` — safety, formatting, leakage
- QA node can **retry generation** or route to **fallback_agent**

---

## 7. Agents involved — what they are, why they exist, how they work

Orchestration: LangGraph `StateGraph` in `langgraph_orchestrator.py`.  
State contract: `AgentState` in `agent_state.py`.  
Checkpointing: `SqlAlchemyCheckpointSaver` (conversation graph state in SQL).

These are **graph nodes**, not independent CrewAI/AutoGen processes. They share one `AgentState` dict.

### 7.1 Main graph agents

| Agent | Why it exists | How it works |
|---|---|---|
| **ai_policy_agent** | Stop jailbreaks, identity spoofing, spam before any RAG/LLM cost | Regex/identity detector; may set `early_exit` and a controlled reply |
| **conversation_manager** | Sales funnel awareness | Loads lead stage (`NEW`, discovery, etc.) from CRM |
| **intent_classification_agent** | Decide *what the user asked* | Hierarchical classifier (families + 40+ sub-intents); QueryPlanner; dialogue-state resume for “yes” after a CTA |
| **memory_agent** | Multi-turn context without polluting retrieval | Short-term history, topic tracker, pending CTA state |
| **info_subgraph** | All knowledge Q&A | Nested graph: tools → retrieve → validate → generate → QA |
| **sales_subgraph** | Buying / consultation | `sales_decision_agent` + CRM notify |
| **escalation_subgraph** | Complaints, refund, legal, fraud | `escalation_agent` + human handoff |
| **recommendation_agent** | Course recommendation (usually still routed via info for grounding) | Recommendation engine |
| **formatter_agent** | Channel-ready text | WhatsApp/email formatting; last-chance deterministic recovery; must not invent new facts |

### 7.2 Information subgraph agents (the RAG loop)

| Agent | Why | How |
|---|---|---|
| **tool_agent** | Cheap exact answers and routing | Greeting / identity / acknowledgement bypass; FAQEngine exact hit (≥0.97); OOS check (can be overruled by retrieval ≥0.25); semantic cache; maps intent → collection (`faq` vs `organization`) |
| **retriever_agent** | Fetch evidence | Calls KMS hybrid RAG; evidence selector; adaptive second pass; writes `rag_context`, `selected_evidence_ids` |
| **knowledge_validation_agent** | Do not generate on garbage | Coverage / sufficiency; one progressive re-retrieve; else fallback |
| **response_generation_agent** | Produce the answer | Canonical skip, or LLM, or deterministic extract, or safe fallback |
| **quality_assurance_agent** | Production safety | Grounding + coverage + quality; retry generate or fallback |
| **fallback_agent** | Never send an unsafe/empty message | Safe fallback copy |

### 7.3 Why so many agents instead of one function

A single `answer(query)` function cannot safely mix:

- Security
- CRM lead state
- Canonical facts
- Vector search
- LLM creativity
- WhatsApp formatting
- Human handoff

The graph **isolates failure domains**: injection never reaches the LLM; fees can take a canonical path; complaints never get a hallucinated refund policy.

The cost of that design is **state mutation complexity**. Many nodes write `response`, `final_response`, `answer_source`, `hit_type`. If two nodes disagree, the customer sees a **partial or overwritten** answer.

---

## 8. Orchestration workflow (end-to-end)

### 8.1 Main graph

```
START
  → ai_policy_agent
       ├─ early_exit (injection / spam) → formatter_agent → END
       └─ conversation_manager
            → intent_classification_agent
            → memory_agent
                 ├─ complaint/refund/legal → escalation_subgraph → formatter → END
                 ├─ consultation + buying  → sales_subgraph → formatter → END
                 └─ default informational  → info_subgraph → formatter → END
```

Course recommendation is explicitly forced onto **info_subgraph** so it stays grounded.

### 8.2 Information subgraph

```
tool_agent
  ├─ early_exit (greeting / FAQ / cache / OOS) → END (then main formatter)
  └─ retriever_agent
        → knowledge_validation_agent
             ├─ retrieve_more (first failure only) → retriever_agent
             ├─ fallback → fallback_agent → END
             └─ generate → response_generation_agent
                    → quality_assurance_agent
                         ├─ retry → response_generation_agent
                         ├─ fallback → fallback_agent → END
                         └─ end → END
```

Timeouts (approx.): tool 4.5s, retriever 5.5s, generation 14s, formatter 1.5s.

### 8.3 State that must stay consistent

Authoritative fields on `AgentState`:

- `intent_path`, `requirements`, `resolved_query`
- `retrieval_status`, `evidence_status`, `coverage_status`
- `selected_evidence_ids` / `generation_context_ids` (lineage)
- `planned_answer_source` vs `answer_source`
- `FinalResponseContract` (content + provenance)

If `planned_answer_source = CANONICAL_FAQ` but QA overwrites with `SAFE_FALLBACK`, the user gets a worse answer even though the system already knew the fact. That overwrite class of bugs is documented in forensic notes and still matches the code paths in generation/formatter recovery.

---

## 9. Why RAG feels only partially correct today

Partial correctness is not one bug. It is **several architecture mismatches stacked**.

### 9.1 The system answers “about the topic,” not “the full question”

CrossEncoder score > 0.6 means “this passage is related.” It does **not** mean:

- every requirement is present
- entity lists are complete (all mentors, all 6 projects)
- YES/NO polarity is resolved
- both halves of “curriculum **and** online/offline” are covered

A brochure intro about career transition can outrank the 5-pillar transition framework.

### 9.2 Compound questions are decomposed in planning, but retrieval is still mostly one fused list

`QueryPlanner.build_requirements` can create R1=curriculum, R2=mode. Retrieval then runs hybrid search (sometimes multi-query), **merges into one ranking**, reranks globally, and keeps top 3–4.

If R2 chunks score slightly lower, they fall off the context window. Coverage may still pass if topic regexes fail to extract R2.

### 9.3 Dual knowledge: registries vs vectors

Canonical FAQs/projects/mentors live in Python registries. PDFs live in FAISS. If a user phrasing **misses** the canonical matcher, RAG retrieves a **generic PDF sentence**. If phrasing **hits** a too-broad FAQ regex, they get the **wrong canned answer** (classic: discount/EMI mapped toward handoff instead of fee policy).

### 9.4 Chunking + authority bias

Generic high-authority website chunks (“Our mentors have 5–9 years experience…”) beat low-authority but complete named lists. Entity-set questions look answered but name **zero** mentors.

### 9.5 Aggressive gates produce “safe but empty” answers

Min scores (0.30 merge, ~0.45–0.50 context), answerability, grounding, coverage, quality, then formatter fallback. When any gate is slightly wrong, the user gets:

> I don’t have the specific verified details… let me connect you with our team.

That is safer than hallucination, but it is **not** production Q&A quality.

### 9.6 LLM is asked to be brief on incomplete evidence

Prompt says 40–100 words, WhatsApp bullets, no invention. If evidence only has “live weekend classes,” the model **cannot** legally add Phase 1–3 syllabus. The answer is fluent and grounded — and **incomplete**.

### 9.7 Fast paths and cache can skip the right pipeline

Greeting+inquiry, identity, FAQ exact match, semantic cache (≥0.95) all `early_exit`. A cached fees answer can serve an EMI question. A greeting bypass can swallow a real question if keyword detection fails.

### 9.8 Heuristic intent and coverage

`coverage_validator.extract_required_topics` is keyword lists. Unconventional wording → empty requirements → historically `complete=True` with nothing fulfilled. Even with later guards, **unrecognized requirements are invisible**.

### 9.9 Metadata filters can delete the right chunks

If `content_type=fees` is inferred but the fee paragraph was tagged `curriculum` at ingest, pre-filter drops it. BM25 never gets a chance.

---

## 10. Production-grade improvement plan

Goal: **any in-domain question receives a complete, sourced, consistent answer; out-of-domain and unsafe questions refuse cleanly.** “Perfect” in production means **measurable**, not poetic: recall, coverage, groundedness, latency SLOs, zero overwrite.

Work in this order. Later stages fail if earlier stages are wrong.

### Phase 0 — Define the contract (1 week)

1. **Golden dataset of 200–300 production questions**, not 5 demos:
   - paraphrases, typos, code-mix (Hindi-English), compound, follow-ups, entity-set (“who are all the mentors”), count (“how many projects”), YES/NO, adversarial, OOS.
2. Score **per requirement**, not BLEU:
   - Requirement coverage (all R_i present)
   - Entity recall (mentor names, project names, fee figures)
   - Grounding (no extra facts)
   - Question-answer alignment (answers *this* question)
   - Abstention correctness (should refuse vs should answer)
3. Freeze **canonical facts** as the single source of truth for: location, legal name, fee policy, program list, mentor roster, project catalogue, duration, mode.

Do not tune reranker thresholds until this dataset exists. You will overfit demos.

### Phase 1 — Knowledge architecture (highest ROI)

**1. Structured knowledge first, RAG second**

For closed-world EdTech facts, production systems treat:

- `programs`, `fees`, `mentors`, `projects`, `schedules` as **tables / JSON**
- PDFs as **explanatory prose** only

Retrieval should **join**:

```
if query needs ENTITY_SET(mentors) → return entire CANONICAL_MENTORS_REGISTRY
if query needs FEE_POLICY → return structured fee object, then optional prose
if query needs SYLLABUS(program, phase) → retrieve all chunks with those metadata tags, not top-3 globally
```

Keep FAISS for “explain Gradient Boosting” and “how does career transition work,” not for “list all mentors.”

**2. Parent-child / hierarchical chunking**

- Parent: full section (“Phase 2 Machine Learning”, 800–1500 tokens) stored for generation
- Child: 80–150 word claim windows for retrieval
- On hit, **expand to parent** (and siblings for LIST/COUNT questions)

This fixes incomplete syllabus answers.

**3. Table and list extractors at ingest**

Parse fee tables, mentor tables, project lists into JSON at PDF parse time. If extraction fails, fail the ingest job — do not silently embed a broken table.

**4. Make registry the runtime config**

`knowledge_registry.json` chunk sizes must drive `SemanticChunker`. One source of truth.

**5. Proposition / fact-level chunks**

For FAQs, store:

- `question`
- `answer`
- `atomic_claims[]` (“mode=online weekend”, “offline=Chennai monthly meetup”)

Retrieve claims, then generate. Compound questions become **claim union**, not one lucky chunk.

### Phase 2 — Query understanding (stop treating the question as one string)

**1. Always emit a QueryPlan with non-empty requirements**

If the planner cannot find requirements, **do not assume coverage=complete**. Route to a clarification or a broader retrieval mode (`BROAD_RECALL`).

**2. Per-requirement retrieval (true multi-hop / fan-out)**

```
for each requirement Ri:
    retrieve independently (hybrid + filters for Ri)
    rerank for Ri
    select evidence_ids for Ri
merge evidence by requirement, not by global score
generate only when every required Ri is SUPPORTED or explicitly PARTIAL
```

This is the single biggest fix for “teach everything **and** online/offline” and “finance projects **and** placements.”

**3. Query routing by answer type**

| Answer type | Retrieval mode |
|---|---|
| YES_NO | High-precision canonical or one authoritative chunk |
| COUNT | Structured catalogue + cardinality check |
| LIST / ENTITY_SET | Full registry dump, not top-k |
| DETAIL / EXPLANATION | Hybrid RAG + parent expansion |
| COMPOUND | Fan-out per requirement |

**4. Better rewrite for follow-ups**

Keep deterministic “yes → active topic.” Add coreference: “what about fees?” + last program entity → `fees` + `program_slug`. Do not inject unverified cities/prices.

**5. Domain embedding fine-tune (later)**

Once you have hard negatives from production logs (retrieved but unused, or used but wrong), fine-tune BGE-M3 or a smaller bi-encoder on (query, positive chunk, negative chunk). This beats threshold tweaking.

### Phase 3 — Retrieval quality

**1. Stop using reranker score as answerability**

Answerability = **requirement support**, not `top_score >= 0.60`.

**2. Hybrid fusion tuning**

Fees, names, IDs: raise BM25 weight. Conceptual curriculum: raise dense weight. Intent-calibrated fusion is already sketched; make it **per content_type**, not global 0.65/0.35.

**3. Two-stage recall**

- Stage A: high-recall (FAISS k=30, BM25 k=30, no harsh metadata filter)
- Stage B: metadata + cross-encoder + requirement filter

Current filters **before** fusion can kill recall.

**4. Cross-encoder on the requirement query, not only the raw user text**

Rerank `"finance capstone projects BFSI credit risk"` separately from `"placement support hiring partners"`.

**5. MMR for diversity across requirements, not just documents**

Max 3 chunks per PDF is not enough if all 3 are from the same *topic*. Diversify by `content_type` / requirement_id.

**6. Index hygiene**

- Rebuild when PDF hash changes (already hashed)
- Version indexes (`7.2.0`) and pin generation to that version
- Drop deprecated chunks (`is_current=false`) — already started
- Nightly ingest eval: random 50 queries, alert on recall drop

### Phase 4 — Generation that cannot quietly drop facts

**1. Requirement-conditioned prompt**

```
You must address:
R1 curriculum: evidence [E3, E7]
R2 mode: evidence [E1]
If any R is missing, say which part is missing. Do not omit it.
```

**2. Do not compress away lists**

For LIST/COUNT, skip the 40–100 word cap or raise it. Mentors and projects need completeness more than WhatsApp brevity.

**3. Prefer structured renderers over LLM for catalogues**

```
format_mentors(registry) → WhatsApp bullets
format_fee_policy(fee_object)
format_projects(filter=domain=finance)
```

LLM only for glue sentences. This is how production assistants stay accurate.

**4. Claim-level grounding**

Split the draft into claims. Each claim maps to `evidence_id`. Ungrounded claim → strip or regenerate that sentence, **not** the whole answer into fallback.

**5. Ban answer overwrite**

If `answer_source=CANONICAL_FAQ`, formatter and QA **cannot** replace content unless they set an explicit transition (`CANONICAL_REJECTED_STALE`) with logging. Implement `AnswerOverwriteError` as a hard runtime check, not a comment.

**6. Semantic cache key = (normalized_intent, requirement_set, program), not embedding alone**

Cache only canonical and high-confidence complete answers. Never cache PARTIAL.

### Phase 5 — Agent / orchestration cleanup

**1. One writer for `final_response`**

Introduce a single node `commit_response_agent` after QA. All earlier nodes write `draft_response` only. Formatter formats; it does not change meaning or append upsell (Phase 2 ML pitch) unless the plan says CTA.

**2. Separate graphs mentally**

- Control plane: policy, sales, escalation
- Data plane: retrieve, generate, validate

Do not let sales CTAs mutate informational answers.

**3. Progressive retrieval should be requirement-aware**

Today: “validation failed → retrieve once more with expanded query.”  
Production: “R2 missing → retrieve only R2 with broader k and looser filters.”

**4. Timeouts and fallbacks**

If CrossEncoder times out, **keep RRF results**, do not drop to empty. Empty retrieval is worse than slightly worse ranking.

**5. Observability**

Per request log:

- intent, requirements, collections
- faiss_ids, bm25_ids, fused_ids, rerank_ids, selected_ids
- which requirement each id supports
- planned vs final answer_source
- latency breakdown (embed, faiss, bm25, rerank, llm)

Without this, “partially correct” cannot be debugged in production.

### Phase 6 — Evaluation and release bar

Ship only if **all** hold on the golden + paraphrase + adversarial suites:

| Metric | Production bar (suggested) |
|---|---|
| In-domain requirement coverage | ≥ 95% of required slots present |
| Entity-set recall (mentors/projects) | 100% of canonical entities |
| Hallucinated numeric facts | 0 |
| Canonical overwrite incidents | 0 |
| Wrong-question answers (alignment fail) | < 1% |
| OOS / injection handled without RAG leak | 100% |
| p95 latency (WhatsApp) | < 4–6s with cache; < 8s cold |
| Safe fallback rate on answerable intents | < 5% |

Use the existing test families as a start:

- `test_rag_golden_*`
- `test_rag_paraphrase_suite`
- `test_rag_adversarial_suite`
- `test_production_rag_remediation_25_cases`
- `test_langgraph_*`

Expand them from “regex contains phrase” to **structured expected JSON facts**.

---

## 11. Recommended target architecture (what “perfect” looks like)

```
User question
    → Security policy
    → Intent + AnswerType + Program + Requirements[]   (planner)
    → Router
         ├─ CANONICAL / STRUCTURED TABLE  (fees, location, mentors, projects, duration)
         ├─ FAN-OUT RAG per requirement   (curriculum explanations, career support)
         └─ HANDOFF / OOS
    → Evidence pack keyed by requirement_id
    → Completeness gate (all required SUPPORTED?)
         ├─ no  → targeted re-retrieve or honest partial (“I can confirm X; I need a consultant for Y”)
         └─ yes → renderer
                    ├─ template/structured formatter (lists, numbers)
                    └─ LLM only for narrative glue, evidence-bound
    → Claim grounding
    → Commit FinalResponseContract (single owner)
    → Channel format
    → Cache if complete + canonical
```

This is still “RAG,” but RAG is a **tool inside a knowledge operating system**, not the only brain.

---

## 12. Practical 30-day sequence

| Week | Focus | Outcome |
|---|---|---|
| 1 | Golden set + freeze canonical JSON for fees, mentors, projects, location, programs | You know what “correct” means |
| 2 | Fan-out retrieval per requirement + entity-set router | Compound and list questions stop being partial |
| 3 | Structured renderers + overwrite lock + parent-child expand | Numbers and names stop drifting; syllabus completes |
| 4 | Eval harness in CI, cache key fix, telemetry on lineage | You can ship and not regress |

Do **not** start with “bigger LLM” or “replace FAISS with Pinecone.” The corpus is small; the failure is **routing, completeness, and dual sources of truth**.

---

## 13. File map (for engineers)

| Concern | File |
|---|---|
| Chunking | `backend/app/knowledge/chunker.py` |
| Embedding | `backend/app/knowledge/embedding_service.py` |
| FAISS store | `backend/app/knowledge/vector_store.py` |
| BM25 + RRF | `backend/app/knowledge/retriever.py` |
| Rerank | `backend/app/knowledge/reranker.py` |
| End-to-end retrieve | `backend/app/knowledge/knowledge_service.py` |
| Rewrite | `backend/app/knowledge/query_rewriter.py` |
| Multi-query | `backend/app/knowledge/multi_query.py` |
| Planning | `backend/app/knowledge/query_planner.py` |
| Context pack | `backend/app/knowledge/context_builder.py` |
| Evidence gate | `backend/app/knowledge/evidence_selector.py` |
| Generation prompt | `backend/app/knowledge/prompt_builder.py` |
| Canonical facts | `backend/app/knowledge/canonical_fact_engine.py` |
| FAQ fast path | `backend/app/services/faq_engine.py` |
| Agents + graph | `backend/app/services/langgraph_orchestrator.py` |
| State enums | `backend/app/services/agent_state.py` |
| Coverage QA | `backend/app/services/coverage_validator.py` |
| Collections | `backend/app/knowledge/knowledge_registry.json` |

---

## 14. Bottom line

The project already uses a **serious** RAG stack: semantic chunking with contextual headers, BGE-M3 embeddings, FAISS cosine search, BM25, RRF, CrossEncoder rerank, canonical fact overlay, requirement planning, and LangGraph agents with QA gates.

It is only **partially correct** because:

1. Closed-world facts are still often answered by **top-k prose** instead of **complete structured records**.
2. Compound questions are planned as multiple requirements but **retrieved as one ranked list**.
3. Ranking optimizes **topical similarity**, not **requirement completeness**.
4. Fast paths, cache, and QA overwrite can **replace a good canonical answer** with a weaker fallback or a short grounded-but-incomplete paragraph.

Production-grade quality comes from **requirement-fanout retrieval, structured catalogues for lists and numbers, parent-chunk expansion, claim-level grounding, and a single owner of the final answer** — measured continuously on a golden set. That is how “any in-domain question” becomes reliably complete, not merely fluent.
