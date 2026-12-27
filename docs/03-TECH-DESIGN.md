# Technical Design Document (TDD)
## ClaimConnect Voice Agent — System Architecture, Protocols, Data Layer & Implementation Plan

| Field | Value |
| --- | --- |
| **Document ID** | `03-TECH-DESIGN` |
| **Version** | `1.6 (Live Railway Production, Barge-In State Commit, Single-OTP Guard & Upgraded DR-07 Telemetry)` |
| **Date** | `2026-12-26` |
| **Depends On** | [01-FRD.md](./01-FRD.md) (v1.4) & [02-SPECS.md](./02-SPECS.md) (v1.4) |
| **Project Repo** | https://github.com/Rohit-Saini-Sfdc/claimconnect-voice-agent |
| **Status** | Live on Railway (https://claimconnect-voice-agent-production.up.railway.app/) · **273/273** pytest tests + **19-case** guardrail evals |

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

## 2. Repository Structure (As Implemented)

```text
claimconnect-voice-agent/
├── docs/
│   ├── 01-FRD.md                   # Approved Functional Requirements Document (v1.4)
│   ├── 02-SPECS.md                 # Product & Behavioral Specifications (v1.4)
│   ├── 03-TECH-DESIGN.md           # Technical Design Document (v1.6)
│   ├── DECISIONS.md                # Architecture & Product Decisions Log (DEC-01..DEC-12)
│   ├── DEMO-SCRIPT.md              # 2:45 Devpost Demo Video Script & Recording Runbook
│   └── FAQS.md                     # Living Project FAQ & End-to-End Technical Traces (Q1..Q37)
├── app/
│   ├── main.py                     # FastAPI app, lifespan, /health, /twiml, WSS /ws loop, barge-in & DTMF
│   ├── config.py                   # Dataclass Settings (.env / Railway env vars)
│   ├── telephony/
│   │   ├── mms_routes.py           # POST /mms inbound photo bridge, CLM-XXXX routing & plain-SMS nudge
│   │   ├── call_registry.py        # ActiveCallRegistry (E.164 phone -> live CallSession + Intake sub-stages)
│   │   ├── twilio_clients.py       # Best-effort SMS receipt & Twilio signature validator
│   │   └── silence_guard.py        # Playback-aware anti-loop silence check-ins & wrap-up auto-disconnect
│   ├── agent/
│   │   ├── llm_factory.py          # Model-agnostic direct SDK factory (Gemini / OpenAI / Anthropic) + usage_metadata
│   │   ├── state.py                # ClaimAgentState TypedDict, 18-stage enum & missing_incident_fields()
│   │   ├── graph.py                # 4-node LangGraph orchestrator, hedged retries & pre-streaming state commits
│   │   ├── tool_registry.py        # Stage-gated Python tool registry, single-OTP & GR-01..GR-05 enforcement
│   │   ├── prompts.py              # Warm, single-field isolated Sarah prompt + GR-03 vision prompt
│   │   └── vision_service.py       # Observable-only Vision (gemini-4-hydrogen + 12s fallback to 3.1-flash-lite)
│   ├── services/
│   │   ├── verification_service.py # Hybrid Twilio Verify v2 SMS OTP + env-configured PIN fallback
│   │   ├── policy_service.py       # SQL policy, coverages, limits, date checks, roles & demo auto-provision
│   │   ├── claim_service.py        # Natural date parsing, drafts, duplicates, SHA-256 digests, CLM-XXXX
│   │   ├── rag_service.py          # Batch gemini-embedding-001 policy wording search (cosine >= 0.72)
│   │   ├── memory_service.py       # Async Mem0 Cloud wrapper + local JSON fallback (1.5s read timeout)
│   │   ├── audit_service.py        # GuardrailAuditEvent & CallbackRequest persistence
│   │   ├── langsmith_service.py    # Non-blocking LangSmith org-scoped peek URL resolution (GET /api/v1/sessions)
│   │   └── telemetry_service.py    # SSE DashboardEventBus, CallMetricsTracker, outcomes & MODEL_PRICING_PER_1M
│   ├── db/
│   │   ├── database.py             # Async SQLAlchemy engine (SQLite local / Railway Postgres) + isolated pgvector check
│   │   ├── models.py               # 11 normalized ORM tables
│   │   └── seed.py                 # Standard RAG policy chunks & QA personas (POL-90001 lapsed, POL-90002 listed_driver)
│   ├── api/
│   │   └── dashboard_routes.py     # REST & SSE routes (/, /api/config, /api/claims, /api/photos/*, /api/telemetry)
│   └── static/
│       └── dashboard.html          # Live Adjuster Review Dashboard (Judge strip, Live monitor, Claims, Telemetry)
├── evals/
│   ├── dataset.py                  # 19 canonical scenarios (EVAL-01 through EVAL-19)
│   ├── evaluators.py               # Deterministic guardrail evaluators
│   ├── scenarios.py                # Offline & live multi-turn scenario runners
│   └── run_evals.py                # CLI runner (--mode offline|live, --upload-langsmith)
├── tests/                          # 267 automated pytest tests (incl. 223 regex permutations & Py3.12 AST guard)
├── Dockerfile & railway.toml       # Production Python 3.12 container + Railway single-replica /health config
├── BUILD_STEPS.md                  # Chronological step-by-step build log
├── LICENSE                         # MIT License
├── README.md
├── requirements.txt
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
         ttsProvider="Google"
         voice="en-US-Journey-O"
         dtmfDetection="true"
         interruptible="true"
         interruptSensitivity="medium"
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
| `setup` | Twilio → FastAPI | Extract `callSid`, `from`, `to`. Run fast parallel lookup (`asyncio.gather`): read-only SQL ANI screen-pop (`lookup_caller_preview_by_phone`) + Mem0 cross-call memory (hard 1.5s timeout). Store screen-pop **strictly** on `LiveCallSession.caller_preview` for the Adjuster Dashboard (never injected into Sarah's `call_state` until `GR-02` passes!). Register in `ActiveCallRegistry` and broadcast `call_started` SSE event. |
| `prompt` | Twilio → FastAPI | Reset silence timer. Ignore empty/whitespace noise. Cancel any stale turn task. Launch `asyncio.Task` running LangGraph + streaming response tokens to Twilio as `{"type": "text", "token": chunk, "last": false}` and final `{"type": "text", "token": "", "last": true}`. Record TTFT & tokens in `TelemetryCollector`. |
| `dtmf` | Twilio → FastAPI | Buffer keypad digits during `IDENTITY_VERIFICATION` (submit automatically on `#`, 4/6 digits, or 2s inter-digit timeout) and feed into `verify_caller` tool seamlessly. |
| `interrupt` | Twilio → FastAPI | Immediately `cancel()` active streaming task (`CancelledError` handled cleanly). Because `graph.py` commits durable stage/intent/OTP/tool deltas via `_state_commit_var` (`on_state_commit`) **before** streaming TTS tokens, mid-sentence barge-in never rolls back state transitions! Truncates last stored assistant message to `utteranceUntilInterrupt` and increments `responses_interrupted`. |
| `close` / disconnect | Twilio → FastAPI | Unregister from `ActiveCallRegistry`. Cancel silence timer. If `is_verified == True` and incomplete incident fields/photos exist without submission, persist `status = "draft"` (`J6`). Fire background `asyncio.create_task` to save Mem0 summary and flush LangSmith trace. |

#### Live Call Sequence Diagram (`app/main.py` End-to-End Flow)

```mermaid
sequenceDiagram
    actor Caller as Caller Phone
    participant Twilio as Twilio Conversation Relay
    participant FastAPI as FastAPI (app/main.py)
    participant Guard as SilenceGuard
    participant LLM as llm_factory.py (Gemini)

    Caller->>Twilio: 1. Dials <YOUR_TWILIO_HOTLINE>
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

### 3.4 End-to-End Voice + Mid-Call MMS Photo Bridge (`app/telephony/call_registry.py` & `app/telephony/mms_routes.py`)

When a caller texts a damage photo **while staying on the phone**, Twilio delivers it over a **completely separate HTTP webhook (`POST /mms`)** rather than the open Conversation Relay WebSocket (`/ws`). ClaimConnect bridges both channels in real time **without wiping or resetting Sarah's conversation context**.

```mermaid
sequenceDiagram
    autonumber
    participant Phone as Caller Phone
    participant Twilio as Twilio Voice & MMS
    participant WS as FastAPI /ws (main.py)
    participant Reg as ActiveCallRegistry
    participant MMS as FastAPI /mms (mms_routes.py)
    participant Vision as Vision Analyzer (Gemini 4 Hydrogen)
    participant DB as DB, Disk & SSE EventBus

    Note over Phone,WS: 1. Active Voice Call & Shared State Binding
    Phone->>Twilio: Ongoing voice call (<YOUR_TWILIO_HOTLINE>)
    Twilio<<->>WS: Open WebSocket /ws (call_state dict in memory)
    WS->>Reg: register(LiveCallSession with state=call_state & send_text callback)

    Note over Phone,DB: 2. Inbound MMS Arrives on Separate HTTP Channel
    Phone->>Twilio: Texts damage photo via MMS
    Twilio->>MMS: POST /mms (From, MessageSid, NumMedia, MediaUrl0)
    MMS->>Twilio: GET MediaUrl0 (Twilio Basic Auth, follow 307 S3 redirect)
    MMS->>Reg: get_by_phone(normalize_phone(From))
    Reg-->>MMS: Returns LiveCallSession (pointing to SAME call_state)

    Note over MMS,WS: 3. Instant Anti-Dead-Air Filler (< 1s)
    MMS->>WS: session.cancel_silence() + session.send_text("Got your photo...")
    WS-->>Twilio: WebSocket text event (last=true)
    Twilio-->>Phone: Sarah speaks filler immediately while Vision runs

    Note over MMS,DB: 4. Persist Photo, Run GR-03 Vision & Invalidate GR-04 Digests
    MMS->>DB: Save image bytes to PHOTO_STORAGE_DIR/{claim_id}/{photo_id}.ext
    MMS->>Vision: analyze_damage(image_bytes, mime_type) [observable-only]
    Vision-->>MMS: ObservableDamageAssessment JSON (no cost, no fault)
    MMS->>DB: Insert PhotoEvidence, update Claim, invalidate_call_digests(), log GR-03 audit

    Note over MMS,WS: 5. In-Place Context Injection (NO Conversation Reset)
    MMS->>WS: Mutate shared session.state in-place & append photo + reply to history
    MMS->>WS: session.send_text(spoken_reply) + session.arm_silence()
    WS-->>Twilio: WebSocket text event (last=true)
    Twilio-->>Phone: Sarah reads observable damage + GR-03 disclaimer
    MMS->>DB: Publish SSE photo_attached & stage_changed -> Dashboard refreshes live
    MMS-->>Twilio: 200 OK <Response/> (empty TwiML; avoids unsolicited SMS)

    Note over Phone,WS: 6. Seamless Continuation on Next Spoken Turn
    Phone->>Twilio: Caller speaks ("Yes, that's all")
    Twilio->>WS: WebSocket prompt event ("Yes, that's all")
    WS->>WS: LangGraph runs on SAME call_state (already sees photo in history)
    WS-->>Twilio: Streams next stage reply (Summary Read-Back)
```

#### Technical Mechanics & Exact Code Locations
1. **Shared live session binding (`app/main.py` & `app/telephony/call_registry.py`):**
   - On WebSocket `setup`, `app/main.py` creates `LiveCallSession(call_sid, caller_phone, state=call_state, send_text=send_whole_text, cancel_silence=..., arm_silence=...)` and registers it in `ActiveCallRegistry` (indexed by both `_by_sid` and normalized E.164 `_by_phone`).
   - Because Python dicts are passed by reference — and `main.py` refreshes `live_session.state = call_state` after every LangGraph turn — `/ws` and `/mms` always operate on the **exact same live state dictionary**.
2. **Webhook intake, media download & validation (`app/telephony/mms_routes.py` — `POST /mms` & `process_inbound_photo`):**
   - Validates optional `X-Twilio-Signature`, parses `From`, `MessageSid`, `NumMedia`, `MediaUrl0..N`, and `MediaContentType0..N`.
   - Enforces allowed image MIME types (`image/jpeg`, `image/png`, `image/webp`), `10 MB` max size, and `5 photos/claim` cap (`MAX_PHOTOS_PER_CLAIM`).
   - Downloads media bytes using `httpx.AsyncClient(follow_redirects=True)` with Twilio Basic Auth (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`) to follow Twilio's 307 redirect to S3.
