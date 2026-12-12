# Analytics Avenue — CRM WhatsApp & Multi-Channel AI Integration Platform
### Complete Technical Architecture, Implementation & Deployment Reference

> **API Version:** `3.0.0` (`CRM WhatsApp Integration API`)  
> **Runtime Pipeline / KB Version:** `7.3.0-followup-reactivation` (`APP_VERSION` / `KB_VERSION` / `RAG_VERSION` / `SEMANTIC_CACHE_VERSION`)  
> **Primary Stack:** FastAPI + Python 3.11 + LangGraph + Groq (`openai/gpt-oss-120b`) + FAISS + `BAAI/bge-m3` + `BAAI/bge-reranker-base` + PostgreSQL 15 + Node.js 20 (`@whiskeysockets/baileys`) + Meta WhatsApp Cloud API (Graph v21.0) + React 18 / MUI v5 + Nginx  

---

## Table of Contents
1. [What This Application Does & Business Purpose](#1-what-this-application-does--business-purpose)
2. [System Architecture & Service Topology](#2-system-architecture--service-topology)
3. [End-to-End Business Workflows & Data Flows](#3-end-to-end-business-workflows--data-flows)
4. [AI Orchestrator, Multi-Agent LangGraph & Enterprise RAG Pipeline](#4-ai-orchestrator-multi-agent-langgraph--enterprise-rag-pipeline)
5. [Dual-Transport WhatsApp Architecture & Baileys Bridge](#5-dual-transport-whatsapp-architecture--baileys-bridge)
6. [Email Automation, IMAP Polling & Drip Campaigns](#6-email-automation-imap-polling--drip-campaigns)
7. [Smart Lead Follow-Up Engine & State Machine](#7-smart-lead-follow-up-engine--state-machine)
8. [Resilience, Security, Pacing & Fail-Closed Guardrails](#8-resilience-security-pacing--fail-closed-guardrails)
9. [PostgreSQL Database Schema & Migrations](#9-postgresql-database-schema--migrations)
10. [Complete REST API & WebSocket Reference](#10-complete-rest-api--websocket-reference)
11. [Frontend Operations Portal (`frontend/`)](#11-frontend-operations-portal-frontend)
12. [Templates, Knowledge Base Assets, CLI Scripts & Test Suite](#12-templates-knowledge-base-assets-cli-scripts--test-suite)
13. [Environment Configuration Reference (`.env`)](#13-environment-configuration-reference-env)
14. [Complete Deployment Guide (Docker Compose, EC2, TLS, Systemd, External APIs & Safe Rollout)](#14-complete-deployment-guide)

---

## 1. What This Application Does & Business Purpose

This platform is an **enterprise omnichannel admissions automation, CRM synchronization, and RAG-grounded conversational AI system** built for **Analytics Avenue** (AI advisor persona: **Avy**).

### Core Purpose & Capabilities
1. **Bidirectional TeleCRM Synchronization**:
   - Continuously polls TeleCRM (`POST https://next.telecrm.in/autoupdate/v2/enterprise/{EID}/lead/search`, default 30s interval) and accepts legacy webhook pushes (`POST /webhooks/telecrm`) to ingest new candidate leads, classify historical vs. live leads via `FOLLOWUP_ACTIVATION_CUTOFF`, and deduplicate candidates deterministically via `CanonicalLeadResolver`.
   - Pushes stage/status transitions back to TeleCRM (`POST https://app.telecrm.in/api/b1/enterprise/{EID}/autoupdatelead`) when leads qualify, book consultations, or trigger human handoffs.
2. **Automated Multi-Channel Lead Onboarding (3 Isolated Lanes)**:
   - **Lane A (`CUSTOMER_WHATSAPP_META`)**: Dispatches the approved Meta Cloud API greeting template (`aa_freshlead_welcome_v1`) to fresh leads.
   - **Lane B (`CRM_INTERNAL_BAILEYS`)**: Paces internal sales-team notifications to the `Crm Testing` WhatsApp group (5-minute interval) via the Node.js Baileys bridge.
   - **Lane C (`EMAIL`)**: Dispatches branded HTML welcome emails (`welcome.html`) via a dedicated 3-minute sequential SMTP pacer (`EmailPacingScheduler`) and seeds a 5-stage awareness drip sequence (`lead_email_followups`).
3. **24/7 Grounded Conversational AI on WhatsApp & Email**:
   - Processes inbound WhatsApp replies (Meta Cloud API webhook `/webhook/whatsapp`) and inbound email replies (IMAP `EmailPollingScheduler`) through a unified LangGraph multi-agent workflow (`AIGateway.process_message`), backed by hybrid FAISS + BM25 retrieval (`BAAI/bge-m3`), CrossEncoder reranking (`BAAI/bge-reranker-base`), canonical business fact registries, 5-tier conversational memory, and deterministic pre/post-generation guardrails (`0` ungrounded claims / no reasoning leaks).
4. **Automated Follow-Up, Status & Campaign Orchestration**:
   - Runs Meta-24h-window-aware initial follow-ups (`5m`, `30m`, `1h`, `6h`), post-conversation consultant re-engagement (`15m`, `1h`), memory-grounded re-engagement, CRM pipeline drip templates (`CampaignScheduler`), CRM status-driven email sequences (`StatusAutomationEngine` across 19 status rules), controlled catch-up recovery (`CatchupCampaignService`), and consent-verified historical TeleCRM outreach (`HistoricalTeleCRMCampaignService`).
5. **Human Handoff & Operations Observability**:
   - Routes buying intent, consultation requests, complaints, and explicit consultant requests into `HANDOFF_ACTIVE` / `CONSULTATION`, sends consultant alerts to the `Crm Updates` WhatsApp group, auto-expires stale handoffs via `HandoffExpiryScanner`, and provides a real-time React/MUI operations portal, diagnostic portal (`/diagnostic`), Meta failure forensics UI (`/whatsapp-failures`), and a 146-case RAG evaluation dashboard (`/rag-eval`).

---

## 2. System Architecture & Service Topology

The system runs as a **4-container Docker Compose stack** (`docker-compose.yml`) connected over an internal Docker bridge network (`crm_network`):

```mermaid
flowchart LR
    Internet["Internet / Meta Cloud API / TeleCRM / Operators"] --> Nginx["frontend (Nginx + React 18)\nPorts 80 & 443 TLS"]
    Nginx -->|"/* SPA"| React["React / MUI Admin UI"]
    Nginx -->|"/api/* & /ws & /webhook/*"| Backend["backend (FastAPI + Uvicorn)\nInternal Port 8000"]

    Backend <-->|"SQLAlchemy + psycopg2\nAdvisory & Job Locks"| Postgres[("postgres (postgres:15-alpine)\nPort 5432 | postgres_data")]
    Backend -->|"Graph API v21.0\n1:1 Candidate Templates & Replies"| Meta["Meta WhatsApp Cloud API"]
    Meta -->|"POST /webhook/whatsapp\n(HMAC-SHA256 verified)"| Nginx

    Backend <-->|"Internal HTTP (port 3001)\nCRM Group Alerts Only"| Bridge["whatsapp-bridge (Node.js 20 + Baileys)\nwhatsapp_auth_data"]
    Bridge -->|"Crm Testing / Crm Updates Groups"| WA["WhatsApp Multi-Device"]

    Backend <-->|"Search & Autoupdate HTTPS"| TeleCRM["TeleCRM API"]
    Backend <-->|"HTTPS Completions (TPM Paced)"| Groq["Groq LLM API\nopenai/gpt-oss-120b"]
    Backend <-->|"aiosmtplib (587/465) & imaplib"| Mail["SMTP / IMAP Mail Server"]
    Backend --- LocalDisk["Bind Mounts:\n./backend/knowledge_store\n./backend/models (BGE offline)\n./Knowledge base (PDFs)"]
```

### Container Services Breakdown (`docker-compose.yml`)
| Service | Image / Build | Internal Port | Exposed Ports | Persistent Storage / Volumes | Healthcheck |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`postgres`** | `postgres:15-alpine` | `5432` | Internal only | `postgres_data:/var/lib/postgresql/data` | `pg_isready -U ${POSTGRES_USER} -d ${POSTGRES_DB}` (5s) |
| **`backend`** | `./backend/Dockerfile` (`python:3.11-slim`) | `8000` | `8000` (`expose` internal) | `./backend/knowledge_store:/app/knowledge_store`, `./backend/models:/app/models`, `./Knowledge base:/app/Knowledge base` | `curl -f http://localhost:8000/health` (30s, 30s start period) |
| **`whatsapp-bridge`** | `./whatsapp-bridge/Dockerfile` (`node:20-alpine`) | `3001` | `3001` (`expose` internal) | `whatsapp_auth_data:/app/auth_info` | `curl -f http://localhost:3001/health` (30s) |
| **`frontend`** | `./frontend/Dockerfile` (`node:20-alpine` build -> `nginx:alpine`) | `80`, `443` | `80:80`, `443:443` | `/etc/letsencrypt:/etc/nginx/ssl:ro` (host Let's Encrypt certs) | — |

### Key Architectural Guarantees
- **Channel Isolation**: Email dispatch (`EmailPacingScheduler`, `AwarenessEmailScheduler`, `EmailService`) is decoupled from WhatsApp bridge availability and WhatsApp pacing state.
- **Lane Isolation (`OutboundQueue`)**: Candidate WhatsApp traffic (`QueueLane.CUSTOMER_META`, Meta Cloud API), internal team Baileys group alerts (`QueueLane.CRM_BAILEYS`), and email (`QueueLane.EMAIL`) run on independent workers, events, and priority heaps.
- **Offline ML Serving**: `HF_HUB_OFFLINE=1` is set in `config.py`; BGE models (`BAAI/bge-m3` and `BAAI/bge-reranker-base`) are pre-cached locally under `/app/models` via `backend/scripts/download_models.py` so container startup requires zero HuggingFace network calls.
- **Strict Version Skew Gate (`main.py`)**: On startup, `main.py` asserts `APP_VERSION == KB_VERSION == RAG_VERSION == SEMANTIC_CACHE_VERSION` (default `"7.3.0-followup-reactivation"`). Mismatches fail fast unless `ALLOW_VERSION_SKEW=true`.

---

## 3. End-to-End Business Workflows & Data Flows

### 3.1 Lead Ingestion & Historical Protection (`lead_sync_scheduler.py`, `webhooks.py`, `lead_processor.py`)
1. **Ingestion Sources**:
   - **TeleCRM Poller (`LeadSyncScheduler`)**: Polls TeleCRM every `TELECRM_POLL_INTERVAL_SECONDS` (`30s`) when `TELECRM_POLLING_ENABLED=true`, extracting nested `fields`, `lead_id` (24-char ObjectId), `status`, `phone`, `email`, `source`, `created_at`.
   - **TeleCRM Webhook (`POST /webhooks/telecrm`)**: Optional real-time push handler secured/deduplicated via `X-Request-Id` / SHA-256 payload key.
2. **Historical vs. Live Classification**:
   - Leads are classified `historical_import=True` if ANY holds: first-ever initial sync (`is_historical_mode`), `lock_state == "INITIAL_IMPORT_LOCK"`, `created_at < FOLLOWUP_ACTIVATION_CUTOFF` (default `2026-08-26T17:00:00+05:30`), or normalized initial status is non-fresh (not in `{"", "fresh", "fresh lead", "new", "new lead"}`). Historical leads are saved for CRM visibility with `communication_pending=False` and never enter outbound automation queues.
3. **Canonical Deduplication (`CanonicalLeadResolver`)**:
   - Expands Indian phone variants (10-digit, `91...`, `+91...`, `+...`) and picks the single authoritative lead using an 8-key sort tuple (non-duplicate, non-historical, active conversation state, 24-hex CRM ID present, welcomed, `last_customer_message_at`, `last_seen_at`, `created_at`).
4. **Fresh Lead Dispatch (when `OUTBOUND_AUTOMATION_ENABLED=true`)**:
   - Atomically creates initial `CommunicationEvent` rows (`create_initial_communication_events_transaction`).
   - Enqueues `aa_freshlead_welcome_v1` (`[candidate_name, consultant_name]`) into `OutboundQueue` (`QueueLane.CUSTOMER_META`, `QueuePriority.WELCOME_WHATSAPP = 1`).
   - Enqueues a full-profile WhatsApp alert into `lead_group_notification_queue` (`LeadNotificationScheduler` -> `Crm Testing` every 300s).
   - Enqueues a welcome email into `email_pacing_queue` (`EmailPacingScheduler` -> 3-min sequential intervals).
   - Seeds 5 rows in `lead_email_followups` (Stages `0–4`) for valid emails.
   - Broadcasts `NEW_LEAD_RECEIVED` to connected UI clients over WebSocket (`/ws`).

### 3.2 Inbound WhatsApp Conversation Pipeline (`whatsapp_cloud.py`, `webhooks.py`, `message_handler.py`)
1. **Webhook Verification & Security**:
   - `GET /webhook/whatsapp`: Validates `hub.mode == "subscribe"` and `hub.verify_token == settings.WHATSAPP_CLOUD_VERIFY_TOKEN`.
   - `POST /webhook/whatsapp`: Verifies `X-Hub-Signature-256` HMAC-SHA256 against `META_APP_SECRET` (fail-closed if configured).
2. **Account & Delivery Webhooks**:
   - `account_update` -> updates `MetaAccountState` (`quality_rating` GREEN/YELLOW/RED, `messaging_limit_tier`). If `RED`, `OutboundPacer` throttles outbound traffic.
   - `statuses[]` (`sent`, `delivered`, `read`, `failed`) -> correlates by `wamid` on `CommunicationEvent`, transitions `Lead.whatsapp_status`, classifies Meta error codes via `MetaErrorClassifier` (`131049` sets 24h `provider_retry_blocked` + `next_retry_at`; `131026` / `131030` / `132001` mark non-retryable `DEAD_LETTER`), and on `GREETING_DELIVERED` calls `FollowupScheduler.reactivate_initial_followups` + `schedule_initial_followups` (`5m/30m/1h/6h`).
3. **Inbound Customer Messages**:
   - Deduplicates by inbound `wamid`, opens Meta's 24-hour customer service window (`last_customer_message_at`), cancels all pending automated follow-ups (`CANCEL_ON_REPLY`), handles `STOP`/`UNSUBSCRIBE` (`opted_out=True`) and `START`/`SUBSCRIBE` opt-in resumption, logs `Conversation(direction="incoming")`, and enqueues into `UserMessageQueueManager` (4 workers with per-phone `asyncio.Lock` serialization to guarantee ordered multi-turn state).
4. **`MessageHandler.handle_incoming_message`**:
   - Resolves canonical `Lead` -> validates `MessageLifecycleTracker` (`PROCESSING`) -> delegates AI processing to `AIGateway.process_message` -> validates release via `ResponseReleaseGate` & `OutputGuardrail` -> queues reply (`QueuePriority.USER_REPLY = 0`) -> persists `Conversation(direction="outgoing")` -> updates `Lead.conversation_state` / `memory_v2` -> notifies `Crm Updates` (`LEAD_REPLY` once per session or on hot intent).

---

## 4. AI Orchestrator, Multi-Agent LangGraph & Enterprise RAG Pipeline

### 4.1 Multi-Agent LangGraph Topology (`langgraph_orchestrator.py`, `agent_state.py`, `ai_gateway.py`)
Every conversational turn (WhatsApp or Email) executes inside a compiled LangGraph `StateGraph` backed by `SqlAlchemyCheckpointSaver` (tables `langgraph_checkpoints` & `langgraph_checkpoint_writes`) with per-node timeouts (`NodeTimeoutDict`) and an async `EventBus`:

```
Entry -> ai_policy_agent (Prompt Injection & Guardrail Shield)
      -> conversation_manager (19-state lifecycle & dialogue pending-action resolution)
      -> intent_classification_agent (HierarchicalIntentClassifierV2 + Multi-Slot extraction)
      -> memory_agent (5-tier MultiLevelMemoryManager hydration)
      -> planner / subgraph router:
           ├── [Informational / FAQ / RAG] -> build_information_subgraph:
           │      tool_agent -> retriever_agent -> knowledge_validation_agent
           │      -> response_generation_agent -> quality_assurance_agent
           │      -> route_qa_decision (regenerate <= 2 retries | fallback_agent)
           ├── [Buying Intent / Consultation] -> build_sales_subgraph (sales_decision_agent -> EventBus)
           └── [Escalation / Handoff]         -> build_escalation_subgraph (escalation_agent -> EventBus)
      -> formatter_agent (Channel adaptation: WhatsApp bullets vs. Email plain/HTML + single-domain URL check)
```

### 4.2 Pre-LLM Deterministic Cost Router (`planner.py`)
Before invoking Groq LLM, `PlannerAgent` evaluates a 10-branch deterministic decision tree (`PlannerRoute`):
1. `HANDOFF_ACTIVE` -> `ROUTE_HANDOFF` (no AI reply)
2. Prompt injection pattern detected -> `ROUTE_SECURITY`
3. Out-of-scope (`cricket`, `politics`, `competitors`, etc.) -> `ROUTE_OOS`
4. Exact FAQ match (`score > 0.97`, via `FAQEngine`) -> `ROUTE_FAQ` (0 tokens)
5. Explicit handoff phrase (`talk to human`, `refund`, `complaint`) -> `ROUTE_HANDOFF`
6. Semantic Cache hit (`similarity >= 0.95`) -> `ROUTE_CACHE` (0 tokens)
7. High-confidence RAG / Canonical fact (`> 0.85`) -> `ROUTE_RAG_LLM`
8. Memory sufficient -> `ROUTE_MEMORY`
9. Standard LLM generation -> `ROUTE_LLM`
10. Unrecoverable/insufficient -> `ROUTE_FALLBACK`

### 4.3 Enterprise Knowledge Base, Ingestion & Hybrid Retrieval (`backend/app/knowledge/`)
- **Knowledge Collections (`knowledge_registry.json`)**: `organization` (`Organisation Details/`, `max_tokens: 350, overlap: 20`), `faq` (`Faq/`, `max_tokens: 450, overlap: 0`), `email`, `whatsapp`.
- **Ingestion & Parsing (`loader.py`, `classifier.py`, `parser.py`, `chunker.py`, `ingestion_governor.py`, `watcher.py`)**:
  - Enforces 15 MB max PDF size (`DocumentLoader`), MD5 change detection (`VersionManager`), and background file watching (`KnowledgeWatcher`, 15s poll / 5s debounce).
  - `DocumentParser` contains 5 specialized FAQ sub-parsers (`QC`, `Chatbot Document`, `VS_Major` [`source_authority=95`], `Major FQQ` [`70`], `FAQ 2026` [`50`]) plus brochure (`70`) and website (`80`) hierarchical parsers.
  - `SemanticChunker` splits text into semantic chunks (`max_words=180, overlap_words=25`), prepending contextual headers (`Program | Content-Type | Topic | Section`) and tagging 16 domain topics.
  - `IngestionGovernor` validates authority hierarchy (`100` structured facts -> `80` website -> `75` curriculum -> `70` brochure -> `50` FAQ -> `30` marketing -> `10` legacy) and strips internal test/citation contamination.
- **Query Understanding & Canonical Fact Fast Paths**:
  - `WhatsAppNormalizer` (`resolved_query.py`): 62 typo regexes + Levenshtein fuzzy matcher against a 44-word domain lexicon.
  - `QueryRewriter` + `SemanticQueryUnderstanding`: 43 spell fixes, semantic drift guard, and intent-anchored query expansion.
  - `ConversationTopicTracker`: 3-gate standalone vs. elliptical classifier + active program continuity (`lead.data["topic_tracker"]`).
  - `QueryPlanner`: decomposes multi-part queries into `AtomicQuery` slots and `QueryRequirement` checklists (`PENDING|SUPPORTED|PARTIAL|MISSING|CONTRADICTED`).
  - `CanonicalFactResolutionEngine` (`canonical_fact_engine.py`): Authoritative single source of truth (`authority=100`) storing **6 canonical org facts**, **19 canonical FAQs** (`AA_Q1_ORG_OVERVIEW`..`AA_Q19_GENAI_CURRICULUM`), **15 capstone projects** (6 DA, 3 DE, 3 ML, 3 GenAI), **9 technical concepts**, **4 program curricula**, **3 curriculum phases**, and **7 named mentors** (`Subramani`, `Prasanna`, `Nishanth`, `Deepak Raj Bala`, `Bala`, `Kishore`, `Rizwan Ahmed`). Semantic + token matching (`>= 0.65` token / `>= 0.72` embedding) serves instant verified answers or injects canonical facts into hybrid retrieval (`D3`).
- **Hybrid Retrieval & CrossEncoder Reranking (`embedding_service.py`, `vector_store.py`, `retriever.py`, `reranker.py`)**:
  - **Embeddings**: `BAAI/bge-m3` (`1024`-dim, `max_seq_length=512`, normalized inner-product `faiss.IndexFlatIP`, 500-entry query embedding LRU cache).
  - **Sparse Search**: Pure-Python `BM25Retriever` (`k1=1.5`, `b=0.75`, 128 stopwords).
  - **Parallel Fusion (`HybridRetriever`)**: Runs FAISS + BM25 concurrently (`asyncio.to_thread`), filters deprecated/expired chunks (`effective_until < "2026-01-01"`), and fuses via Reciprocal Rank Fusion (`k=60`, `dense_weight=0.65`, `sparse_weight=0.35`):
    $$\text{combined\_score} = \min\Big(1.0,\; 0.60 \cdot \text{rrf\_norm} + 0.25 \cdot \frac{\text{authority}}{100} + 0.15 \cdot \text{metadata\_match}\Big)$$
    Applies floor `RAG_CHUNK_MIN_SCORE=0.30`, max 3 chunks/doc, Jaccard near-dupe filter `> 0.70`.
  - **Reranking (`BGEReranker`)**: `BAAI/bge-reranker-base` CrossEncoder in a 2-worker `ThreadPoolExecutor` (`max_length=256`, adaptive timeout capped by `RAG_RERANK_TIMEOUT_MS` [config default `3500ms`, module default `1200ms`]), calibrating logits via shifted sigmoid `1 / (1 + exp(-(score - 0.75) / 1.50))` and multi-factor scoring (`0.45*rerank + 0.20*dense + 0.15*lexical + 0.10*entity + 0.05*auth + 0.05*freshness`).
  - **Evidence & Context Assembly (`evidence_registry.py`, `evidence_selector.py`, `conflict_resolver.py`, `context_builder.py`)**: Assigns request-scoped `[E1], [E2], ...` provenance tags inside `<retrieved_evidence_data>` XML blocks, enforces `ConflictResolver` gold facts (e.g., Chennai HQ, never Bengaluru; no 100% placement guarantee), and budgets `ContextBuilder` to `450` words (`RAG_RELEVANCE_THRESHOLD=0.505`).

### 4.4 LLM Gateway, Multi-Layer Guardrails & Evaluation
- **LLM Gateway (`ai_service.py`, `token_budget.py`, `circuit_breaker.py`)**:
  - Calls Groq Chat Completions using `openai/gpt-oss-120b` (`include_reasoning=False`, `reasoning_effort="low"`, `max_tokens <= 600`), failing over seamlessly from `GROQ_API_KEY` to `GROQ_API_KEY_FALLBACK` on 429/rate limits.
  - `TokenBudgetManager` allocates `8192` total prompt context (`system=500`, `rag=900`, `history=400`, `memory=200`, `response=300`, `safety=50`); `TPMTracker` paces calls inside `GROQ_TPM_LIMIT=7000` (sliding 60s window).
  - 3 `CircuitBreaker` instances (`GroqCircuitBreaker`, `FAISSCircuitBreaker`, `BridgeCircuitBreaker`) ignore deterministic 4xx/schema errors and trip on 429/5xx/timeouts (`failure_threshold=3`, `recovery_timeout=30s`).
- **Multi-Layer Quality, Alignment & Release Guardrails**:
  - *Pre-Generation*: `GuardrailsService` (Unicode NFKC normalization, zero-width stripping, prompt-injection scan, per-phone abuse tracker), `SecurityPolicyEngine`, `AnswerPlanner` (11 high-risk slot contracts), `ResponseBlueprintEngine` (word/bridge budgets across 15 intent contracts).
  - *Post-Generation QA*:
    - `CustomerResponseValidator`: Blocks 30+ `<think>`/system-prompt/`[E#]`/`[CHUNK_ID]`/placeholder (`N/A`, `{{...}}`) leaks, supports deterministic extraction fallback from verified chunks.
    - `GroundingValidator`: Requires `>= 85%` sentence-level grounding (`max_ungrounded=0.15`) + zero tolerance on critical location/fee/duration/placement claims.
    - `ClaimValidator` & `ClaimFactualityEvaluator`: Atomic claim decomposition against `PROHIBITED_CLAIMS` (`100% placement`, `bangalore`, `only N seats left`).
    - `QuestionCoverageValidator`: Validates 13 topic extractors and strict `YES`/`NO` polarity resolution.
    - `AnswerValidator` (6 deterministic gates) & `AnswerQuestionAlignmentEvaluator` (10 domain alignment checks).
    - `ResponseQualityScorer` (`PASS_THRESHOLD=0.60` weighted across 8 dimensions) & `QualityGate`.
    - `ResponseReleaseGate` (10-criterion final release decision) & `OutputGuardrail` (final synchronous leak & single-domain URL filter).
    - `ResponseRenderer`, `WhatsAppFormatter` (`• *Key:* value` mobile formatting), `humanizer.py` (URL & greeting/CTA deduplication), `RepetitionGuard`.
- **Caching, A/B Testing & Evaluation**:
  - Dual semantic caches: RAG-level `SemanticCache` (versioned partition key `tenant:kb_version:intent:answer_type:...`, `0.94`, `semantic_cache.pkl`) and response-level `SemanticResponseCache` (`0.95`, 500 entries, 6h TTL, gated on QA/coverage/zero-contradictions, `semantic_cache.json`).
  - `ABPromptTracker` (`AB_PROMPT_ENABLED`, `AB_PROMPT_DISTRIBUTION`) and `CanaryGovernor` (5% -> 25% -> 50% -> 100% rollout health evaluator).
  - `RAGEvaluationRunner` runs **146 golden test cases** (`rag_eval_dataset.py`: 129 train/dev + 17 held-out across 17–24 categories), persisted in `backend/knowledge_store/eval_runs/`, alongside `ObservabilityEvaluator` CI gates (zero recursion hits, zero false handoffs, zero injection leaks).

---

## 5. Dual-Transport WhatsApp Architecture & Baileys Bridge

The system enforces strict **transport separation** (`WHATSAPP_TRANSPORT=cloud_api`):

### 5.1 Meta WhatsApp Cloud API (`whatsapp_client.py`, `meta_template_registry.py`, `provider_error_classifier.py`)
- **Use**: Exclusively handles **all 1-to-1 candidate outreach and AI replies** via `https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_NUMBER_ID}/messages`.
- **24-Hour Session Window Compliance**: `WhatsAppClient.is_session_window_open(lead)` checks `last_customer_message_at <= 24h`. When closed, free-form text raises `SessionWindowClosedError`, forcing dispatch through pre-approved Meta templates.
- **Fail-Closed Template Registry (`MetaTemplateRegistry`)**: Pre-validates template name, `en_US` language code, and exact parameter count before calling Meta API; blocks blacklisted/broken templates (e.g., `aa_freshlead_day2_v1`, `aa_freshlead_day1_v1`, `aa_freshlead_welcome_v2`) and includes aliases/fallbacks (e.g., `132001` template fallback).
- **Error Classification (`MetaErrorClassifier`)**: Classifies Meta error codes into `PERMANENT_RECIPIENT_ERROR` (`131026`, `131030`, `131051`), `PROVIDER_POLICY_RESTRICTION` (`131049` -> 24h cooldown, `131047` -> 24h window expired), `TEMPLATE_ERROR` (`132000`, `132001`, `132005`, `132012`), `AUTH_OR_ACCOUNT_ERROR` (`190`, `10`, `100`, `368`), `RATE_LIMIT` (`130429`, `131056`, `80007`), or `TRANSIENT_PROVIDER_ERROR` (`500`–`504`, `131000`, `131016`).

### 5.2 Baileys WhatsApp Bridge (`whatsapp-bridge/index.js`, `baileys_client.py`, `whatsapp_service.py`)
- **Use**: Strictly isolated for **internal CRM WhatsApp groups** (`Crm Testing` for new leads; `Crm Updates` for candidate replies, consultation alerts, high interest, and human handoffs). Direct 1:1 candidate messaging via Baileys is blocked (`GroupMessageViolationError`).
- **Hardening Features in `whatsapp-bridge/index.js`**:
  - **PID Singleton Lock** (`.bridge.lock`): Prevents duplicate Baileys WebSocket sessions and Signal key corruption.
  - **Persistent Message Deduplication** (`processed_ids.json`): 10,000-entry LRU with 24h TTL.
  - **LID-to-Phone Resolution** (`lid_map.json` + `resolveIdentity`): Maps WhatsApp `@lid` JIDs back to real phone numbers using Baileys contact caches, normalized phone maps, and `participantAlt`.
  - **3-Strike Signal Session Auto-Recovery** (`clearStaleSessions`): Automatically clears corrupted `session-*`/`sender-key-*` keys on decrypt errors (`Bad MAC`, `No matching sessions`) and reconnects without deleting `creds.json`.
  - **Exponential Retry Buffer**: Buffers inbound messages if the FastAPI backend is temporarily unreachable and replays sequentially.
  - **Dual-Layer Group Protection**: Drops inbound group chats (`@g.us`) at the Node bridge (Layer 1) and again at `/webhooks/whatsapp/incoming` (Layer 2) so the AI never replies inside internal groups.
  - **`BridgeReadinessWatcher` (`bridge_readiness.py`)**: Polls `GET /status` and enforces a configurable post-connect stabilization period (`BRIDGE_STABILIZATION_SECONDS=30`) before releasing Baileys CRM alerts.
  - **Endpoints**: `GET /status`, `GET /groups`, `GET /lid-map`, `POST /send`, `POST /typing`, `GET /health`.

---

## 6. Email Automation, IMAP Polling & Drip Campaigns

### 6.1 Outbound Email Infrastructure (`email_service.py`, `email_renderer.py`, `email_theme.py`)
- Asynchronous SMTP via `aiosmtplib` (`SMTP_PORT=587` STARTTLS or `465` SSL), bounded concurrency semaphore, `PermanentSMTPError` fast-fail on SMTP `535`/`550`/`554`, exponential retry (max 3 retries), and `CircuitBreaker` protection. Supports CC routing via `EMAIL_CC_RECIPIENTS` (optional `EMAIL_CC_FOR_ALL_TYPES`).
- `EmailRenderer` compiles responsive, Outlook/MSO-compatible HTML tables (`#14335C` navy / `#3AB8E0` cyan theme in `email_theme.py`), validates placeholders (zero raw `{{...}}` leaks), verifies accessibility (`alt` attributes), checks balanced HTML tags, and emits both `text/plain` and `text/html` MIME parts.

### 6.2 Three Automated Email Engines
1. **Fresh Welcome Pacer (`EmailPacingScheduler`)**: Processes `email_pacing_queue` sequentially at exact **3-minute intervals** per fresh lead (`QUEUE -> SCHEDULED -> PROCESSING -> SMTP_CONNECTED -> SMTP_SENT -> DELIVERED`), recovering interrupted `PROCESSING` tasks on boot.
2. **5-Stage Awareness Drip (`AwarenessEmailScheduler` & `awareness_eligibility.py`)**: Scans `lead_email_followups` every `AWARENESS_CHECK_INTERVAL_SECONDS` (`900s`) during `09:00–21:00 IST` (`AWARENESS_SEND_WINDOW_START_HOUR`/`END_HOUR`) for leads that haven't replied, opted out, handed off, or reached terminal status:
   - **Stage 0**: Day 0 (`First Awareness`)
   - **Stage 1**: Day 1 (`AW Follow up 1`)
   - **Stage 2**: Day 3 (`AW Follow up 2`)
   - **Stage 3**: Day 5 (`AW Follow up 3`)
   - **Stage 4**: Day 9 (`AW Follow up 4 (Final)` -> sets lead status to `'Closed – No Response'`)
   *(Note: Frontend `Dashboard.jsx` Tab 3 renders static informational cards labeled Day 0/2/4/7/10, while actual scheduler stages run Day 0/1/3/5/9.)*
3. **CRM Status-Driven Automation (`StatusAutomationEngine`)**: Evaluates TeleCRM / UI status updates against `STATUS_AUTOMATION_RULES` across **19 normalized status keys** (`fresh`, `call not picked` [48h throttle], `call back later`, `presentation scheduled`, `presentation done`, `fee negotiation`, `fee pending`, `future prospect`, `not interested`, `wrong number` [no email], `fee issue`, `won`, `payment received`, `lost`, `contacted`, `follow-up pending`, `interested`, `hot`, `not reachable` [no email]). Sends an immediate branded HTML status email and schedules up to **3 daily follow-ups** (Days 1–3) for non-terminal stages, deduplicated via `sent_emails`.

### 6.3 Inbound Email Conversational AI (`email_poller.py`, `email_classifier.py`, `email_conversation_handler.py`, `email_formatter.py`)
1. `EmailPollingScheduler` polls IMAP (`IMAP_POLL_INTERVAL_SECONDS=30s`) inside `asyncio.to_thread()`, ignores self-emails (`SMTP_FROM_EMAIL`), strips reply quotes, and marks emails `SEEN` after processing.
2. `EmailClassifier` executes zero-LLM header/regex filtering (`AUTO_REPLY`, `NEWSLETTER`, `MARKETING`, `VERIFICATION_OTP`, `SYSTEM_NOTIFICATION`, `RECRUITMENT_CAMPAIGN`, `CUSTOMER_INQUIRY`).
3. `EmailConversationHandler` deduplicates via `Message-ID` + body SHA-256 (`inbound_email_log`), resolves `email_threads` (`In-Reply-To`, `References`, normalized subject), pauses if `HANDOFF_ACTIVE`/`PAUSED`, calls `AIGateway.process_message(channel="email")`, formats markdown tables/bullets into HTML via `email_formatter.py`, and replies with threaded `In-Reply-To`/`References` headers.

---

## 7. Smart Lead Follow-Up Engine & State Machine

### 7.1 19-State Conversation State Machine (`state_machine.py`)
Formal `ConversationState` transitions validated by `ConversationStateMachine`:
`NEW_LEAD` -> `GREETING_QUEUED` -> `GREETING_SENT` -> `GREETING_DELIVERED` / `GREETING_FAILED` -> `AWAITING_REPLY` -> `ACTIVE_CONVERSATION` -> (`CURRICULUM_EXPLORATION` | `PROJECT_DISCUSSION` | `PLACEMENT_DISCUSSION` | `CAREER_GUIDANCE` | `FEES_DISCUSSION` | `FOLLOWUP_SCHEDULED` | `IDLE` | `POST_CONVERSATION_FOLLOWUP` | `CONSULTATION` | `HANDOFF_REQUESTED` -> `HANDOFF_ACTIVE` -> `ENROLLED` | `COMPLETED` | `CLOSED`). Also includes `PAUSED` and `INACTIVE`.

### 7.2 Follow-Up Scheduler & Arbiter (`followup_scheduler.py`, `followup_arbiter.py`, `idle_detector.py`, `business_hours.py`)
All proactive follow-ups persist in `lead_followup_schedule`, run during strict `[09:00, 22:00)` IST (`is_business_hours` / `next_business_hour_slot`), acquire atomic row locks (`PENDING -> PROCESSING`), and pass `FollowupArbiter.evaluate()` (9-point check: master switch, valid phone/email, non-opt-out, non-closed status, non-handoff, no reply conflict, proactive cooldown, no concurrent collision, business hours + Meta 24h window/template contract):
1. **Initial No-Reply Sequence (`initial_followup_generator.py`)**: Anchored **strictly** to `greeting_delivered_at` (`5m`, `30m`, `1h`, `6h`). Automatically cancelled if candidate replies (`CANDIDATE_REPLIED`); recoverable Meta failures (e.g. `131049`) are reactivated once a greeting later delivers (`classify_stop_reason`).
2. **Post-Conversation Consultant Sequence (`post_conversation_followup_generator.py`, `idle_detector.py`)**: Triggered by `_conversation_idle_detector_loop` (every 2 min) after `30 min` idle in `ACTIVE_CONVERSATION` (`15m` & `1h` Chief Data Scientist availability nudges) + **Memory-Grounded Follow-Up** (`memory_followup_generator.py`).
3. **CRM Pipeline Drip (`CampaignScheduler`)**: Checks every 30 minutes (`CAMPAIGN_CHECK_INTERVAL_SECONDS=1800`) to dispatch Meta templates (`MetaTemplateRegistry`):
   - **Fresh Leads**: Day 1 (welcome), Day 2 (`aa_freshlead_day2_followup`), Day 4 (`aa_freshlead_day4_followup`)
   - **Presentation Scheduled**: Day 1, Day 2, Day 3, Presentation Day (`aa_pres_*`)
   - **Fee Pending**: Day 1 (`aa_fee_pending_reminder`), Day 2, Day 4

### 7.3 Controlled Batch Recovery & Historical Outreach Campaigns
- **Failed Message Recovery (`failed_message_recovery.py`)**: Sequential, business-hour-gated recovery of failed Meta messages (`recover_failed_messages_sequentially`, `recover_failed_greeting`, `reconcile_failed_whatsapp_messages`).
- **Catch-Up Campaign (`CatchupCampaignService`)**: Targets leads created on/after `2026-10-13 00:00:00 IST` (`catchup_20261013`), strictly fail-closed behind `CATCHUP_CAMPAIGN_ENABLED=false` and `confirm=True`. Flags `interested`/`presentation done` without approved WhatsApp templates for `MANUAL_REVIEW` on WhatsApp while sending email.
- **Historical TeleCRM Outreach Campaign (`HistoricalTeleCRMCampaignService`)**: Dedicated campaign (`telecrm_historical_20261106_20261128`) for `2026-11-06 .. 2026-11-28 IST` leads with DB-persisted channel pacing (`crm_group` 300s, `email` 180s, `whatsapp` 180s), separate `historical_campaign_*` tables, and mandatory affirmative `LeadConsentRecord` checks (`HISTORICAL_TELECRM_CAMPAIGN_ENABLED=false`, admin-secret protected API).

---

## 8. Resilience, Security, Pacing & Fail-Closed Guardrails

| Mechanism | Module / Implementation | Purpose |
| :--- | :--- | :--- |
| **Fail-Closed Safety Switches** | `config.py` (`OUTBOUND_AUTOMATION_ENABLED=false`, `TELECRM_POLLING_ENABLED=false`, `CATCHUP_CAMPAIGN_ENABLED=false`, `HISTORICAL_TELECRM_CAMPAIGN_ENABLED=false`, `RUN_*` role flags) | Zero accidental outbound blasts upon fresh deploy or container restart |
| **Distributed DB Locking** | `DBLockManager` (`utils/lock_manager.py`, `JobLock`) | PostgreSQL `pg_try_advisory_xact_lock(hashtext(key))` + TTL `job_locks` table fallback (no Redis dependency) |
| **Multi-Tier Rate Pacing** | `OutboundPacer`, `WhatsAppPacingScheduler` (`WhatsAppPacingState` id=1 & id=2), `EmailPacingScheduler`, `LeadNotificationScheduler` | Enforces 5m WA steady / 10m post-QR-relink warmup (`8/hr` steady, `4/hr` warmup), `MAX_MESSAGES_PER_HOUR=20`, `MAX_MESSAGES_PER_DAY=100`, warmup contact caps (`15 -> 30 -> 50`), 3m email spacing, 5m CRM group spacing |
| **Startup Stale Cutoff** | `followup_scheduler.py` (`FOLLOWUP_MAX_QUEUE_AGE_HOURS=2.0`) & `lead_notification_scheduler.py` | Prevents restart replay storms by discarding stale queued proactive tasks |
| **Webhook Security & Auth** | `whatsapp_cloud.py`, `historical_telecrm_campaign.py` | HMAC-SHA256 signature verification (`META_APP_SECRET`), Bearer / `X-Admin-Secret` (`ADMIN_API_SECRET`) admin auth |
| **Opt-Out Compliance** | `whatsapp_cloud.py`, `FollowupArbiter`, `awareness_eligibility.py` | Keyword `STOP`/`UNSUBSCRIBE` immediately flips `opted_out=True` & cancels active follow-ups; `START`/`SUBSCRIBE` restores opt-in |
| **Positive Handoff Allowlist** | `HandoffLifecycle.start()` (`handoff_lifecycle.py`) | Allows human handoffs ONLY for `EXPLICIT_CONSULTANT_REQUEST`, `PURCHASE_INTENT`, `ENROLLMENT_INTENT`, `CALLBACK_REQUEST`, `CUSTOMER_COMPLAINT_OR_REPEATED_QA_FAILURES`; internal QA/RAG failures silently fallback instead of spamming `Crm Updates` |
| **Structured Telemetry & PII Masking** | `structured_logger.py`, `pipeline_trace.py`, `comm_utils.py` | Single-line JSON logs, per-request trace ring buffer (`/admin/trace`), masked phone/email/secret logging |

---

## 9. PostgreSQL Database Schema & Migrations

Defined in `backend/app/models.py` (**30 SQLAlchemy ORM models**) and initialized/migrated idempotently by `main.py`, `database_migration.py` (which also enforces `communication_events.message_version >= VARCHAR(255)`), and 11 standalone scripts in `backend/migrations/`.

### Complete Table Inventory (30 Models)

#### A. CRM Lead & Sync Core
1. **`leads`**: Canonical candidate record (`lead_id` unique CRM ID, `name`, `phone`, `email`, `status`, `source`, `data` JSONB, `historical_import`, `welcome_email_sent`, `welcome_whatsapp_sent`, `notification_sent`, `conversation_started_notified`, `whatsapp_status`, `whatsapp_error`, `awaiting_response`, `conversation_stage`, `conversation_state`, `handoff_active`, `handoff_reason`, `handoff_started_at`, `campaign_day_sent`, `campaign_started_at`, `memory_v2` JSONB, `canonical_lead_id`, `is_duplicate`, `opted_out`, `marketing_opted_out`, `provider_retry_blocked`, `next_retry_at`, `greeting_delivered_at`, `last_customer_message_at`, `conversation_version`, `conversation_stopped_at`, `initial_followup_sequence_stopped`, `post_conversation_followup_stopped`).
2. **`telecrm_sync_state`**: Singleton sync watermark (`last_synced_at`, `total_leads_synced`, `initial_sync_completed`, `lock_state` [`INITIAL_IMPORT_LOCK` | `LIVE_MODE`], `fresh_lead_reconcile_last_id`, `bridge_recovery_cutoff_at`).
3. **`meta_account_states`**: Cached Meta WABA account status (`quality_rating` GREEN/YELLOW/RED, `messaging_limit_tier`, `account_status`).

#### B. Messaging, Timeline, Queues & Pacing
4. **`conversations`**: Multi-turn chat transcript (`lead_id`, `direction`, `message`, `ai_response`, `channel` whatsapp/email, `whatsapp_message_id`, `status`, `delivery_status`, `intent_detected`, `confidence_score`, `stage`).
5. **`notifications`**: Internal CRM notification audit log (`lead_id`, `notification_type`, `message`, `whatsapp_sent`, `whatsapp_message_id`, `whatsapp_status`).
6. **`communication_events`**: Authoritative outbound audit ledger (`lead_id`, `channel`, `message_type`, `recipient`, `subject`, `message_preview`, `delivery_status`, `external_id` [WAMID], `template_name`, `message_version` [>=255], `idempotency_key` unique, `correlation_id`, `provider_error_code`, `provider_error_title`, `provider_error_message`, `suppression_reason`, `retry_count`, `next_retry_at`, `meta_payload` JSONB).
7. **`message_lifecycles`**: Stage latency milestones (`message_id`, `request_id`, `status`, `received_at`, `queued_at`, `processing_at`, `retrieval_at`, `llm_at`, `validation_at`, `formatting_at`, `outbound_at`, `delivered_at`).
8. **`inbound_final_answer_events`**: Immutable inbound->final answer provenance (`inbound_wamid` unique, `outbound_wamid`, `canonical_faq_id`, `answer_status`, `intent_path`, `rag_score`).
9. **`lead_communication_queue`**: Durable sequential onboarding FIFO queue (`lead_id`, `priority` 1=fresh/2=recovery, `status`, `attempts`, `next_eligible_send_at`).
10. **`email_pacing_queue`**: Durable 3-minute paced welcome email queue (`lead_id` unique, `status`, `scheduled_at`, `attempts`).
11. **`whatsapp_pacing_state`**: Singleton global send clocks (`id=1` for candidate Meta lane, `id=2` for internal CRM Baileys lane; `last_send_at`, `last_relink_at`, `total_sends_count`).
12. **`lead_group_notification_queue`**: Durable 5-minute paced queue for `Crm Testing` alerts (`lead_id` unique, `payload_json`, `status`, `sent_at`).
13. **`dead_letter_queue`**: Permanent failure isolation (`task_type`, `lead_id`, `payload`, `error_message`, `retry_count`, `resolved`).
14. **`idempotency_keys`**: Webhook/API deduplication store.
15. **`job_locks`**: Distributed TTL lock table (`lock_key` unique, `expires_at`).
16. **`audit_logs`**: Immutable action audit trail.

#### C. Email & Awareness Drip
17. **`sent_emails`**: Status email deduplication (`lead_id`, `status_key`, `template_name`, `subject`, `followup_day`).
18. **`email_threads`**: Email thread state (`lead_id`, `subject`, `root_message_id`, `last_message_id`, `message_count`).
19. **`inbound_email_log`**: Processed IMAP emails (`message_id` unique, `email_hash`, `sender_email`, `status`).
20. **`lead_email_followups`**: 5-stage awareness email schedule (`lead_id`, `stage` 0–4, `stage_name`, `scheduled_at`, `status`, `sent_at`, `error_detail`).

#### D. Follow-Ups & Campaign Tables
21. **`lead_followup_schedule`**: Unified smart follow-up table (`lead_id`, `followup_type` [`INITIAL_5M/30M/1H/6H`, `POST_CONVERSATION_15M/1H`, `MEMORY_FOLLOWUP`, `STATUS_EMAIL_DAY_*`], `scheduled_at`, `status` [`PENDING|PROCESSING|DEFERRED|DEFERRED_WINDOW_CLOSED|SENT|SKIPPED|CANCELLED|FAILED`], `conversation_version`, `transport_mode`, `template_name`, `communication_event_id`).
22. **`lead_consent_records`**: Explicit affirmative marketing consent records (`lead_id`, `channel`, `consent_status`, `consent_source`, `captured_at`, `evidence_ref`).
23. **`historical_campaign_runs`**: Control/progress state (`campaign_id` unique, `status` [`CREATED|RUNNING|PAUSED|COMPLETED|CANCELLED|FAILED`], cursor IDs, counts).
24. **`historical_campaign_channel_pacing`**: Per-channel (`crm_group|email|whatsapp`) next-allowed send timestamp & totals.
25. **`historical_campaign_events`**: Per-lead, per-channel dispatch records (`UNIQUE(campaign_id, lead_id, channel)`, `idempotency_key`).

#### E. LangGraph Checkpointing & AI Telemetry
26. **`langgraph_checkpoints`**: Graph state checkpoints (`thread_id`, `checkpoint_ns`, `checkpoint_id`, `parent_checkpoint_id`, `checkpoint` JSONB, `metadata` JSONB).
27. **`langgraph_checkpoint_writes`**: Intermediate node writes (`thread_id`, `checkpoint_id`, `task_id`, `idx`, `channel`, `value` JSONB).
28. **`ai_event_logs`**: AI business events (`CONSULTATION_REQUESTED`, `STRONG_INTEREST_SIGNAL`, `handoff`).
29. **`ai_learning_records`**: Model confidence, outcome, and latency telemetry.
30. **`ai_response_feedbacks`**: Operator ratings and feedback on AI replies.

---

## 10. Complete REST API & WebSocket Reference

All core routers in `backend/app/api/` are **dual-mounted** at both root (`/leads`, etc.) and `/api/*` (for Nginx proxying).

| Domain | Router File | Key Endpoints |
| :--- | :--- | :--- |
| **Core & Health** | `main.py`, `health_extended.py` | `GET /`, `GET /health`, `GET /health/extended`, `GET /knowledge/diagnostics`, `GET /knowledge/stats`, `GET /knowledge/version`, `GET /knowledge/metrics`, `GET /admin/trace`, `GET /admin/trace/{request_id}`, `GET /admin/ab/summary`, `GET /admin/ab/recent`, `GET /admin/retrieval-metrics`, `WS /ws` |
| **Meta Cloud API** | `whatsapp_cloud.py` | `GET /webhook/whatsapp` (Meta verify challenge), `POST /webhook/whatsapp` (inbound messages, WAMID statuses, STOP/START, `account_update`) |
| **TeleCRM & Bridge Webhooks** | `webhooks.py` | `POST /webhooks/telecrm`, `POST /webhooks/telecrm/test`, `GET /webhooks/telecrm/status`, `POST /webhooks/whatsapp/incoming`, `GET /webhooks/debug` |
| **Leads & Follow-ups** | `leads.py`, `telecrm_sync.py` | `GET /leads/stats`, `GET/POST /leads/`, `GET /leads/{id}`, `PATCH /leads/{id}/status`, `GET /leads/{id}/conversations`, `GET /leads/{id}/timeline`, `GET /leads/{id}/awareness-status`, `POST /leads/{id}/handoff/complete`, `POST /leads/followups/recover`, `POST /leads/followups/{schedule_id}/recover`, `POST /leads/{id}/resend-greeting`, `GET /telecrm/status` |
| **Conversations & WhatsApp** | `conversations.py`, `whatsapp.py` | `POST /conversations/{lead_id}/respond`, `GET /conversations/ai/diagnostics/{lead_id}`, `POST /whatsapp/send`, `GET /whatsapp/status`, `POST /whatsapp/group/broadcast` |
| **Failure Forensics** | `whatsapp_failures.py` | `GET /whatsapp/failures/summary`, `GET /whatsapp/failures/leads`, `GET /whatsapp/failures/messages`, `GET /whatsapp/failures/{message_id}` |
| **Awareness Email** | `awareness.py` | `GET /awareness/status`, `GET /awareness/status/{lead_id}`, `GET /awareness/scheduler-stats`, `POST /awareness/trigger-cycle`, `POST /awareness/seed-all`, `GET /awareness/preview` |
| **Campaigns (Admin)** | `catchup.py`, `historical_telecrm_campaign.py` | `GET /catchup-campaign/status`, `GET/POST /catchup-campaign/dry-run`, `POST /catchup-campaign/execute`, `GET /catchup-campaign/recovery-audit`, `POST /catchup-campaign/recover`;<br>`GET /historical-telecrm-campaign/{status,dry-run,preview,events,audit}`, `POST /historical-telecrm-campaign/{start,pause,resume,cancel,opt-out,consent}` *(requires `X-Admin-Secret` or Bearer)* |
| **RAG Evaluation** | `rag_evaluation.py` | Mounted at `/rag-eval`, `/api/rag-eval`, `/api/v1/rag-eval`: `GET /dashboard`, `POST /run`, `GET /history`, `GET /runs/{run_id}`, `GET /compare`, `GET /live-telemetry`, `GET /dataset`, `GET /view` (HTML) |
| **Ops Diagnostics** | `diagnostic.py` | `GET /diagnostic` (HTML dashboard), `GET /diagnostic/metrics`, `GET /diagnostic/queue-health`, `POST /diagnostic/reconcile-fresh-leads`, `POST /diagnostic/reconcile-campaigns`, `GET /diagnostic/meta-templates`, `GET /diagnostic/whatsapp-health`, `POST /diagnostic/reconcile-failed-messages` |

---

## 11. Frontend Operations Portal (`frontend/`)

Built with **React 18**, **MUI v5 (`@mui/material` 5.14)**, **Recharts 2.10**, **Axios 1.6**, and **`react-scripts` 5.0.1** (dark glassmorphism design in `theme/theme.js`), served by Nginx (`frontend/nginx.conf`).

### Routes & Views (`src/App.js`, `src/components/`)
| Route | Component | Capabilities |
| :--- | :--- | :--- |
| `/dashboard` | `Dashboard.jsx` | 4-tab executive overview: KPI cards (`AnimatedCounter`), 7-day lead/message area chart, TeleCRM pipeline donut chart, recent inbound feed, WhatsApp/RAG/Delivery metrics, TeleCRM sync view, and Awareness funnel overview |
| `/leads` | `LeadList.jsx` | Searchable, status-filterable lead roster, manual lead creation, inline TeleCRM status editor, quick navigation to timeline |
| `/leads/:leadId/conversations` | `ConversationView.jsx` | Omnichannel chronological timeline (`WhatsApp`, `Email`, `CRM Group`, `Follow-ups`, `AI Responses`), Meta error explainer modals (`WhyButton` for `131049`/`131026`/`132001`), live cooldown countdown, manual `Resend Welcome Greeting`, and Handoff Complete toggle |
| `/whatsapp` | `WhatsAppChat.jsx` | Baileys bridge connection health monitor, direct template/message testing, internal CRM WhatsApp group broadcaster |
| `/awareness` | `AwarenessStatus.jsx` | 5-stage awareness email funnel tracker across leads, scheduler stats, manual cycle trigger & missing-sequence seeding |
| `/whatsapp-failures` | `WhatsAppFailures.jsx` | Meta WhatsApp error forensics (grouped by lead or by message, filtered by `CATEGORY_STYLES` and error code, slide-out payload detail modal) |
| `/rag-eval` | `RagEvaluationDashboard.jsx` | Enterprise RAG 5-tier diagnostic suite normalized via `ragEvalNormalizer.js`: Composite KPIs, Retrieval (Recall@K, MRR, nDCG@5/10), Answer Faithfulness/Hallucination, Routing F1, Reliability, Latency Percentiles (`P50/P95/P99`), run comparison, and benchmark trigger |

### Navigation, Global State & Proxy
- `AppLayout.jsx` wraps all views in `ErrorBoundary` and integrates `SystemHealthPanel`, `CommandPalette` (keyboard command launcher), `NotificationCenter` (WebSocket toast/drawer), `Breadcrumbs`, and `FloatingActionMenu`.
- Nginx (`frontend/nginx.conf`) serves `/usr/share/nginx/html` with SPA fallback (`try_files $uri $uri/ /index.html`), proxies `/api/` -> `http://backend:8000/`, upgrades `/ws` -> `http://backend:8000/ws`, and terminates TLS on port `443` for `/webhook/` -> `http://backend:8000/webhook/` (port `80` returns `301 https://...` on `/webhook/`).

---

## 12. Templates, Knowledge Base Assets, CLI Scripts & Test Suite

- **Meta WhatsApp Templates (`meta_template_registry.py`, `WHATSAPP_TEMPLATES.md`)**: Covers Fresh Lead (`aa_freshlead_welcome_v1`, `aa_freshlead_day1..40_followup`), Presentation Scheduled (`aa_pres_sched_day1..30_followup`, `aa_pres_done_day4_followup`), Call Not Picked (`aa_call_not_picked`, `aa_cnp_day3..30_followup`), Fee Pending (`aa_fee_pending_reminder`, `aa_fee_pending_day2..4_followup`), and Won Onboarding (`aa_won_onboarding_v3`).
- **Local Text Templates (`backend/templates/whatsapp/`)**: `greeting.txt`, `crm_notification.txt`, `crm_notification_lead_replied.txt`.
- **Email Templates (`backend/templates/email/`)**: `welcome.html`, `awareness/` (`awareness_email_layout.html`, `stage0..stage4` `.html`/`.txt`), `consideration/` (`1..4`), `discussion/` (`1..4`), `purchase/` (`1..4`), and `status/` (`base_status.html`, `status_email_layout.html`, plus 13 status templates: `fresh`, `call_back_later`, `call_not_picked`, `fee_issue`, `fee_negotiation`, `fee_pending`, `future_prospect`, `lost`, `not_interested`, `payment_received`, `presentation_done`, `presentation_scheduled`, `won`).
- **Knowledge Base PDFs (`Knowledge base/`)**:
  - `Faq/`: `FAQ 2026.pdf`, `Major FQQs for automation.pdf`, `VS_Major FAQS for Automation.pdf`, `What's app QC.pdf`, `Whats app Chatbot Document.pdf`
  - `Organisation Details/`: `AA NationwideGenAI Brochure 2026 Final.pdf`, `Analytics_Avenue_Website_Knowledge_Base.pdf`
- **Operational Scripts (`backend/scripts/`, 18 scripts)**: Includes `download_models.py`, `sync_meta_templates.py`, `register_new_meta_templates.py`, `apply_historical_cutoff.py`, `backfill_missed_followups.py`, `reconcile_stale_followup_leads.py`, `run_catchup_campaign.py`, `evaluate_pipeline_observability.py`, `run_phase5_verification.py`, `live_e2e_forensic_verification.py`, `verify_production_forensic_pipeline.py`, `verify_status_email_triggers.py`, `preview_email_template.py`.
- **Automated Test Suite (`backend/tests/`)**: ~195 test and forensic verification scripts covering LangGraph orchestration, RAG golden datasets (`test_held_out_40.py`, `test_retrieval_benchmark_50.py`), Tasks T1–T10, Meta Cloud webhooks, WAMID concurrency, pacing isolation, email rendering, and follow-up lifecycles.

---

## 13. Environment Configuration Reference (`.env`)

Key configuration variables defined in `backend/app/config.py` and `.env.docker`:

| Category | Variable(s) | Default / Notes |
| :--- | :--- | :--- |
| **Database** | `DATABASE_URL`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `postgresql://user:pass@postgres:5432/crm_whatsapp` |
| **Safety Switches (Fail-Closed)** | `OUTBOUND_AUTOMATION_ENABLED`, `WELCOME_ONLY_AUTOMATION_ENABLED`, `TELECRM_POLLING_ENABLED`, `CATCHUP_CAMPAIGN_ENABLED`, `HISTORICAL_TELECRM_CAMPAIGN_ENABLED`, `FOLLOWUP_ACTIVATION_CUTOFF` | All outbound switches default `false`; cutoff `2026-08-26T17:00:00+05:30` |
| **TeleCRM** | `TELECRM_ENTERPRISE_ID`, `TELECRM_AUTH_TOKEN`, `TELECRM_POLL_INTERVAL_SECONDS`, `TELECRM_API_URL`, `TELECRM_WEBHOOK_SECRET`, `INITIAL_SYNC_SKIP_COMMUNICATION` | Polling interval `30s`; initial sync skip `true` |
| **WhatsApp Cloud API** | `WHATSAPP_TRANSPORT`, `WHATSAPP_CLOUD_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `META_WABA_ID`, `WHATSAPP_CLOUD_VERIFY_TOKEN`, `META_APP_SECRET`, `WHATSAPP_CLOUD_API_VERSION`, `META_GREETING_TEMPLATE_NAME` | `cloud_api`, `v21.0`, `aa_freshlead_welcome_v1` |
| **Baileys Bridge & Groups** | `WHATSAPP_BRIDGE_URL`, `CRM_NEW_LEAD_GROUP`, `CRM_UPDATES_GROUP`, `WHATSAPP_BRIDGE_ALLOWED_GROUPS`, `BRIDGE_STABILIZATION_SECONDS` | `http://whatsapp-bridge:3001`, `Crm Testing`, `Crm Updates`, `30s` |
| **LLM & Budget (Groq)** | `GROQ_API_KEY`, `GROQ_API_KEY_FALLBACK`, `GROQ_MODEL`, `GROQ_TPM_LIMIT`, `GROQ_REQUEST_TIMEOUT`, `AI_WORKER_CONCURRENCY` | `openai/gpt-oss-120b`, `7000` TPM, `15s` timeout, `4` workers |
| **RAG & Phase 5 Flags** | `APP_VERSION`, `KB_VERSION`, `RAG_VERSION`, `SEMANTIC_CACHE_VERSION`, `ALLOW_VERSION_SKEW`, `RAG_CHUNK_MIN_SCORE`, `RAG_RELEVANCE_THRESHOLD`, `RAG_RERANK_TIMEOUT_MS`, `HF_HUB_OFFLINE`, `ENABLE_CANONICAL_FAST_PATH`, `ENABLE_PERSONA_EXTRACTION_FOR_RETRIEVAL`, `ENABLE_RERANKER_SCORE_CALIBRATION`, `ENABLE_GUARDRAILS`, `ENABLE_PIPELINE_TRACE` | Version `"7.3.0-followup-reactivation"`, `0.30` / `0.505` / `3500ms`, `HF_HUB_OFFLINE=1` |
| **Email (SMTP/IMAP)** | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_TLS`, `SMTP_FROM_EMAIL`, `SMTP_FROM_NAME`, `EMAIL_CC_RECIPIENTS`, `IMAP_ENABLED`, `IMAP_HOST`, `IMAP_PORT`, `IMAP_POLL_INTERVAL_SECONDS` | `587` TLS, `993` IMAP SSL, `30s` poll |
| **Pacing & Business Hours** | `WHATSAPP_SEND_INTERVAL_SECONDS`, `WHATSAPP_POST_RELINK_INTERVAL_SECONDS`, `WHATSAPP_MAX_SENDS_PER_HOUR`, `MAX_MESSAGES_PER_HOUR`, `MAX_MESSAGES_PER_DAY`, `MAX_NEW_CONTACTS_PER_DAY`, `WARMUP_MODE_ENABLED`, `BUSINESS_HOURS_START`, `BUSINESS_HOURS_END`, `AWARENESS_SEND_WINDOW_START_HOUR`, `AWARENESS_SEND_WINDOW_END_HOUR` | WA `300s`/`600s` (`8/hr`), Business `[9, 22)` IST, Awareness `[9, 21)` IST |
| **Follow-up Timings** | `FOLLOWUP_5M_DELAY_MINUTES`, `FOLLOWUP_30M_DELAY_MINUTES`, `FOLLOWUP_1H_DELAY_MINUTES`, `FOLLOWUP_6H_DELAY_MINUTES`, `POST_CONVERSATION_15M_DELAY_MINUTES`, `POST_CONVERSATION_1H_DELAY_MINUTES`, `WHATSAPP_131049_RETRY_COOLDOWN_HOURS`, `HANDOFF_TIMEOUT_HOURS` | `5`, `30`, `60`, `360` min; `15`, `60` min; `24h` cooldown; `24h` handoff timeout |
| **Security & Auth** | `ADMIN_API_SECRET`, `CORS_ALLOWED_ORIGINS`, `ALLOW_WILDCARD_CORS` | Admin Bearer/`X-Admin-Secret` token required for campaign endpoints |

---

## 14. Complete Deployment Guide

### 14.1 Prerequisites
- **Server**: Ubuntu Linux (e.g., AWS EC2 instance; `frontend/Dockerfile` sets `NODE_OPTIONS=--max-old-space-size=1024` for `t3.small` compatibility, recommend >= 4 GB RAM + swap for `torch` + `BAAI/bge-m3` + `bge-reranker-base`).
- **Software**: Docker Engine + Docker Compose v2 plugin, Certbot (for Let's Encrypt HTTPS).
- **External Accounts**:
  1. **Meta WhatsApp Business Account (WABA)**: Phone Number ID, WABA ID, permanent System User Access Token (`whatsapp_business_messaging`), App Secret, approved templates (`en_US`).
  2. **TeleCRM**: Enterprise ID and Search/Autoupdate Bearer token.
  3. **Groq**: Primary (and optional fallback) API key(s).
  4. **Email**: Gmail App Password / SMTP + IMAP credentials.
  5. **WhatsApp Mobile Account**: Dedicated WhatsApp number to pair Baileys QR code for `Crm Testing` and `Crm Updates` internal groups.

### 14.2 Step 1 — Server Preparation & TLS Certificate (HTTPS Required by Meta)
Meta requires an HTTPS webhook callback URL. `frontend/nginx.conf` is configured for Let's Encrypt bind-mounted from `/etc/letsencrypt` (update `server_name` / cert path in `frontend/nginx.conf` if changing the hostname from `100.56.188.173.nip.io`):
```bash
# On EC2 host (ports 80 and 443 open in Security Group)
sudo apt-get update && sudo apt-get install -y certbot
sudo certbot certonly --standalone -d <YOUR_PUBLIC_IP>.nip.io
# Verify certs exist:
ls -la /etc/letsencrypt/live/<YOUR_PUBLIC_IP>.nip.io/
```
*(Ensure `./frontend/nginx.conf` `ssl_certificate` and `ssl_certificate_key` match your domain.)*

### 14.3 Step 2 — Clone, Configure `.env` & Pre-Download Offline BGE Models
```bash
cd /home/ubuntu/whatsappai   # Working dir expected by crm-app.service & deploy script
cp .env.docker .env          # Populate ALL secrets (DB, Groq, TeleCRM, Meta WABA, SMTP/IMAP, ADMIN_API_SECRET)
```
Pre-populate `./backend/models` on the host before starting (since `HF_HUB_OFFLINE=1` prevents runtime downloads):
```bash
python3 backend/scripts/download_models.py
# Verifies snapshots inside MODELS_DIR (/app/models or ./backend/models):
# - BAAI/bge-m3 @ 5617a9f61b028005a4858fdac845db406aefb181
# - BAAI/bge-reranker-base @ 2cfc18c9415c912f9d8155881c133215df768a70
```
*(Safety first: verify `.env` initially has `OUTBOUND_AUTOMATION_ENABLED=false`, `TELECRM_POLLING_ENABLED=false`, `CATCHUP_CAMPAIGN_ENABLED=false`, `HISTORICAL_TELECRM_CAMPAIGN_ENABLED=false`.)*

### 14.4 Step 3 — Build & Launch Docker Stack + Auto-Start Service
```bash
docker compose build
docker compose up -d
docker compose ps
```
To register automatic startup across EC2 reboots using `crm-app.service`:
```bash
sudo cp crm-app.service /etc/systemd/system/crm-app.service
sudo systemctl daemon-reload
sudo systemctl enable crm-app.service
sudo systemctl start crm-app.service
```

### 14.5 Step 4 — Pair Baileys Bridge (Internal CRM Groups) & Verify Health
1. View Baileys logs to scan the QR code with WhatsApp on the operator device:
   ```bash
   docker compose logs -f whatsapp-bridge
   ```
2. Verify internal group names match `.env` (`CRM_NEW_LEAD_GROUP="Crm Testing"`, `CRM_UPDATES_GROUP="Crm Updates"`):
   ```bash
   docker compose exec whatsapp-bridge curl -s http://localhost:3001/groups
   ```
3. Verify FastAPI health, RAG readiness, and index diagnostics:
   ```bash
   curl -s https://<YOUR_DOMAIN>/api/health
   curl -s https://<YOUR_DOMAIN>/api/health/extended
   curl -s https://<YOUR_DOMAIN>/api/knowledge/diagnostics
   ```
   Confirm `RAG_READY` is `true` and zero version skew errors appear in `docker compose logs backend`.

### 14.6 Step 5 — External Webhook & Meta Template Setup
1. **Sync & Verify Meta Templates**:
   ```bash
   docker compose exec backend python scripts/sync_meta_templates.py
   docker compose exec backend python scripts/register_new_meta_templates.py
   ```
2. **Meta Developer Console** (also see `META_CONFIGURATION_CHECKLIST.md`):
   - Switch App Mode from **Development** to **Live** (or allowlist test numbers during QA to prevent error `#131030`).
   - Under **WhatsApp -> Configuration -> Webhook**:
     - Callback URL: `https://<YOUR_DOMAIN>/webhook/whatsapp`
     - Verify Token: exact value of `WHATSAPP_CLOUD_VERIFY_TOKEN`
     - Subscribe to fields: `messages` (and `account_update` / `message_template_status_update` as available).
3. **TeleCRM**: Prefer `TELECRM_POLLING_ENABLED=true`; if using webhook push, configure `https://<YOUR_DOMAIN>/api/webhooks/telecrm`.

### 14.7 Step 6 — Safe Production Activation Checklist
1. **Historical Cutoff Lock**: If importing an existing TeleCRM backlog, run initial sync with `INITIAL_SYNC_SKIP_COMMUNICATION=true` and verify past records are marked `historical_import=True`:
   ```bash
   docker compose exec backend python scripts/apply_historical_cutoff.py
   ```
2. **Verify Dry-Runs Before Enabling Campaigns**:
   - Inspect `/diagnostic` and `/whatsapp-failures` in the web UI.
   - Run `GET /api/catchup-campaign/dry-run` or `deploy_historical_telecrm_campaign.sh` (which runs DB `pg_dump` backup, migrations, and authenticated `/dry-run` + `/audit` checks while keeping automation flags `false`).
3. **Enable Live Automation**: Update `.env` (`TELECRM_POLLING_ENABLED=true`, `OUTBOUND_AUTOMATION_ENABLED=true`), then recreate only the backend:
   ```bash
   docker compose up -d --no-deps backend
   ```

### 14.8 Local Development Setup (Without Docker)
1. **PostgreSQL**: Start local PostgreSQL 15 and set `DATABASE_URL` in `backend/.env`.
2. **Backend**:
   ```bash
   cd backend
   pip install -r requirements.txt
   python scripts/download_models.py
   python run.py   # Starts Uvicorn on :8000 with hot reload
   ```
3. **WhatsApp Bridge**:
   ```bash
   cd whatsapp-bridge
   npm install
   npm start       # Starts Express + Baileys on :3001
   ```
4. **Frontend**:
   ```bash
   cd frontend
   npm install --legacy-peer-deps
   npm start       # Starts React dev server on :3000
   ```
