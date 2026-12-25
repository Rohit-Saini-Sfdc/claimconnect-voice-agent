# Technical Design Document (TDD)
## ClaimConnect Voice Agent — System Architecture, Protocols, Data Layer & Implementation Plan

| Field | Value |
| --- | --- |
| **Document ID** | `03-TECH-DESIGN` |
| **Version** | `1.2 (Milestone 2 LangGraph & Guardrails Implemented)` |
| **Date** | `2026-12-24` |
| **Depends On** | [01-FRD.md](./01-FRD.md) (v1.4) & [02-SPECS.md](./02-SPECS.md) (v1.3) |
| **Project Repo** | https://github.com/Rohit-Saini-Sfdc/claimconnect-voice-agent |
| **Status** | Active Reference *(Milestone 2 live on `app/agent/graph.py` + `app/db/`; Milestone 3 next)* |

---

## 1. High-Level System Architecture

```mermaid
flowchart LR
    Caller["Caller Phone (PSTN / Mobile)"]
    TwilioVoice["Twilio Voice + Conversation Relay"]
    TwilioVerify["Twilio Verify (SMS OTP)"]
    TwilioMsg["Twilio Messaging (Inbound MMS / Best-Effort SMS)"]

    subgraph Railway["Railway Deployment"]
        subgraph FastAPI["FastAPI Backend (Python / Uvicorn)"]
            Twiml["POST /twiml"]
            WS["WSS /ws (Conversation Relay Loop)"]
            MMS["POST /mms (Inbound Photo Webhook)"]
            Reg["ActiveCallRegistry (caller_phone -> CallSession)"]
            API["Dashboard REST + SSE (/api/*)"]
            LG["LangGraph Orchestrator + Guardrail Tool Registry"]
            LLMFactory["Model-Agnostic LLM/Vision Factory"]
            Tel["TelemetryCollector + EventBus"]
        end
        PG[("PostgreSQL + pgvector\n(Policies, Coverages, Vehicles,\nClaims, Photos, Audit, Checkpoints, RAG)")]
        Vol[("Persistent Volume\n(MMS Damage Photos)")]
        UI["Live Adjuster Review Dashboard\n(HTML/CSS/JS + SSE)"]
    end

    LLM["LLM & Vision API\n(Gemini Default | OpenAI | Claude)"]
    Mem0["Mem0 Cross-Call Memory\n(Async Read/Write)"]
    LangSmith["LangSmith Tracing & Evals"]

    Caller <-->|"Real-time Voice + DTMF"| TwilioVoice
    Caller <-->|"Mid-Call Photo MMS / Receipt SMS"| TwilioMsg
    TwilioVerify -->|"OTP SMS"| Caller

    TwilioVoice -->|"1. HTTP POST"| Twiml
    TwilioVoice <-->|"2. JSON Stream (setup, prompt, dtmf, interrupt, text, end)"| WS
    TwilioMsg -->|"Inbound MMS Webhook"| MMS

    WS <--> Reg
    MMS --> Reg
    WS --> LG
    MMS --> LLMFactory
    LG --> LLMFactory
    LG --> TwilioVerify
    LG --> TwilioMsg
    LLMFactory <--> LLM
    LG <--> PG
    MMS --> Vol
    WS -.->|"Async setup read & post-call write"| Mem0
    LG --> Tel
    Tel --> API
    API <--> UI
    LG -.->|"Traces & Eval Runs"| LangSmith
```

### Key Architectural Principles
1. **Twilio Owns Telephony; FastAPI + LangGraph Own Intelligence & Compliance:** Conversation Relay handles STT, TTS, turn-taking, DTMF, and barge-in so our backend exchanges clean streaming text JSON without managing raw audio codecs.
2. **Deterministic Compliance in Code, Natural Speech in LLM:** All 5 guardrails (`GR-01`–`GR-05`) are enforced in Python state routing and tool permission gates — never relying on prompt text alone.
3. **Structured SQL First, Vector RAG Second:** Authoritative policy status, start/end dates, coverages, dollar limits, deductibles, and active vehicles live in PostgreSQL (`FR-15`, `FR-16`); `pgvector` RAG answers unstructured policy clause questions only (`GR-05`). No MCP required in V1.
4. **Non-Blocking Live Voice Latency:** Stream LLM tokens directly to Conversation Relay (`last: false` → `last: true`), emit instant spoken fillers before MMS vision runs, read Mem0 once at `setup` with a hard 1.5s timeout, and execute Mem0 writes + best-effort SMS asynchronously.