3. **`GR-02` auth check & `< 1s` anti-dead-air filler:**
   - Looks up `session = call_registry.get_by_phone(normalized_phone)`.
   - **If caller is on an active call but `is_verified == False` (`GR-02`):** refuses to attach/save the photo and speaks a polite notice asking to finish identity verification first.
   - **If verified:** immediately calls `session.cancel_silence()` and `await session.send_text("Got your photo — give me just a second to take a look.")`, pushing TTS down the open `/ws` socket before Vision starts.
4. **Disk persistence, `GR-03` Vision & `GR-04` digest invalidation:**
   - Saves raw image bytes to `PHOTO_STORAGE_DIR/{claim_id}/{photo_id}.{ext}` (auto-creating a draft claim if needed so the photo is immediately linked).
   - Runs `vision.analyze_damage(image_bytes, clean_mime)` using `gemini-4-hydrogen` (`thinking_budget=0`, strict Pydantic `ObservableDamageAssessment` with zero cost/fault fields — falling back gracefully to safe metadata if Vision fails).
   - Inserts `PhotoEvidence`, updates `Claim.photo_evidence_status = "attached"`, calls `invalidate_call_digests(sess, call_sid)` (`GR-04` — prevents reusing any prior verbal confirmation digest after new evidence arrives), and records a `GR-03` audit row.
