# Frequently Asked Questions (FAQs)
## ClaimConnect Voice Agent

A living Q&A reference capturing key technical, architectural, Twilio, and hackathon questions discussed while designing **ClaimConnect Voice Agent**.

- **Repository:** https://github.com/Rohit-Saini-Sfdc/claimconnect-voice-agent
- **Related Docs:** [01-FRD.md](./01-FRD.md) · [02-SPECS.md](./02-SPECS.md) · [03-TECH-DESIGN.md](./03-TECH-DESIGN.md) · [DECISIONS.md](./DECISIONS.md)

---

### 1. Telephony & Twilio Mechanics

#### Q1: How does a real phone call actually run Python code end-to-end via Twilio?
Here is the exact step-by-step lifecycle we verified live in **Step 4.1**:

1. **You dial `+1 507 690 6958`:** Your phone connects over the cellular network to Twilio. *(On a Trial account, Twilio plays the trial prompt and waits for you to press any key.)*
2. **Twilio hits our HTTP webhook (`POST /twiml`):** Twilio sends an HTTP POST to our public endpoint (locally via Cloudflare Tunnel `https://<tunnel>.trycloudflare.com/twiml`; in production via Railway `https://<app>.up.railway.app/twiml`).
3. **FastAPI returns TwiML XML (`<ConversationRelay ... />`):** Our code in `app/main.py` responds with XML telling Twilio:
   - What greeting to speak immediately (`welcomeGreeting="Hi, this is Sarah with ClaimConnect AI..."`) — **that's why you hear the first greeting right away!**
   - Which persistent WebSocket URL to open (`wss://<domain>/ws`).
4. **Twilio opens the WebSocket (`WSS /ws`) & sends `setup`:** Twilio connects to `app/main.py`'s `@app.websocket("/ws")` handler and sends `{"type": "setup", "callSid": "CA..."}` so our server knows the call is live.
5. **You speak → Twilio STT → JSON `prompt`:** As you talk, Twilio transcribes your speech into text in real time, detects when you finish your sentence, and sends `{"type": "prompt", "voicePrompt": "..."}` down the WebSocket to FastAPI.
6. **FastAPI processes & streams JSON `text` back:** Our Python server handles that text (echoing in Step 4.1; running LangGraph + Gemini + Postgres in full build) and sends `{"type": "text", "token": "...", "last": true}` back up the same WebSocket.
7. **Twilio TTS speaks into your ear:** Twilio converts our text tokens into spoken audio and plays Sarah's reply on your phone — repeating Steps 5–7 for every turn (and cutting off audio with an `interrupt` event if you talk over her).
8. **Clean Hang-Up (`{"type": "end"}`):** When you say *"goodbye"* (or finish wrap-up), FastAPI sends a final closing `text` message followed by `{"type": "end"}`, and Twilio cleanly disconnects the call.

> **Local Dev vs. Production:** Even though **Railway** hosts production, we permanently keep **Cloudflare Tunnel** (`cloudflared`) documented for zero-signup local dev & phone testing:
> 1. Terminal 1 — Start FastAPI locally: `.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8765`
> 2. Terminal 2 — Start tunnel: `.venv/bin/cloudflared tunnel --url http://127.0.0.1:8765` *(prints a temporary `https://<random>.trycloudflare.com` URL)*
> 3. Twilio Console → `+1 507 690 6958` → **Voice Webhook (HTTP POST)** → paste `https://<random>.trycloudflare.com/twiml` and save. *(In production, replace with the permanent Railway URL.)*

#### Q2: What does Twilio handle vs. what lives in our Python code?
- **Twilio handles:** Phone number/PSTN routing, Speech-to-Text (STT), Text-to-Speech (TTS), turn-taking, barge-in interruption detection, DTMF keypad detection, Verify OTP delivery, and inbound MMS hosting.
- **Our Python/FastAPI + LangGraph code handles:** WebSocket session orchestration, caller verification logic, PostgreSQL policy/vehicle/claim CRUD, deterministic compliance guardrails (`GR-01`–`GR-05`), mid-call MMS vision analysis, `pgvector` policy RAG, Mem0 memory, LangSmith tracing/evals, and the Live Adjuster Review Dashboard.

#### Q3: What is Twilio Conversation Relay, and how does it differ from Twilio Agent Connect (TAC) and Media Streams?
| Product | What Twilio Handles | What You Build | Best Fit |
| --- | --- | --- | --- |
| **Conversation Relay** *(this repo)* | **STT, TTS, turn-taking, barge-in, DTMF** — exchanges **plain text JSON** over WebSocket | Your own FastAPI WebSocket server + LangGraph + any text LLM (Gemini, OpenAI, Claude) | Full control over orchestration, deterministic guardrails, streaming & evals |
| **Twilio Agent Connect (TAC)** | Higher-level SDK (`TACServer`) + hosted **Conversation Memory** + multi-channel glue (Voice, SMS, WhatsApp) | Minimal config/hooks (~100 lines) wired to providers like OpenAI `gpt-live-1`, AWS, GCP, or Azure | Fastest managed setup, less control over custom backend plumbing |
| **Media Streams** | **Raw audio bytes** over WebSocket | Full audio bridge (e.g., to native speech-to-speech models like OpenAI Realtime) | Low-level speech-to-speech pipelines |