---

## 2. Target Repository Structure

```text
claimconnect-voice-agent/
├── docs/
│   ├── 01-FRD.md
│   ├── 02-SPECS.md
│   └── 03-TECH-DESIGN.md
├── app/
│   ├── main.py                     # FastAPI app, lifespan (DB init/seed), routers, static mount
│   ├── config.py                   # Pydantic Settings (.env / Railway env vars)
│   ├── telephony/
│   │   ├── twiml_routes.py         # POST /twiml (returns ConversationRelay XML)
│   │   ├── ws_handler.py           # WSS /ws event loop, barge-in, anti-loop silence timer
│   │   ├── mms_routes.py           # POST /mms inbound photo download, vision trigger, WS bridge
│   │   ├── call_registry.py        # ActiveCallRegistry (E.164 phone -> live CallSession)
│   │   ├── twilio_clients.py       # Twilio Verify OTP, best-effort SMS, signature validator
│   │   └── silence_guard.py        # Bounded silence check-in & post-wrap-up auto-disconnect
│   ├── agent/
│   │   ├── llm_factory.py          # Model-agnostic chat + vision factory (Gemini / OpenAI / Claude)
│   │   ├── state.py                # ClaimAgentState TypedDict & stage enum (18 stages)
│   │   ├── graph.py                # LangGraph StateGraph (router, streaming turn, guardrail gates)
│   │   ├── tool_registry.py        # Stage-gated Python tool execution & audit logging
│   │   ├── prompts.py              # Warm, non-scripted Sarah prompt + GR-03 vision prompt
│   │   └── vision_service.py       # Strict JSON observable-damage extractor (no fault/cost)
│   ├── services/
│   │   ├── verification_service.py # Hybrid Verify OTP + PIN fallback + 3-attempt lockout
│   │   ├── policy_service.py       # Policy, coverage limits, active date & vehicle verification + demo auto-provision
│   │   ├── claim_service.py        # Draft persistence, duplicate check, confirmation digest, CLM-XXXX creation
│   │   ├── rag_service.py          # pgvector policy document chunking & retrieval
│   │   ├── memory_service.py       # Mem0 async wrapper with graceful timeout fallback
│   │   └── telemetry_service.py    # TTFT, tokens, interruptions, tool counts, provider pricing, EventBus
│   ├── db/
│   │   ├── database.py             # Async SQLAlchemy / psycopg3 pool + pgvector setup
│   │   ├── models.py               # Relational tables (Policy, PolicyCoverage, Vehicle, Claim, etc.)
│   │   └── seed.py                 # Standard policy clauses (RAG) + QA personas (lapsed, listed_driver)
│   ├── api/
│   │   └── dashboard_routes.py     # GET /api/claims, PATCH /api/claims/{id}/status, SSE /api/events/stream, photos
│   └── static/
│       └── dashboard.html          # Live Adjuster Review Dashboard (Judge strip, Live monitor, Claims, Telemetry)
├── evals/
│   ├── dataset.py                  # 19 canonical scenarios (EVAL-01 through EVAL-19)
│   └── run_evals.py                # Automated local + LangSmith guardrail evaluation runner
├── tests/                          # Pytest unit, API, WebSocket, MMS, and guardrail tests
├── BUILD_STEPS.md
├── LICENSE                         # MIT License (required by hackathon rules)
├── README.md
├── pyproject.toml / requirements.txt
└── .env.example
```

---

## 3. Telephony & Real-Time Protocol Design