5. **In-place context injection (how Sarah continues seamlessly without resetting):**
   - **Does NOT clear or restart the conversation.** Instead, mutates the shared `session.state` dict in-place:
     - Sets `photo_evidence_status = "attached"` and `photo_decision_made = True`.
     - Resets `confirmation_digest = None` and `summary_read_back = False` so Sarah will read back an updated summary including the photo.
     - Appends two turns to `session.state["history"]`: a synthetic user entry `[Caller texted a damage photo via MMS. Observable facts: <JSON>]` and Sarah's spoken assistant response (`format_spoken_vision_summary` — including the *"I can't determine repair cost or fault from a photo"* disclaimer on the first photo).
   - Calls `await session.send_text(spoken_reply)` to speak the damage observations live on the call and `session.arm_silence(False, spoken_reply)` to restart `SilenceGuard` after estimated TTS playback.
   - Broadcasts `photo_attached` and `stage_changed` events on `DashboardEventBus` so the Live Adjuster Dashboard renders the photo thumbnail, damage tags, and transcript immediately (`< 500ms`).
6. **Out-of-call `CLM-XXXX` routing, mid-call plain-SMS nudge & empty TwiML response:**
   - **Out-of-call MMS:** First extracts any explicit `CLM-XXXX` reference from the SMS `Body` caption (strictly owner-scoped to claims whose `caller_phone` matches `normalize_phone(From)`), falling back to the caller's most recently updated non-closed claim/draft.
   - **Mid-call plain SMS (`NumMedia=0`):** When an active caller texts without an image attachment (e.g., *"Hi"*), pushes a polite spoken nudge over `/ws` (*"I received your text, though I didn't see a photo attached — feel free to attach an image whenever you're ready, or we can keep going."*) instead of silently ignoring it.
   - Always returns `200 OK` with empty TwiML `<Response/>` to avoid triggering unsolicited outbound SMS replies on A2P-unregistered Twilio numbers.