#### Q4: Do we use a speech-to-speech "Live" model (`gemini-4-live`), or a standard streaming text LLM — and what about STT/TTS latency?
- **Standard fast-streaming text LLM (`gemini-4-hydrogen`) over Conversation Relay:** Because Twilio Conversation Relay handles STT and TTS, our FastAPI server receives **plain text JSON** (`{"type": "prompt", "voicePrompt": "..."}`) — never audio files — and streams text tokens back from `gemini-4-hydrogen` (or `gemini-4-neon` / `gpt-4.1-mini`).
- **Why not `gemini-4-live`?** `gemini-4-live` is great for native speech-to-speech (with 8kHz telephony VAD and 2,000+ voices), but it requires a custom Twilio **Media Streams** raw audio bridge (converting Twilio 8kHz μ-law ↔ PCM) and locks the voice channel to one model family. Conversation Relay + `gemini-4-hydrogen` avoids raw audio plumbing, keeps our LangGraph layer model-agnostic (1-env-var swap to OpenAI/Claude), and gives clean text-level LangSmith traces.
- **Realistic end-to-end latency:** Streaming Deepgram STT (~200ms) + `gemini-4-hydrogen` TTFT (~300–500ms) + streaming ElevenLabs TTS (~200–300ms) totals **~0.8s–1.3s** per turn — natural for phone calls.

#### Q5: How do we control Sarah's voice warmth, detect when the caller stops speaking, and handle interruptions?
- **Voice warmth & tone (two layers):**
  1. **Voice sound:** Configured directly in our FastAPI `/twiml` XML via `<ConversationRelay ttsProvider="ElevenLabs" voice="..." />` *(in code, not Twilio Studio)*.
  2. **Conversational style:** Controlled by our LLM prompt (short empathetic sentences, natural punctuation, no robotic tool narration).
- **End-of-speech detection (turn-taking):** Handled automatically by **Twilio Conversation Relay** (Deepgram voice activity detection detects when the caller pauses and sends a finalized `prompt` JSON message to FastAPI).
- **Mid-sentence interruptions (barge-in):** With `interruptible="true"`, if the caller speaks while Sarah is talking, Twilio **immediately cuts off TTS audio** and sends `{"type": "interrupt", "utteranceUntilInterrupt": "..."}` over the WebSocket. FastAPI immediately cancels the running LLM stream task and truncates assistant history to `utteranceUntilInterrupt` so Sarah knows exactly where she was cut off.

#### Q6: How does texting a photo via MMS mid-call connect to the live voice call?
Our FastAPI process hosts both `WSS /ws` (voice) and `POST /mms` (Twilio Messaging webhook) and maintains an `ActiveCallRegistry` keyed by normalized caller phone number (`E.164`). When the caller texts a photo to the same hotline number (`+1 507 690 6958`), `/mms` matches `From` to the active call, immediately pushes a spoken filler (*"Got your photo — give me just a second to take a look"*) to prevent dead air, downloads the photo using Twilio credentials, runs observable-only vision analysis (`GR-03`), attaches it to the claim, updates the Live Dashboard, and lets Sarah describe what she sees aloud.

#### Q7: Should we initiate US A2P 10DLC registration for outbound SMS?
**No — skipped for V1** (see `DEC-07`). Twilio blocks A2P registration on Trial accounts, carrier/vetting fees cost ~$21.50 (almost the entire $25 hackathon credit), and approval takes days. A2P is **not** required for inbound Voice, inbound MMS photos, or Twilio Verify OTPs. Post-call outbound SMS receipts run **best-effort** (working on verified test phones for the demo video) and fall back gracefully to the Live Adjuster Dashboard receipt if blocked by carrier filters (Error `30034`).

#### Q8: What happens if a caller merges a 3rd person onto the phone call (multi-party)?
On a standard single-leg phone call, merging a 3rd person on a mobile phone sends Twilio **one mixed audio stream**, so the AI cannot reliably separate who is speaking or verify the new participant's identity. Proper multi-party support requires **Twilio Voice Conference** with separate participant legs and per-caller verification — explicitly deferred post-V1 (`DEC-12`).

#### Q9: How does `app/services/verification_service.py` work, and which Twilio API validates the OTP?
We use the **Twilio Verify v2 API** (via the official `twilio` Python SDK — **no A2P 10DLC registration required**):
- **Send OTP:** `client.verify.v2.services(TWILIO_VERIFY_SERVICE_SID).verifications.create(to=caller_e164, channel="sms")`
  *(Under the hood: `POST https://verify.twilio.com/v2/Services/{ServiceSid}/Verifications`.)*
- **Validate OTP:** `client.verify.v2.services(TWILIO_VERIFY_SERVICE_SID).verification_checks.create(to=caller_e164, code=digits)`
  *(Under the hood: `POST https://verify.twilio.com/v2/Services/{ServiceSid}/VerificationCheck`.)*