### 3.1 Inbound Call Handshake (`POST /twiml`)
1. Validate `X-Twilio-Signature` header (enforced in production; configurable bypass only for local unit tests).
2. Respond with `application/xml` TwiML:
   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <Response>
     <Connect>
       <ConversationRelay
         url="wss://{PUBLIC_DOMAIN}/ws"
         transcriptionProvider="Deepgram"
         speechModel="nova-3-general"
         ttsProvider="ElevenLabs"
         dtmfDetection="true"
         interruptible="true"
         welcomeGreeting="Hi, this is Sarah with ClaimConnect AI. Are you calling to report a new accident or check on an existing claim?"
       />
     </Connect>
   </Response>
   ```
   *(Note: If returning-caller greeting personalization is preferred before first audio, `welcomeGreeting` can be omitted and emitted directly upon `setup` after a fast DB/Mem0 lookup ≤ 300ms.)*

### 3.2 WebSocket Event Loop (`WSS /ws`)
Each active call instantiates a `CallSession` stored in `ActiveCallRegistry` keyed by normalized E.164 `caller_phone` (and `call_sid`):

| Twilio Event | Direction | Server Behavior |
| --- | --- | --- |
| `setup` | Twilio → FastAPI | Extract `callSid`, `from`, `to`. Register in `ActiveCallRegistry`. Run fast parallel lookup: Postgres (existing policy/draft/claims) + Mem0 (hard 1.5s timeout). Broadcast `call_started` SSE event to Dashboard. |
| `prompt` | Twilio → FastAPI | Reset silence timer. Ignore empty/whitespace noise. Cancel any stale turn task. Launch `asyncio.Task` running LangGraph + streaming response tokens to Twilio as `{"type": "text", "token": chunk, "last": false}` and final `{"type": "text", "token": "", "last": true}`. Record TTFT & tokens in `TelemetryCollector`. |
| `dtmf` | Twilio → FastAPI | Buffer keypad digits during `IDENTITY_VERIFICATION` (submit automatically on `#`, 4/6 digits, or 2s inter-digit timeout) and feed into `verify_caller` tool seamlessly. |
| `interrupt` | Twilio → FastAPI | Immediately `cancel()` active streaming task (`CancelledError` handled cleanly). Truncate last stored assistant message to `utteranceUntilInterrupt`. Increment `interrupted_responses` telemetry counter. |
| `close` / disconnect | Twilio → FastAPI | Unregister from `ActiveCallRegistry`. Cancel silence timer. If `is_verified == True` and incomplete incident fields/photos exist without submission, persist `status = "draft"` (`J6`). Fire background `asyncio.create_task` to save Mem0 summary and flush LangSmith trace. |

#### Live Call Sequence Diagram (`app/main.py` End-to-End Flow)

```mermaid
sequenceDiagram
    actor Caller as Caller Phone
    participant Twilio as Twilio Conversation Relay
    participant FastAPI as FastAPI (app/main.py)
    participant Guard as SilenceGuard
    participant LLM as llm_factory.py (Gemini)

    Caller->>Twilio: 1. Dials +1 507-690-6958
    Twilio->>FastAPI: 2. HTTP POST /twiml
    FastAPI-->>Twilio: 3. XML ConversationRelay (wss:///ws, welcomeGreeting, interruptSensitivity="medium")
    Twilio-->>Caller: 4. Speaks welcomeGreeting via TTS
    Twilio->>FastAPI: 5. Opens WSS /ws & sends setup (callSid)
    FastAPI->>Guard: 6. arm(spoken_text=WELCOME_GREETING)

    loop Each Conversational Turn
        Caller->>Twilio: 7. Speaks naturally
        Twilio->>FastAPI: 8. JSON prompt (voicePrompt text)
        FastAPI->>Guard: 9. cancel() pending silence timers
        Note over FastAPI: 10. Buffer 0.6s-1.0s via cancel_debounce() & merge into history
        FastAPI->>LLM: 11. stream_reply(history, SARAH_SYSTEM_PROMPT)
        opt TTFT > 2.5s (Upstream Tail Spike)
            FastAPI->>LLM: 11b. Launch silent parallel hedged retry (first token wins)
        end
        loop Streaming Tokens
            LLM-->>FastAPI: 12. Text chunk
            FastAPI-->>Twilio: 13. type=text, token=chunk, last=false
            Twilio-->>Caller: 14. Immediate TTS audio playback
        end
        FastAPI-->>Twilio: 15. type=text, token=tail, last=true
        FastAPI->>Guard: 16. arm(wrapup, spoken_text=full_reply)

        opt Caller Interrupts (Barge-In)
            Caller->>Twilio: Speaks while Sarah is talking
            Twilio-->>Caller: Cuts TTS audio immediately
            Twilio->>FastAPI: JSON interrupt (utteranceUntilInterrupt = heard)
            Note over FastAPI: cancel_active_turn(), cancel SilenceGuard, trim history to heard
        end

        opt Caller Silent After TTS Finishes
            Note over Guard: Waits estimated TTS playback + 15s silence
            Guard->>FastAPI: on_checkin() appends check-in to history
            Guard-->>Twilio: type=text, token="Take your time...", last=true
            Twilio-->>Caller: Speaks gentle check-in
        end
    end

    Caller->>Twilio: "No, that's all. Goodbye."
    Twilio->>FastAPI: JSON prompt
    FastAPI->>LLM: stream_reply(...)
    LLM-->>FastAPI: "Take care! [[END_CALL]]"
    Note over FastAPI: Strips [[END_CALL]] (blocked if reply ends with '?')
    FastAPI-->>Twilio: type=text, token="Take care!", last=true
    FastAPI-->>Twilio: type=end
    Twilio-->>Caller: Plays goodbye & disconnects cleanly
```