7. **Next caller turn:** When the caller speaks next (e.g., *"Yes, that's all"*), `/ws` runs `orchestrator.run_turn(call_state, user_text)`. Because `call_state` already holds `photo_decision_made = True` and the Vision facts in `history`, LangGraph automatically transitions out of `EVIDENCE_COLLECTION` into `DUPLICATE_CHECK` / `CONFIRMATION_READBACK` with full awareness of the photo.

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

### 4.3 Sequential Step-by-Step Questionnaire & Single-Field Prompt Isolation (`INCIDENT_INTAKE` -> `CLAIM_SUBMIT`)

To guarantee Sarah behaves like a warm, human claims specialist asking **strictly one question per turn** (never bundling *"when and where did it happen, and what happened?"*), `app/agent/prompts.py`, `app/agent/graph.py`, `app/agent/state.py`, and `app/agent/tool_registry.py` enforce **single-field prompt isolation** inside `INCIDENT_INTAKE` and across the full claim lifecycle:

```mermaid
flowchart TD
    S0["1. GREETING_AND_INTENT\nNew accident vs. existing claim"] --> S1["2. SAFETY_TRIAGE (GR-01)\nRegex Layer 1 + confirm_caller_safe / trigger_safety_escalation"]
    S1 -->|"Injury / Danger"| ESC["SAFETY_ESCALATION\nAdvise 911 + callback + hang up"]
    S1 -->|"Everyone safe (auto-sends Twilio Verify SMS OTP)"| S2["3. IDENTITY_VERIFICATION (GR-02)\n6-digit SMS OTP or 4-digit PIN (strict 1 attempt/turn, max 3)"]
    S2 -->|"Verified"| S3["4. POLICY_LOAD & VEHICLE_SELECTION\nAuto-provision demo policy + pick active vehicle"]

    subgraph Intake["5. INCIDENT_INTAKE (Single-Field Prompt Isolation — 1 Question Per Turn)"]
        direction TD
        Q1["5a. incident_date\nNatural date: today, yesterday, Dec 23"] --> Q2["5b. incident_time\nApproximate time or 'unknown'"]
        Q2 --> Q3["5c. location\nStreet, intersection, or parking lot"]
        Q3 --> Q4["5d. description\nWhat happened (auto-infers incident_type in Python)"]
        Q4 --> Q5["5e. other_driver_involved\nWhether another vehicle/driver was involved"]
        Q5 --> Q6["5f. vehicle_drivable\nWhether the insured vehicle is safe to drive"]
    end

    S3 --> Q1
    Q6 --> S6["6. EVIDENCE_COLLECTION\nInvite mid-call MMS photo (GR-03 Vision) or skip"]
    S6 --> S7["7. DUPLICATE_CHECK (FR-14)\nCheck existing claims (+-1d, same vehicle/location)"]
    S7 -->|"No match or separate"| S8["8. CONFIRMATION_READBACK (GR-04)\nServer SHA-256 digest + full summary readback aloud"]
    S8 -->|"Caller edits any detail"| Q1
    S8 -->|"Unambiguous explicit YES"| S9["9. CLAIM_SUBMIT\nValidate & consume SHA-256 digest -> allocate CLM-XXXX"]
    S9 --> S10["10. WRAP_UP\nRead CLM-XXXX digit by digit -> 'Anything else?' -> warm goodbye + END_CALL"]
```