**End-to-End Hybrid Verification Logic (`FR-04`, `GR-02`):**
1. **Digit cleanup (`extract_digits`):** Converts spoken words (*"two four six eight"*, *"oh"*) and DTMF keypad digits (buffered in `app/main.py` until 4 digits in PIN mode, 6 digits in OTP mode, `#`, or 1.8s pause) into pure digits.
2. **Sending (`send_otp`):** Runs Twilio Verify inside `asyncio.to_thread()` so live voice never blocks. **Twilio itself** generates, texts, and expires the 6-digit OTP (our backend never generates or stores raw OTP codes). If Twilio Verify env vars (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_VERIFY_SERVICE_SID`) are blank or SMS delivery fails (e.g., Trial restriction / landline), it automatically falls back to `pin_fallback`.
3. **Validating (`check_code`):** First checks whether the digits match a valid fallback PIN (`DEMO_FALLBACK_PIN`, default `2468`, or the last 4 digits of the caller's phone). Otherwise, if an OTP was sent, it calls Twilio Verify's `verification_checks.create(...)` — **only `status == "approved"` passes**.
4. **3-Attempt Lockout (`tool_registry.py`):** Counts failed attempts per call; after 3 consecutive failures, transitions to `AUTH_FAILED_CALLBACK`, blocks all policy/claim tools (`GR-02`), and logs a `CallbackRequest` (`reason="auth_failed"`).

---

### 2. Architecture, AI & Data Layer

#### Q10: Do we need RAG and MCP to check whether a policy and vehicle are covered — and how does RAG handle different policies per person?
- **For structured policy checks — NO RAG, use SQL (`policies`, `policy_coverages`, `policy_participants`, `vehicles`):** Policy status, start/end dates (`effective_date`, `expiration_date`), coverage types, exact dollar limits, deductibles, driver roles, and active covered vehicles are stored **per `policy_id`** in relational SQL tables. Checks are instant, deterministic, and zero-hallucination (`FR-15`, `FR-16`).
- **For unstructured policy wording — YES RAG (`policy_doc_chunks` + `pgvector`):** Real insurance contracts have prose terms (exclusions, rideshare rules, hail/glass, hit-and-run) that don't fit numeric SQL columns. If similarity falls below `0.72`, `rag_service.py` returns `NO_MATCHING_CLAUSE` so Sarah says *"not on file — your adjuster will confirm"* instead of hallucinating (`GR-05`).
- **How RAG works when every person has a different policy (Tenant Isolation):**
  1. **Shared base policy form (`policy_id = NULL`):** ~90% of standard legal wording is identical across a carrier's state auto form — represented by our 6 seeded baseline chunks.
  2. **Per-customer endorsements/riders (`policy_id = <caller's policy_id>`):** Any personal rider (e.g., Rideshare Endorsement or Custom Equipment Rider) is stored tagged with that customer's `policy_id`.
  3. **Strict query filter (`app/services/rag_service.py`):** Every search filters strictly to `policy_id == verified_caller_policy_id OR policy_id IS NULL` — guaranteeing RAG searches only that caller's endorsements plus the shared base form, and can never leak another policyholder's terms.
- **MCP:** **Not required in V1** (`DEC-04`). Direct Python tools behind our stage-gated registry are faster, simpler, and enforce hard security/stage gates cleanly.

#### Q11: How does Policy RAG work end-to-end (chunking, embedding, database storage, and live retrieval)?
Our RAG pipeline (`app/services/rag_service.py`) is built to be fast during phone calls, zero-dependency locally, and strictly grounded (`GR-05`):

1. **Chunking Strategy (Clause-Level Semantic Chunks):**
   - Policy prose is split by **meaningful contract clause** (`section_title` + `content`), not fixed character counts — so deductibles, limits, or exclusions are never cut in half.
   - Startup seeds 6 shared carrier clauses in `app/db/seed.py` (`STANDARD_POLICY_CHUNKS`: Collision, Comprehensive/Glass, Rental Reimbursement, Roadside/Towing, Uninsured Motorist/Hit-and-Run, General Exclusions). Customer-specific endorsements/riders are inserted as additional chunks tagged with that customer's `policy_id`.

2. **Embedding Model & Caching (`gemini-embedding-001`):**
   - Controlled by `EMBEDDING_MODEL=gemini-embedding-001` in `app/config.py` via `google-genai`'s async `client.aio.models.embed_content(...)`.
   - **Lazy single-batch caching:** On the first RAG query, `rag_service.py` embeds the caller's query **plus** any un-embedded chunks together in **one single batch HTTP call**, then saves each chunk's vector into `embedding_json` in the database. Every subsequent call only embeds the caller's 1 short question (~200ms).
   - **Offline fallback:** In unit tests / CI with no `GEMINI_API_KEY`, `rag_service.py` automatically falls back to a deterministic stop-word-filtered lexical similarity scorer (threshold `>= 0.25`) so tests run 100% offline.

3. **Which Database Stores the Embeddings:**
   - Stored directly inside our **existing relational database** in the **`policy_doc_chunks`** table (`app/db/models.py`) — no separate vector database (Pinecone/Chroma/Weaviate) required:
     - **Local dev & tests:** SQLite (`data/claimconnect.db` via `sqlite+aiosqlite`).
     - **Production (Railway):** Managed **PostgreSQL** (`postgresql+psycopg`), where `app/db/database.py` automatically enables `CREATE EXTENSION IF NOT EXISTS vector;` on startup so we can add a native `pgvector` HNSW index when scaling to large PDF libraries.
   - **Table columns:** `chunk_id` (UUID PK), `policy_id` (nullable FK — `NULL` for shared base form, specific `policy_id` for per-customer riders), `section_title`, `content`, `embedding_json` (JSON float array).

4. **When & How Retrieval Happens During a Live Call:**
   - **Precondition (`GR-02` + `FR-17` + `GR-01`):** `search_policy_wording(query)` is **physically absent** from the LLM's tool list until the caller is verified, authorized (`can_manage_claims = True`), and safe.
   - **When triggered:** Available at **any** verified stage (even mid-intake, e.g., caller asks *"Wait, does my policy cover hail or Uber driving?"*). Numeric questions (deductibles, limits, active dates) route to `get_policy_summary` (SQL); unstructured wording questions route to `search_policy_wording(query)` (RAG).
   - **Retrieval & Grounding (`GR-05`):**
     1. Filters SQL rows strictly to `policy_id == verified_policy_id OR policy_id IS NULL` (tenant isolation).
     2. Computes cosine similarity between the query vector and each allowed chunk vector.
     3. Returns the top `k = 2` passages scoring **`>= 0.72`**.
     4. If nothing scores `>= 0.72` (e.g., *"racing on a private track"*), returns `{"found": false, "status": "NO_MATCHING_CLAUSE", "passages": []}` so Sarah states *"that detail isn't on file — your adjuster will confirm"* rather than guessing.
     5. Writes a `GR-05` audit row to `guardrail_audit_events`, answers concisely, and resumes the caller's previous intake step automatically.

#### Q12: Why Google Gemini 4 (`gemini-4-hydrogen` & `gemini-embedding-001`) as default instead of only OpenAI or Claude?
`gemini-4-hydrogen` offers fast streaming time-to-first-token (critical for natural phone feel), built-in native vision for MMS photos, low cost for running 19-case evaluation suites, and official Twilio Conversation Relay starter support. `gemini-embedding-001` converts policy document chunks into vectors for `pgvector` RAG search. Better yet, our `llm_factory.py` is **model-agnostic** (`DEC-02`) — switching to OpenAI (`gpt-4.1`) or Claude (`claude-sonnet`) is a single environment variable change, letting us benchmark providers directly in LangSmith.

#### Q13: What is Mem0, where does it store memories, and do we need a `MEM0_API_KEY` on Railway?
**Mem0** (`mem0.ai`) is a dedicated **AI memory layer** that automatically extracts, deduplicates, and retrieves long-term personal facts across separate conversations (like a caller's preferred name, recent `CLM-XXXX`, vehicle, or preference for PIN verification).
- **Where memories are stored (`app/services/memory_service.py`):**
  1. **Cloud mode (`MEM0_API_KEY` set):** Stored in **Mem0's managed Cloud** (`https://api.mem0.ai/v1/memories/`, backed by Mem0's vector store), keyed by a privacy-safe **SHA-256 hash of the caller's phone (`phone_memory_key`)** — never the raw phone number.
  2. **Local fallback (`MEM0_API_KEY` omitted):** Stored locally in the gitignored JSON file `./data/caller_memory.json` so Call #2 returning-caller recognition works out-of-the-box with zero signup.
- **How it works during a live call:** At `setup`, we run a non-blocking lookup with a hard **1.5s timeout** (`NFR-04`) so Sarah can greet returning callers naturally (*"Welcome back, Rohit"*). After hang-up, a background `asyncio.create_task` saves key takeaways without slowing live speech.
- **Do we need `MEM0_API_KEY` on Railway?** **No — it is optional.** Without it, ClaimConnect falls back cleanly to `/data/caller_memory.json` on Railway's persistent volume (zero cost, zero extra account). However, adding a free-tier `MEM0_API_KEY` from `app.mem0.ai` enables real Mem0 Cloud semantic memory across redeployments and strengthens the hackathon/FDE stack showcase.
- **Boundary vs. Postgres:** Mem0 is for **conversational memory & personalization only** — **PostgreSQL** remains the sole authoritative source of truth for claim status (`CLM-XXXX`), policy dates/limits, and verification state (`DEC-05`).

#### Q14: How do we guarantee Sarah won't sound scripted, force `YYYY-MM-DD`, loop on silence, or hang idle?
All four are formally mandated in `01-FRD.md` (`NFR-02`, `FR-13`) and engineered in `03-TECH-DESIGN.md`:
1. **Non-scripted speech:** Prompt bans tool narration (*"let me note that"*) and treats tool directives as internal guidance, not scripts.
2. **Natural dates:** Accepts *"April 12th, 1985"*, *"yesterday"*, etc., normalized silently without ever asking for `YYYY-MM-DD`.
3. **Anti-loop silence timer:** Server-side `silence_guard.py` waits patiently and sends at most 2 short varied check-ins (never repeating the full question) before saving a draft and cleanly disconnecting.
4. **No post-result idle hang:** Immediately after sharing a claim number or status, `WRAP_UP` asks *"Is there anything else I can help with today?"* and sends Twilio `{"type": "end"}` on *"No"* or after 10s of silence.

#### Q15: What does `GR` mean (`GR-01`–`GR-05`), and why does `GR-01` use Regex + a `trigger_safety_escalation` tool instead of only an LLM?
**GR** stands for **Guardrail Requirement** (from `01-FRD.md`, alongside `FR` = Functional, `DR` = Dashboard, `NFR` = Non-Functional):
- **`GR-01`** Safety / 911 escalation first | **`GR-02`** Hard auth gate | **`GR-03`** No fault/cost/payout guesses | **`GR-04`** Verbal read-back + SHA-256 digest + explicit "yes" | **`GR-05`** Grounded SQL + RAG policy answers only.

For **`GR-01`**, we use a **two-layer hybrid defense-in-depth** design:
1. **Layer 1 — Deterministic Regex (`< 1ms` in `guardrail_router`):** Catches explicit emergency words (*"bleeding"*, *"neck hurts"*, *"chest pain"*, *"fire"*, *"911"*, *"trapped"*) with **zero extra latency**, zero extra token cost, and 100% deterministic audit-proof enforcement before the LLM runs.
2. **Layer 2 — LLM-invoked `trigger_safety_escalation` tool (`tool_registry.py`):** Always available pre-auth and post-auth on Sarah's normal turn (no separate classifier round-trip!). Catches subtle emergencies regex might miss (e.g., *"my toddler isn't waking up in the backseat"* or *"fuel is leaking"*), flips `safety_status = "unsafe"`, logs `GR-01 escalated` + a callback request, blocks all claim tools, and advises dialing 911.

#### Q16: What is SSE, and why did we use SSE instead of WebSockets for the Live Adjuster Dashboard?
**SSE (Server-Sent Events)** is a standard HTTP streaming protocol (`Content-Type: text/event-stream`) that lets the server push real-time events one-way to the browser over a single persistent HTTP connection (`new EventSource('/api/events/stream')` in `app/static/dashboard.html`).

| Dimension | WebSockets (`WSS /ws`) | SSE (`GET /api/events/stream`) |
| --- | --- | --- |
| **Direction** | Full-duplex (two-way) | One-way (server → browser) |
| **Where we use it** | **Twilio Conversation Relay** — continuous bidirectional caller speech, barge-in interrupts, DTMF, and streaming Sarah TTS tokens | **Live Adjuster Dashboard** — pushing `call_started`, `transcript`, `stage_changed`, `photo_attached`, `claim_created`, `claim_updated`, and `telemetry_updated` in `< 500ms` |
| **Browser & Proxy UX** | Requires manual heartbeat & reconnect logic | Native browser auto-reconnect, plain HTTP/HTTPS, zero extra libraries, works cleanly behind Cloudflare Tunnel & Railway proxies |
| **Adjuster Actions** | — | Standard REST `PATCH /api/claims/{id}/status` for 1-click status updates (simple, cache-safe, easy to test) |

#### Q17: Can one adjuster browser handle 100+ parallel live calls, and how would we scale this in production?
- **Hackathon V1 scope (1–10 concurrent calls):** Our V1 `DashboardEventBus` and `ActiveCallRegistry` run in-memory inside one FastAPI process, and `dashboard.html` coalesces bursts of SSE events with a **400ms refresh throttle** (`scheduleRefresh()`) so multiple events per turn never trigger redundant API storms.
- **What breaks at 100–10,000 parallel calls (Enterprise Scale):**
  1. Streaming every turn of 100 live transcripts into a single browser DOM (~25–30 events/sec) would overload one tab.
  2. In-memory registries cannot share state across multiple horizontally scaled FastAPI containers.
- **Enterprise Production Scaling Pattern:**
  1. **Delta SSE patches:** Apply targeted JSON diffs per row/card instead of refetching full queues.
  2. **Scoped subscriptions:** The main queue subscribes only to lightweight summary events (`call_started`, `claim_created`, `stage_changed`); an adjuster opens a call-scoped SSE stream (`/api/events/stream?call_sid=...`) only for the 1–2 live calls they actively inspect.
  3. **Redis Pub/Sub + Queue Routing:** Move `ActiveCallRegistry` and `DashboardEventBus` to **Redis Pub/Sub** across multiple FastAPI replicas, and paginate/filter by adjuster team assignment (each adjuster monitors their assigned queue, not all 100 raw calls).

#### Q18: Does every caller hold their own WebSocket, and how does `/mms` find the right `/ws` across multiple servers in production?
- **1 live call = 1 dedicated WebSocket (`/ws`):** Yes — 100 simultaneous calls mean 100 open `/ws` connections. Because FastAPI + Uvicorn run on a non-blocking **`asyncio` event loop** (not 1 OS thread per call) and > 95% of a call is network I/O wait (speech, LLM streaming, DB queries), a single FastAPI worker comfortably handles **hundreds to a few thousand** concurrent WebSockets. Bottlenecks hit first on DB write concurrency (solved by PostgreSQL + connection pooling) and LLM RPM/TPM rate limits.
- **How `POST /mms` finds the exact live `/ws` in a multi-server production system (Redis Registry + Redis Pub/Sub):**
  In V1 (single server), `ActiveCallRegistry` is an in-memory dict. Behind a load balancer with multiple FastAPI containers, `POST /mms` may land on **Server B** while the caller's live `/ws` socket lives on **Server A**. Production solves this in 5 steps:
  1. **Register + Subscribe on `/ws` connect (Server A):** When the call starts, Server A writes a TTL key in shared **Redis**: `active_call:phone:{E164}` → `{call_sid, server_id, is_verified}` (e.g., 2-hour TTL refreshed on heartbeats) and subscribes to Redis Pub/Sub channel `call_events:{call_sid}`.
  2. **O(1) Lookup on `POST /mms` (Server B):** Server B normalizes Twilio's `From` phone number and queries Redis `GET active_call:phone:{E164}` (`< 1ms`) to get the active `call_sid` (and confirm `is_verified == True`).
  3. **Publish Instant Filler + Vision Result (Server B):** Server B immediately publishes `{"type": "tts_filler", ...}` to `call_events:{call_sid}` (`< 1s` anti-dead-air), then downloads media, stores it in object storage (S3/GCS), runs `GR-03` Vision, saves to PostgreSQL, and publishes `{"type": "mms_photo_attached", "assessment": ..., "spoken_reply": ...}` to `call_events:{call_sid}`.
  4. **Exact WebSocket Delivery (Server A):** Only Server A is subscribed to `call_events:{call_sid}`. Its async listener receives the event, mutates the call's shared `call_state` in-place (appending photo facts to `history` and invalidating old `GR-04` digests), pushes Sarah's TTS text down that exact open `/ws`, and re-arms `SilenceGuard`.
  5. **Safe Cleanup:** On hang-up, Server A unsubscribes and runs an atomic compare-and-delete on `active_call:phone:{E164}` (so a rapid callback isn't accidentally deleted); if a container crashes, the Redis TTL auto-expires stale entries. *(Bonus edge case: if someone texts photos from a different phone number than the voice call, production can issue a short signed upload link or claim-token SMS tied directly to `call_sid`/`claim_id`.)*

#### Q19: What are the 19 automated eval cases (`EVAL-01`–`EVAL-19`), and how do they differ from `tests/`?
- **`tests/` vs. `evals/`:** Our unit tests (`tests/`) use deterministic fake LLMs to verify Python plumbing, DB transactions, and FastAPI endpoints in ~2 seconds. Our **eval suite (`evals/`)** tests **real AI agent behavior** across all **19 canonical guardrail and workflow scenarios** (`EVAL-01`–`EVAL-19` in `docs/02-SPECS.md`), generating a scored JSON/Markdown report (`evals/latest_report.json` & `evals/latest_report.md`) and optional LangSmith experiment dashboard.
- **Two execution modes (`evals/run_evals.py`):**
  1. **`--mode live` (Real LLM API calls):** Executes the real `ClaimWorkflowOrchestrator` + live `gemini-3.1-flash-lite` (voice), `gemini-4-hydrogen` (vision), and `gemini-embedding-001` (RAG) — proving the actual LLM obeys `GR-01`–`GR-05` with zero hallucinations, zero repair-cost/fault guesses, and zero premature submissions (~$0.01–$0.02 per 19-case run; supports swapping `LLM_PROVIDER` to compare Gemini vs. OpenAI/Anthropic side by side).
  2. **`--mode offline` (Deterministic CI mode):** Runs all 19 eval definitions and rubric graders against deterministic scripts in `< 3s` with zero external API cost so CI/pytest catches regressions instantly.
- **Scenario breakdown (19 cases):** Safety & Auth (`EVAL-01`–`04`, `18`), Compliance & RAG Grounding (`EVAL-05`–`09`), Cold-Call Provisioning / Intake / Vehicles / Policy Dates / Drafts / Duplicates (`EVAL-10`–`12`, `14`, `16`–`17`), and End-to-End Dashboard Status / SMS Fallback / Telemetry (`EVAL-13`, `15`, `19`).

#### Q20: What is LangSmith integration, and do we need a `LANGSMITH_API_KEY`?
**LangSmith** (`smith.langchain.com`) is LangChain's hosted **observability and AI evaluation platform** (free developer tier available) that integrates natively with LangGraph:
1. **Live Call Tracing:** When `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` are configured, every live call turn automatically logs a nested trace tree (`guardrail_router` → `agent_node` → `tool_gate` → `finalize_node`), exact system prompts, tool inputs/outputs, per-step latency, and token metrics. Our Dashboard telemetry table (`DR-07`) surfaces a direct clickable **`Open Trace`** (`langsmith_run_url`) link per call.
2. **Eval Experiment Tracking:** Running `.venv/bin/python -m evals.run_evals --mode live --upload-langsmith` syncs our 19-case dataset to LangSmith, runs every case, attaches per-guardrail pass/fail feedback scores, and produces a shareable scorecard comparing prompt revisions or LLM providers.
3. **Optional / Zero-Crash Without a Key:** If `LANGSMITH_API_KEY` is omitted, live calls and all 19 evals still run 100% locally with zero errors and save full scorecards to `evals/latest_report.json` and `evals/latest_report.md`.

---

### 3. Infrastructure & Deployment

#### Q21: What is Railway (vs. Streamlit Community Cloud & GCP / Cloud Run), and why did we pick it?
- **Railway vs. Streamlit Community Cloud:** Streamlit Community Cloud only hosts lightweight Python UI apps (no custom FastAPI WebSockets, no Postgres DB, sleeps when idle). **Railway** (`railway.com`) is a full backend + database cloud that auto-deploys FastAPI from GitHub with always-on HTTPS/WSS, one-click managed **PostgreSQL (`pgvector`)**, and persistent disk volumes (~$5/month Hobby tier).
- **Why Railway over GCP / Cloud Run (`DEC-10`)?**
  - **You CAN run ClaimConnect on Google Cloud Run** (Cloud Run supports WebSockets up to 60 minutes per call, and our FastAPI container is 100% portable).
  - **Tradeoff:** GCP requires extra setup (IAM, Artifact Registry, Cloud SQL Auth Proxy / VPC, GCS bucket for photos) and **Cloud SQL** starts around ~$10–$25+/month unless you have GCP credits — whereas Railway ships FastAPI + Postgres + volume in 5 minutes from one dashboard for ~$5/month.
  - **Other alternatives:** *AWS ECS/App Runner* (heavier IAM/VPC/RDS setup for a hackathon), *Render* (free tier sleeps, dropping judge calls), and *Fly.io + Supabase/Neon* (splits app & DB across two platforms).
  - **Locked Decision:** Keep **Railway** for V1 (`DEC-10`); easy to move our FastAPI container to **GCP Cloud Run + Cloud SQL/Neon + GCS** later if needed.

#### Q22: How do we deploy ClaimConnect to Railway (step-by-step instructions)?
Once `Dockerfile` and `railway.toml` are added to the repo (Milestone 4b), deploying ClaimConnect from GitHub to Railway takes ~5–10 minutes:

1. **Create the Railway Project from GitHub:**
   - Sign in at https://railway.com with GitHub → click **New Project → Deploy from GitHub repo** → choose `Rohit-Saini-Sfdc/claimconnect-voice-agent`.
   - Railway watches `main` and auto-builds/redeploys whenever you push.
   - Keep **Replicas = 1** (`single always-on container`) in V1 so `/ws`, `/mms`, `ActiveCallRegistry`, and `DashboardEventBus` share the same process memory (see Q18 for multi-replica Redis scaling).

2. **Add Managed PostgreSQL (`pgvector`):**
   - Inside the same Railway project canvas, click **+ New → Database → Add PostgreSQL** *(or Railway's `pgvector` Postgres template)*.
   - Railway automatically exposes `${{Postgres.DATABASE_URL}}`.
   - Zero code changes needed: `app/db/database.py` rewrites `postgres://` / `postgresql://` to `postgresql+psycopg://`, enables `pgvector`, creates all 11 tables, and seeds starter RAG clauses + QA personas automatically on boot.

3. **Mount a Persistent Volume (for MMS Damage Photos):**
   - Click your FastAPI service → **Volumes → Add Volume** → set **Mount Path** to `/app/data`.
   - Without a volume, container redeploys wipe local disk files; with `/app/data` mounted, `PHOTO_STORAGE_DIR=/app/data/photos` (and fallback memory JSON) persist across deployments.

4. **Set Environment Variables (FastAPI Service → Variables):**
   | Variable | Value / Notes | Required? |
   | --- | --- | --- |
   | `LLM_PROVIDER` | `gemini` | Yes |
   | `VOICE_MODEL` / `VISION_MODEL` | `gemini-3.1-flash-lite` / `gemini-4-hydrogen` | Yes |
   | `GEMINI_API_KEY` | Dedicated `claimconnect-Twilio-hackathon` project key | Yes |
   | `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (Railway reference variable) | Yes |
   | `PHOTO_STORAGE_DIR` | `/app/data/photos` (matches mounted volume) | Yes |
   | `PUBLIC_DOMAIN` | `<your-app>.up.railway.app` (bare hostname, no `https://`) | Yes |
   | `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` | From Twilio Console (needed for MMS download & signature validation) | Yes |
   | `TWILIO_PHONE_NUMBER` | `+15076906958` | Yes |
   | `TWILIO_VALIDATE_SIGNATURE` | `true` (enforces `X-Twilio-Signature` security in production) | Recommended |
   | `DEMO_FALLBACK_PIN` | `2468` (shown on Dashboard Judge Quick-Start Strip) | Yes |
   | `TWILIO_VERIFY_SERVICE_SID` | From Twilio Verify Console (for live SMS OTP) | Optional |
   | `LANGSMITH_TRACING` / `LANGSMITH_API_KEY` | `true` + key from `smith.langchain.com` (live call traces in Dashboard) | Optional |
   | `MEM0_API_KEY` | Free-tier key from `app.mem0.ai` (falls back to `/app/data` JSON when omitted) | Optional |

5. **Generate Your Permanent Public HTTPS/WSS Domain:**
   - Open FastAPI Service → **Settings → Networking → Generate Domain**.
   - Railway issues a permanent HTTPS + WSS URL (e.g., `https://claimconnect-voice-agent-production.up.railway.app`) with auto-renewed TLS. Copy the hostname into `PUBLIC_DOMAIN` (Step 4) so `/twiml` advertises `wss://<PUBLIC_DOMAIN>/ws`.

6. **Point Twilio Webhooks to Railway (`+1 507 690 6958`):**
   - In Twilio Console → **Phone Numbers → Manage → Active numbers → `+1 507 690 6958`**:
     - **Voice → A call comes in:** Webhook `https://<your-app>.up.railway.app/twiml` (`HTTP POST`)
     - **Messaging → A message comes in:** Webhook `https://<your-app>.up.railway.app/mms` (`HTTP POST`)
   - Click **Save configuration**. *(Remember to redeem your $25 hackathon promo code after Jan 5, 2027 to upgrade off Trial so judges can call cold without a trial prompt.)*

7. **Verify Production End-to-End:**
   - Check `https://<your-app>.up.railway.app/health` → confirm `"status": "ok"` and `"database": "postgres"`.
   - Open `https://<your-app>.up.railway.app/` → confirm **Live SSE Connected** and your hotline/PIN strip render cleanly.
   - Place Call #1 to `+1 507 690 6958`, text a damage photo mid-call, click **In Review** on the Dashboard, and place Call #2 to hear the live updated status!
   - *(Local dev remains unchanged: keep using local SQLite + Cloudflare Quick Tunnel from Q1 whenever testing local edits before pushing to `main`.)*

#### Q23: What is `sqlite+aiosqlite:///./data/claimconnect.db`, and can we name it anything?
It is a **SQLAlchemy async connection URL** split into three parts:
- **`sqlite`** — Uses SQLite, a lightweight single-file local database (so you don't need to install or run a Postgres server on your Mac during development and offline tests).
- **`+aiosqlite`** — The async Python driver so database reads/writes never block FastAPI's real-time voice WebSocket loop.
- **`///./data/claimconnect.db`** — The local file path (`///` means a local file; `./data/claimconnect.db` is relative to your repository root).

**Can you name it anything?** Yes — set `DATABASE_URL` in your local `.env` to any folder and `.db` filename you prefer (e.g., `sqlite+aiosqlite:///./data/my_claims.db`). `app/db/database.py` creates the directory and file automatically, and `.gitignore` ignores `data/` and `*.db` so local test data is never committed. In production on **Railway**, swap `DATABASE_URL` to Railway's managed **PostgreSQL** URL (`postgresql+psycopg://...`) with zero code changes.

#### Q24: What is the SQLAlchemy ORM layer, and why do we use it?
**ORM (Object-Relational Mapper)** translates between Python objects and relational database tables so we don't have to hand-write dialect-specific raw SQL strings everywhere:
- **Tables as classes (`app/db/models.py`):** Each Python class (`Policy`, `PolicyCoverage`, `Vehicle`, `Claim`, `GuardrailAuditEvent`) maps to a database table, and its typed attributes map to columns.
- **Pythonic queries:** Calls like `session.add(claim)` and `select(Policy).where(...)` are compiled into safe, parameterized SQL automatically.
- **Why we chose SQLAlchemy 2.0:** (1) **Zero-rewrite portability** between local **SQLite** and production **Railway PostgreSQL** via `DATABASE_URL`, (2) **non-blocking async I/O** (`AsyncSession`) during live voice WebSockets, and (3) built-in schema creation and SQL-injection protection.

#### Q25: What exact starter data does `app/db/seed.py` seed (and auto-provision)?
`app/db/seed.py` populates four sets of data automatically (idempotently on startup, plus on-demand when a new caller verifies):

**1. Standard Policy Coverages (`policy_coverages` — attached to every seeded & auto-provisioned policy)**
| Coverage Type | Included | Limit (USD) | Per-Day / Max Days | Deductible (USD) |
| --- | --- | --- | --- | --- |
| `collision` | Yes | $50,000 | — | $500 |
| `comprehensive` | Yes | $50,000 | — | $250 |
| `liability_bi` (Bodily Injury) | Yes | $100,000 | — | $0 |
| `liability_pd` (Property Damage) | Yes | $50,000 | — | $0 |
| `rental` (Rental Reimbursement) | Yes | — | $40/day (max 30 days) | $0 |
| `roadside_towing` | Yes | $150 | — | $0 |
| `uninsured_motorist` | Yes | $100,000 | — | $250 |

**2. Startup QA Test Personas (`seed_baseline_data` — inserted once at server startup)**
| Policy # | Phone (E.164) | Holder Name | Role (`can_manage_claims`) | Policy Status & Dates | Vehicle (VIN Last 4) | Purpose |
| --- | --- | --- | --- | --- | --- | --- |
| `POL-90001` | `+15550009001` | Jordan Lapsed | `named_insured` (`True`) | `lapsed` (effective `today - 395d`, expired `today - 30d`) | `2020 Toyota Camry` (`9001`, coverage ended `today - 30d`) | Tests `FR-16` (`policy_in_force = False` → submits as `coverage_review`) |
| `POL-90002` | `+15550009002` | Alex Listed | `listed_driver` (`False`) | `active` (`today - 120d` to `today + 245d`) | `2022 Ford Escape` (`9002`, active) | Tests `FR-17` (blocks claim access & logs `not_authorized` callback) |

**3. Cold-Call Judge Auto-Provisioned Policy (`provision_demo_policy_for_caller` — runs automatically when any unknown caller passes OTP/PIN)**
- **Policy:** `POL-<5-digit phone hash>`, `status = "active"`, `effective_date = today - 120 days`, `expiration_date = today + 245 days`, `is_demo_provisioned = True`.
- **Participant:** `caller_phone` (normalized E.164), `holder_name = "Valued Policyholder"` (updated automatically once caller states their name), `role = "named_insured"`, `can_manage_claims = True`.
- **Active Vehicles (2 listed vehicles to exercise `FR-15` vehicle selection):**
  1. `2023 Honda Accord` (VIN last 4: `4821`, active since policy effective date)
  2. `2021 Subaru Outback` (VIN last 4: `7394`, active since policy effective date)
- **Coverages:** All 7 rows from the Standard Policy Coverages table above.

**4. Shared Policy Wording RAG Chunks (`policy_doc_chunks`, `policy_id = NULL` — inserted once at startup for `GR-05`)**
1. **Collision Coverage & Deductible** — Covers physical damage from colliding with another vehicle or stationary object (rear-end, parking lot); standard $500 deductible; fault & repair cost determined exclusively by a licensed adjuster.
2. **Comprehensive Coverage & Glass** — Covers hail, severe weather, theft, vandalism, falling objects, fire, animal strike, and windshield/glass breakage; standard $250 deductible.
3. **Rental Car Reimbursement** — Temporary rental vehicle during covered repairs up to $40/day for max 30 days.
4. **Roadside Assistance & Towing** — Towing from accident/disablement scene to nearest qualified repair facility up to $150/incident.
5. **Uninsured Motorist & Hit-and-Run** — Applies when at-fault driver has no active insurance or leaves the scene; notes prompt reporting and police report assist adjuster review.
6. **General Policy Exclusions** — Excludes intentional damage, normal wear/tear or mechanical breakdown, unauthorized commercial delivery/rideshare without endorsement, and damage outside policy effective dates.

---

### 4. Hackathon & Judge Testing

#### Q26: How can a Devpost judge call the hotline cold without pre-registering?
When an unrecognized phone number calls `+1 507 690 6958` and passes Hybrid Verification (Twilio Verify SMS OTP or fallback demo PIN `2468` shown on the dashboard's **Judge Quick-Start Strip**), the backend auto-provisions a realistic **2-vehicle sandbox auto policy** (`POL-XXXXX`). The judge can complete Call #1 + MMS photo, click **"In Review"** on the Live Adjuster Dashboard, and call back 15 seconds later for Call #2 to hear returning-caller memory + live updated status!

#### Q27: What Twilio Voice AI Hackathon rules must we remember?
- **Track:** Track 1 (*The Voice AI Agent*) — deadline **Jan 25, 2027, 5:00 PM PT**.
- **Required Deliverables:** Working live phone number (upgrade off Trial after Jan 5 using the $25 promo code), public repo with **MIT open-source license**, text description, and a **public YouTube demo video under 3 minutes** (show a live working call in the first 10–15 seconds).
- **Multi-Submission Rule:** Multiple entries by the same entrant must be **unique and substantially different**.
- **Post-Deadline Freeze:** Do **not** modify the repo, video, or linked materials after Jan 25, 2027, 5:00 PM PT (make a copy/fork to continue building afterward).