### 3.3 Anti-Repeat Silence & Auto-Disconnect State Machine (`FR-13`)
- Starts ticking **only after** estimated TTS playback finishes (`len(spoken_text) / 13.0 + 1.5s`) and Sarah is waiting for the caller:
  - **Normal Stage:**
    - `t = +15s` post-playback silence → send one short check-in (*"Take your time — I'm still here whenever you're ready."*) — logged into `history`, **never repeats the previous question**.
    - `t = +15s` after check-in #1 → send second short check-in (*"Just checking — are you still on the line?"*) — logged into `history`.
    - `t = +10s` after check-in #2 → persist verified draft if any, say warm closing, and send `{"type": "end"}`.
  - **`WRAP_UP` Stage (immediately after `CLAIM_SUBMIT`, `CLAIM_STATUS_LOOKUP`, or `"anything else"`):**
    - Sarah proactively asks *"Is there anything else I can help you with today?"* in the same closing turn.
    - If caller replies *"No"* / *"That's all"* → warm goodbye → send `{"type": "end"}`.
    - If caller stays silent for `10s` after wrap-up playback → warm goodbye → send `{"type": "end"}`.
- Any incoming `prompt`, `dtmf`, or inbound `MMS` immediately resets the silence counter to `0`.

### 3.4 Mid-Call MMS Photo Bridge (`POST /mms`)
1. Validate `X-Twilio-Signature`. Parse `From` (E.164), `MessageSid`, `NumMedia`, `MediaUrl0..N`, `MediaContentType0..N`.
2. Reject non-image MIME types gracefully (allow `image/jpeg`, `image/png`, `image/webp`; max 10 MB per image, max 5 images/claim).
3. Look up `session = ActiveCallRegistry.get_by_phone(from_phone)`.
4. **If call is active (and `is_verified == True`):**
   - **Within ≤ 1.0s:** Send anti-dead-air filler over `session.ws`: `{"type": "text", "token": "Got your photo — give me just a second to take a look.", "last": true}` (resets silence timer).
   - Download media bytes via `httpx.AsyncClient` using Twilio Basic Auth (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`).
   - Persist image to `PHOTO_STORAGE_DIR/{claim_or_draft_id}/{photo_id}.{ext}`.
   - Invoke `vision_service.analyze_damage(image_bytes, mime_type)` returning strict `GR-03` JSON (`is_vehicle_photo`, `damaged_areas`, `observable_damage`, `severity_band`, `image_quality_note`).
   - Persist `PhotoEvidence` row in Postgres & emit `photo_attached` SSE event (Dashboard shows thumbnail + damage tags immediately!).
   - Inject structured tool/system event into the active call's LangGraph state and stream Sarah's spoken observable-damage confirmation (+ *"I can't determine repair cost or fault from a photo"*) over `session.ws`.
5. **If no active call:** Check Postgres for caller's latest open claim/draft; if found, attach photo + run vision + update Dashboard.
6. Return empty `200 OK` TwiML `<Response/>` to Twilio Messaging webhook (avoids unsolicited outbound SMS reply on A2P-unregistered numbers!).

---

## 4. LangGraph Architecture & Deterministic Guardrail Enforcement (`app/agent/graph.py`)

### 4.1 The 4-Node LangGraph Execution Loop (Runs on Every Caller Turn)

```mermaid
flowchart LR
    Start(["START"]) --> Router["1. guardrail_router\n(Check safety, auth, stage)"]
    Router -->|"Hard stop (911 / lockout)"| Finalize["4. finalize_node\n(GR-03 check & end token)"]
    Router -->|"Normal turn"| Agent["2. agent_node\n(Ask LLM + allowed tools)"]
    Agent -->|"Tool requested"| Tools["3. tool_gate\n(Run DB / Verify / RAG)"]
    Tools -->|"State updated"| Router
    Agent -->|"Spoken reply"| Finalize
    Finalize --> Done(["END"])
```

- **How to read it:** Every time the caller finishes speaking, Python checks rules first (`1`). If safe, the LLM runs (`2`). If the LLM needs data or wants to save something, it calls a gated tool (`3`), which updates state and loops back to (`1`) so Sarah speaks with fresh facts. Finally (`4`) verifies compliance and streams the reply to Twilio.

### 4.2 Call Stage State Transition Diagram (All 18 Stages in `app/agent/state.py`)

```mermaid
stateDiagram-v2
    [*] --> GREETING_AND_INTENT

    GREETING_AND_INTENT --> SAFETY_TRIAGE: New accident
    GREETING_AND_INTENT --> IDENTITY_VERIFICATION: Existing claim or policy Q&A

    SAFETY_TRIAGE --> SAFETY_ESCALATION: Injury or danger (GR-01)
    SAFETY_TRIAGE --> IDENTITY_VERIFICATION: Everyone safe

    IDENTITY_VERIFICATION --> AUTH_FAILED_CALLBACK: 3 wrong codes (GR-02)
    IDENTITY_VERIFICATION --> POLICY_LOAD: OTP or PIN verified

    POLICY_LOAD --> NOT_AUTHORIZED_CALLBACK: Role cannot manage claims (FR-17)
    POLICY_LOAD --> CLAIM_STATUS_LOOKUP: Existing claim intent
    POLICY_LOAD --> DRAFT_RESUME_PROMPT: Open draft found (J6)
    POLICY_LOAD --> VEHICLE_SELECTION: 2+ active vehicles (FR-15)
    POLICY_LOAD --> INCIDENT_INTAKE: 1 active vehicle

    DRAFT_RESUME_PROMPT --> VEHICLE_SELECTION: Start fresh
    DRAFT_RESUME_PROMPT --> INCIDENT_INTAKE: Resume draft

    VEHICLE_SELECTION --> INCIDENT_INTAKE: Active vehicle selected

    INCIDENT_INTAKE --> POLICY_QA: Policy or deductible question (GR-05)
    POLICY_QA --> INCIDENT_INTAKE: Answer given, resume intake
    INCIDENT_INTAKE --> EVIDENCE_COLLECTION: All accident details collected

    EVIDENCE_COLLECTION --> DUPLICATE_CHECK: Photo attached or skipped

    DUPLICATE_CHECK --> DUPLICATE_CONFIRM: Matching claim found (FR-14)
    DUPLICATE_CHECK --> CONFIRMATION_READBACK: No duplicate found

    DUPLICATE_CONFIRM --> WRAP_UP: Same accident
    DUPLICATE_CONFIRM --> CONFIRMATION_READBACK: Separate accident

    CONFIRMATION_READBACK --> INCIDENT_INTAKE: Caller edits detail (invalidates digest)
    CONFIRMATION_READBACK --> CLAIM_SUBMIT: Explicit YES (GR-04)

    CLAIM_SUBMIT --> WRAP_UP: CLM-XXXX created
    CLAIM_STATUS_LOOKUP --> WRAP_UP: Live status read
    SAFETY_ESCALATION --> [*]
    AUTH_FAILED_CALLBACK --> [*]
    NOT_AUTHORIZED_CALLBACK --> [*]
    WRAP_UP --> [*]: Goodbye or 10s silence
```

### How Each Guardrail Is Enforced in Code (Zero Prompt-Only Trust)
| Guardrail | Deterministic Code Enforcement Boundary |
| --- | --- |
| **`GR-01` Safety First** | Router checks `safety_status == "unsafe"` AND runs a lightweight injury/danger classifier/keyword check **before** routing to verification or intake. `safety_status = "unsafe"` is sticky in state; intake tools raise `GuardrailBlockedError` if unsafe. |
| **`GR-02` Hard Auth Gate** | `tool_registry.py` binds **only** `[send_verification_otp, verify_caller_code]` while `is_verified == False`. All policy, vehicle, RAG, draft, status, and claim tools are literally absent from the bound tool list and also assert `state["is_verified"] is True` inside Python handlers. |
| **`GR-03` No Fault / No Cost** | `vision_service.py` enforces Pydantic structured output with only observable fields (no `cost_estimate` or `fault` fields exist). Output guard checks spoken responses for forbidden payout/fault patterns and logs `GR-03 enforced` audit events. |
| **`GR-04` Confirmation Gate** | `prepare_claim_summary` hashes exact server-held facts (`policy_id`, `vehicle_id`, `incident_*`, `photo_ids`) into a single-use, 5-min expiring `confirmation_digest` stored in Postgres. Any field/vehicle/photo edit invalidates prior digests. `submit_claim` refuses unless `caller_confirmed == "explicit_yes"` AND digest matches current server state. |
| **`GR-05` DB + RAG Grounding** | Structured tool `get_policy_summary` queries Postgres SQL directly (`policies`, `policy_coverages`, `vehicles`). Unstructured tool `search_policy_wording` runs `pgvector` cosine similarity filtered by `policy_id` with a similarity threshold (`>= 0.72`); returns `"NO_MATCHING_CLAUSE"` when below threshold so Sarah says *"not on file — your adjuster will confirm."* |

---

## 5. Model-Agnostic LLM & Vision Factory (`app/agent/llm_factory.py`)

Configured purely through environment variables so models can be swapped or benchmarked in LangSmith with zero business-logic edits:

| Env Var | Default (Gemini 4) | OpenAI Swap | Anthropic Swap |
| --- | --- | --- | --- |
| `LLM_PROVIDER` | `gemini` | `openai` | `anthropic` |
| `VOICE_MODEL` | `gemini-4-hydrogen` *(or `gemini-4-neon`)* | `gpt-4.1-mini` / `gpt-4.1` | `claude-sonnet-4-20250514` |
| `VISION_MODEL` | `gemini-4-hydrogen` | `gpt-4.1` | `claude-sonnet-4-20250514` |
| `EMBEDDING_MODEL` | `gemini-embedding-001` *(or `gemini-embedding-2`)* | `text-embedding-3-small` | *(uses Gemini/OpenAI embeddings)* |

- Uses LangChain's provider adapters (`langchain-google-genai`, `langchain-openai`, `langchain-anthropic`) exposing a unified `BaseChatModel` supporting `astream` + `.bind_tools(...)` + `.with_structured_output(...)` + multimodal image content blocks.
- Pricing table (`app/services/pricing.json`) maps each model ID to per-1M input/cached/output token rates for Dashboard `DR-07` cost estimation.

---

## 6. Database Schema (PostgreSQL + `pgvector`) & Mem0 Design

### 6.1 Authoritative Relational Tables (PostgreSQL)
- **`policies`**: `policy_id (PK)`, `policy_number (UNIQUE)`, `status`, `effective_date`, `expiration_date`, `status_changed_on`, `is_demo_provisioned`, `created_at`
- **`policy_coverages`**: `coverage_id (PK)`, `policy_id (FK)`, `coverage_type`, `included`, `limit_amount_usd`, `per_day_limit_usd`, `max_days`, `deductible_usd`
- **`policy_participants`**: `participant_id (PK)`, `policy_id (FK)`, `caller_phone (INDEX)`, `holder_name`, `role`, `can_manage_claims`
- **`vehicles`**: `vehicle_id (PK)`, `policy_id (FK)`, `year`, `make`, `model`, `vin_last4`, `coverage_start_date`, `coverage_end_date`, `active`
- **`policy_doc_chunks`**: `chunk_id (PK)`, `policy_id (FK, nullable for shared template)`, `section_title`, `content`, `embedding vector(768)` *(HNSW cosine index)*
- **`claims`**: `claim_id (PK)`, `claim_number (UNIQUE, e.g. CLM-1042 via Postgres sequence)`, `policy_id (FK)`, `vehicle_id (FK)`, `caller_phone (INDEX)`, `call_sid`, `status`, `policy_in_force`, `incident_type`, `incident_date`, `incident_time`, `location`, `location_normalized`, `description`, `injuries_reported`, `other_driver_involved`, `other_driver_info_collected`, `vehicle_drivable`, `photo_evidence_status`, `confirmation_digest`, `confirmed_at`, `sms_receipt_status`, `adjuster_notes`, `created_at`, `updated_at`
- **`confirmation_digests`**: `digest_hash (PK)`, `call_sid`, `expires_at`, `consumed_at`, `invalidated_at`
- **`photo_evidence`**: `photo_id (PK)`, `claim_id (FK)`, `call_sid`, `twilio_message_sid`, `media_content_type`, `storage_path`, `vision_summary_json (JSONB)`, `uploaded_at`
- **`guardrail_audit_events`**: `event_id (PK)`, `call_sid (INDEX)`, `claim_id (FK, nullable)`, `guardrail_id`, `outcome`, `summary`, `created_at`
- **`callback_requests`**: `callback_id (PK)`, `call_sid`, `caller_phone`, `reason`, `notes`, `created_at`
- **`call_telemetry`**: `call_sid (PK)`, `caller_phone_masked`, `provider`, `model`, `started_at`, `ended_at`, `duration_sec`, `ttft_avg_ms`, `responses_completed`, `responses_interrupted`, `tools_succeeded`, `tools_failed`, `input_tokens`, `cached_tokens`, `output_tokens`, `estimated_cost_usd`, `langsmith_run_url`
- **LangGraph Checkpoints:** Managed via `AsyncPostgresSaver` in the same Postgres instance (`thread_id = call_sid`).

### 6.2 Mem0 Cross-Call Memory Integration
- **Read Path (at `setup`):** `asyncio.wait_for(mem0.search(query="caller name, claims, preferences", user_id=phone_hash), timeout=1.5)`. Failures/timeouts log a warning and return `[]` — never block or fail a live call (`NFR-04`).
- **Write Path (post-`close`):** Background `asyncio.create_task` summarizes caller name, submitted `CLM-XXXX`, vehicle, and auth preference (e.g., prefers PIN) into Mem0.
- **Authority Boundary:** Mem0 supplies conversational warmth (*"Welcome back, Jordan"*); Postgres is ALWAYS the single source of truth for claim status (`DR-05` 1-click updates), policy limits, and verification state.

---

## 7. Live Adjuster Review Dashboard & API Contracts

Served directly from FastAPI at `GET /` (zero separate frontend deploy required):

| Endpoint | Method | Purpose |
| --- | --- | --- |
| `/` | `GET` | Serves `app/static/dashboard.html` (Judge Quick-Start Strip + Live Call Monitor + Claims/Drafts Queue + Evidence & Guardrail Inspector + Collapsible Call Telemetry) |
| `/api/events/stream` | `GET` (SSE) | Pushes real-time JSON events (`call_started`, `stage_changed`, `transcript`, `photo_attached`, `guardrail_event`, `claim_created`, `claim_updated`, `telemetry_updated`, `call_ended`) in `< 500ms` |
| `/api/claims` | `GET` | Returns submitted claims, dropped drafts, escalations, and callback requests with photo counts and guardrail badges |
| `/api/claims/{claim_id}` | `GET` | Returns full claim details, policy coverages/limits, attached `PhotoEvidence` items, and `GuardrailAuditEvent` timeline |
| `/api/claims/{claim_id}/status` | `PATCH` | **1-Click Adjuster Status Update (`DR-05`):** validates status enum (`submitted`, `in_review`, `approved`, `needs_info`, `closed`), updates Postgres immediately, broadcasts `claim_updated` SSE event |
| `/api/photos/{photo_id}` | `GET` | Streams stored MMS damage photo thumbnail/image to the dashboard |
| `/api/telemetry` | `GET` | Returns recent & active `call_telemetry` rows with LangSmith trace URLs |
| `/health` | `GET` | Liveness + Postgres connectivity + configured provider/model check (no secret values exposed) |

---

## 8. Observability, LangSmith Evals & Security

### 8.1 LangSmith Tracing & Automated Evals
- Every LangGraph invocation carries `metadata={"call_sid": ..., "provider": ..., "stage": ...}` and `run_id` stored on `call_telemetry.langsmith_run_url`.
- Sensitive inputs (raw OTP codes, auth tokens) are scrubbed before trace logging.
- `evals/run_evals.py` executes all **19 acceptance scenarios (`EVAL-01`–`EVAL-19`)** from `02-SPECS.md` using deterministic simulated calls + vision/RAG assertions and uploads pass/fail metrics to a LangSmith evaluation experiment (providing concrete screenshots & metrics for the README and FDE interviews).

### 8.2 Security & Privacy Checklist
- Verify `X-Twilio-Signature` on `/twiml` and `/mms` in production.
- Never commit `.env`, API keys, Twilio credentials, or personal phone numbers to Git.
- Mask caller phone numbers on the public Dashboard (`***-***-0199`).
- Rate-limit `PATCH /api/claims/{id}/status` and validate MMS MIME types + 10 MB size cap before saving to disk.

---

## 9. Deployment Topology (Railway) & Phased Build Plan

### 9.1 Railway Setup
- **Service 1 (Web):** Python 3.12+ container (`uvicorn app.main:app --host 0.0.0.0 --port $PORT`), always-on (no sleep), persistent mounted volume at `/data/photos`.
- **Service 2 (Database):** Railway managed **PostgreSQL** with `CREATE EXTENSION IF NOT EXISTS vector;` enabled on startup.
- **Twilio Console Wiring (on `+1 507 690 6958`):**
  - Voice Webhook (`A call comes in`): `POST https://<app>.up.railway.app/twiml`
  - Messaging Webhook (`A message comes in`): `POST https://<app>.up.railway.app/mms`
- **Account Upgrade Milestone:** Redeem Jan 5, 2027 $25 promo credit to remove Trial restrictions well before Jan 25 judge testing.

### 9.2 Phased Implementation Milestones (Step 4 — After Design Sign-Off)
1. **Milestone 1 — Walking Skeleton:** FastAPI skeleton, `/health`, `/twiml`, `/ws` Conversation Relay streaming with `llm_factory` (Gemini), barge-in cancellation, anti-loop silence guard, and local ngrok test call to `+1 507 690 6958`.
2. **Milestone 2 — Postgres + LangGraph + Guardrails:** DB schema (`policies`, `policy_coverages`, `policy_participants`, `vehicles`, `claims`, `policy_doc_chunks`), auto-provisioned 2-vehicle judge policy, hybrid Twilio Verify + PIN fallback, deterministic `GR-01`–`GR-05` enforcement, duplicate check, draft recovery, and `pgvector` RAG.
3. **Milestone 3 — Mid-Call MMS Vision + Live Dashboard + Mem0:** `/mms` webhook + `ActiveCallRegistry` bridge + `GR-03` vision JSON + anti-dead-air filler + SSE Adjuster Dashboard (`DR-01`–`DR-07`) with 1-click status toggle + Call #2 Mem0 memory + best-effort SMS receipt.
4. **Milestone 4 — Evals, Railway Deploy & Live QA:** Run pytest suite + all 19 LangSmith evals (`EVAL-01`–`EVAL-19`), deploy to Railway, upgrade Twilio account after Jan 5, verify end-to-end Call #1 → MMS → 1-click status → Call #2 from a real phone.
5. **Milestone 5 — Polish & Submission:** Add MIT `LICENSE`, polished `README.md`, record <3-min public YouTube demo (live call in first 10–15s), submit on Devpost before **Jan 25, 2027, 5:00 PM PT**, and freeze the repo.