- **Why Sarah never bundles multiple questions:**
  1. `prompts.py :: build_stage_system_prompt()` **hides** the full list of unasked fields and injects ONLY `next_question_to_ask: <single field>` + `today: <Weekday, YYYY-MM-DD>`.
  2. `graph.py :: _INCIDENT_FIELD_DIRECTIVES` maps each field to a warm acknowledgment + single-topic directive with explicit negative bounds (e.g., *"Do NOT ask about time, location, or anything else yet"*).
  3. `tool_registry.py :: _tool_record_incident_details()` returns only `next_field_to_ask` + `remaining_fields_count` (never the full unasked list) and **auto-infers `incident_type`** from `description` via `normalize_incident_type()` so Sarah never asks an awkward form-style *"what type of incident was it?"* question.
  4. **Caller volunteers multiple facts freely:** If the caller says *"Today at 3 PM on Main Street someone rear-ended me"*, `record_incident_details()` saves all volunteered fields in one call and skips straight to the next missing single field.
  5. **Zero pre-tool filler:** `_run_hedged_turn()` suppresses TTS whenever Pass 1 emits a tool call (`can_stream_live = first_ev.kind == "text"`), so Sarah executes tools silently and speaks once naturally on Pass 2.
  6. **Exact provider token usage (`DR-07`):** `llm_factory.py` emits `TurnEvent(kind="usage")` from Gemini `usage_metadata` (`prompt_token_count`, `cached_content_token_count`, `candidates_token_count + thoughts_token_count`), summed across Pass 1 + Pass 2 in `graph.py` and rendered as interactive KPI cards in `dashboard.html`.

### How Each Guardrail Is Enforced in Code (Zero Prompt-Only Trust)
| Guardrail | Deterministic Code Enforcement Boundary |
| --- | --- |
| **`GR-01` Safety First** | Two-layer defense: router checks `safety_status == "unsafe"` AND runs a hardened injury/danger regex (verified by 223 permutation tests) **before** every turn; ambiguous replies use semantic tools (`confirm_caller_safe` / `trigger_safety_escalation`) without adding extra LLM calls. `safety_status = "unsafe"` is sticky; intake tools raise `GuardrailBlockedError` if unsafe. |
| **`GR-02` Hard Auth Gate** | `tool_registry.py` binds **only** `[trigger_safety_escalation, send_verification_otp, verify_caller_code]` while `is_verified == False` — and omits `send_verification_otp` once `otp_sent=True` (plus an idempotency guard inside `_tool_send_verification_otp`) so Twilio Verify sends strictly 1 SMS. Blocks repeat `verify_caller_code` calls within one turn so callers always get 3 full attempts. |
| **`GR-03` No Fault / No Cost** | `vision_service.py` enforces Pydantic structured output with only observable fields (no `cost_estimate` or `fault` fields exist). Output guard checks spoken responses for forbidden payout/fault patterns and logs `GR-03 enforced` audit events. |
| **`GR-04` Confirmation Gate** | `prepare_claim_summary` hashes exact server-held facts (`policy_id`, `vehicle_id`, `incident_*`, `photo_ids`) into a single-use, 5-min expiring `confirmation_digest` stored in Postgres. Any field/vehicle/photo edit invalidates prior digests. `submit_claim` refuses unless `caller_confirmed == "explicit_yes"` AND digest matches current server state. |
| **`GR-05` DB + RAG Grounding** | Structured tool `get_policy_summary` queries Postgres SQL directly (`policies`, `policy_coverages`, `vehicles`). Unstructured tool `search_policy_wording` runs `pgvector` cosine similarity filtered by `policy_id` with a similarity threshold (`>= 0.72`); returns `"NO_MATCHING_CLAUSE"` when below threshold so Sarah says *"not on file — your adjuster will confirm."* |

---

## 5. Model-Agnostic LLM & Vision Factory (`app/agent/llm_factory.py` & `app/agent/vision_service.py`)

Configured purely through environment variables so models can be swapped or benchmarked in LangSmith with zero business-logic edits:

| Env Var | Default (Google Gemini) | OpenAI Swap | Anthropic Swap |
| --- | --- | --- | --- |
| `LLM_PROVIDER` | `gemini` | `openai` | `anthropic` |
| `VOICE_MODEL` | `gemini-3.1-flash-lite` (`thinking_level="minimal"`) | `gpt-4.1-mini` / `gpt-4.1` | `claude-sonnet-4-20250514` |
| `VISION_MODEL` | `gemini-4-hydrogen` *(auto-fallback to `gemini-3.1-flash-lite` on 12s timeout)* | `gpt-4.1` / `gpt-4.1-mini` | `claude-sonnet-4-20250514` |
| `EMBEDDING_MODEL` | `gemini-embedding-001` | `text-embedding-3-small` | *(uses Gemini/OpenAI embeddings)* |

- Direct official async SDK clients (`google-genai`, `openai`, `anthropic`) behind a thin `VoiceLLMClient` protocol emitting typed `TurnEvent` streams (`kind="text"`, `kind="tool_call"`, `kind="usage"` capturing exact provider `usage_metadata`).
- Pricing table (`MODEL_PRICING_PER_1M` in `app/services/telemetry_service.py`) maps each model ID to per-1M uncached input, cached input, and output token rates for Dashboard `DR-07` cost estimation.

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
| `/` | `GET` | Serves `app/static/dashboard.html` (Judge Quick-Start Strip + Live Call Monitor with Intake Sub-Stages & auto-pinned transcript + Claims/Drafts Queue + Evidence & Guardrail Inspector + Collapsible Call Telemetry with `Selected Call \| All Calls` toggle) |
| `/api/config` | `GET` | Public hotline number & fallback PIN (masked when `PUBLIC_HIDE_DEMO_CREDENTIALS=true`), access-gate status, active provider/models, and live active calls snapshot |
| `/api/events/stream` | `GET` (SSE) | Pushes real-time JSON events (`call_started`, `stage_changed`, `transcript`, `photo_attached`, `claim_created`, `claim_updated`, `telemetry_updated`, `call_ended`) in `< 500ms` |
| `/api/claims` | `GET` | Returns submitted claims, dropped drafts, escalations/callbacks, and live active calls (including 6-step `intake_substeps` and read-only Adjuster `caller_preview` CTI screen-pop) |
| `/api/claims/{claim_id}` | `GET` | Returns full claim details, policy coverages/limits, attached `PhotoEvidence` items, and `GuardrailAuditEvent` timeline |
| `/api/claims/{claim_id}/status` | `PATCH` | **1-Click Adjuster Status Update (`DR-05`):** validates status enum (`submitted`, `coverage_review`, `in_review`, `approved`, `needs_info`, `closed`), updates DB immediately, broadcasts `claim_updated` SSE event |
| `/api/photos/{photo_id}` | `GET` | Streams stored MMS damage photo thumbnail/image to the dashboard |
| `/api/photos/{photo_id}` | `DELETE` | Deletes `PhotoEvidence` row, unlinks image inside `PHOTO_STORAGE_DIR`, prunes active call memory, resets `photo_evidence_status="pending"` when 0 remain, and publishes SSE `claim_updated` |
| `/api/photos/upload` | `POST` | Direct judge/tester photo upload sharing the exact same `process_inbound_photo()` Vision + active-call bridge as `/mms` |
| `/api/telemetry` | `GET` | Returns recent & active `call_telemetry` rows enriched with `claim_number`, `call_outcome`, `total_responses`, `in_progress`, exact token/cost breakdown, and org-scoped LangSmith peek URLs (`GET /api/v1/sessions`) |
| `/health` | `GET` | Liveness + Postgres/SQLite connectivity + configured provider/model + LangSmith status (no secret values exposed) |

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

### 9.1 Railway Production Setup (Live)
- **Live URL:** https://claimconnect-voice-agent-production.up.railway.app/
- **Service 1 (Web):** Python 3.12 container (`Dockerfile` + `railway.toml`, `numReplicas = 1`, `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}`), always-on, persistent mounted volume at `/app/data` (`PHOTO_STORAGE_DIR=/app/data/photos`).
- **Service 2 (Database):** Railway managed **PostgreSQL** (`DATABASE_URL=${{Postgres.DATABASE_URL}}`); startup isolates `CREATE EXTENSION IF NOT EXISTS vector` in its own transaction before `Base.metadata.create_all` so standard Postgres boots cleanly without aborting schema creation.
- **Twilio Console Wiring (on `<YOUR_TWILIO_HOTLINE>`):**
  - Voice Webhook (`A call comes in`): `POST https://claimconnect-voice-agent-production.up.railway.app/twiml`
  - Messaging Webhook (`A message comes in`): `POST https://claimconnect-voice-agent-production.up.railway.app/mms`
- **Account Upgrade Milestone:** Redeem Jan 5, 2027 `$25` promo credit to remove Twilio Trial prompt well before Jan 25 judge testing.

### 9.2 Phased Implementation Milestones (Step 4 — After Design Sign-Off)
1. **Milestone 1 — Walking Skeleton:** FastAPI skeleton, `/health`, `/twiml`, `/ws` Conversation Relay streaming with `llm_factory` (Gemini), barge-in cancellation, anti-loop silence guard, and local ngrok test call to `<YOUR_TWILIO_HOTLINE>`.
2. **Milestone 2 — Postgres + LangGraph + Guardrails:** DB schema (`policies`, `policy_coverages`, `policy_participants`, `vehicles`, `claims`, `policy_doc_chunks`), auto-provisioned 2-vehicle judge policy, hybrid Twilio Verify + PIN fallback, deterministic `GR-01`–`GR-05` enforcement, duplicate check, draft recovery, and `pgvector` RAG.
3. **Milestone 3 — Mid-Call MMS Vision + Live Dashboard + Mem0:** `/mms` webhook + `ActiveCallRegistry` bridge + `GR-03` vision JSON + anti-dead-air filler + SSE Adjuster Dashboard (`DR-01`–`DR-07`) with 1-click status toggle + Call #2 Mem0 memory + best-effort SMS receipt.
4. **Milestone 4 — Evals, Railway Deploy & Live QA:** Run pytest suite + all 19 LangSmith evals (`EVAL-01`–`EVAL-19`), deploy to Railway, upgrade Twilio account after Jan 5, verify end-to-end Call #1 → MMS → 1-click status → Call #2 from a real phone.
5. **Milestone 5 — Polish & Submission:** Add MIT `LICENSE`, polished `README.md`, record <3-min public YouTube demo (live call in first 10–15s), submit on Devpost before **Jan 25, 2027, 5:00 PM PT**, and freeze the repo.
