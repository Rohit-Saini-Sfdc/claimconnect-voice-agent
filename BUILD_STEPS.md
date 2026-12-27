# ClaimConnect Voice Agent — Step-by-Step Build Log

A chronological, step-by-step record of how **ClaimConnect Voice Agent** is being built from scratch for the **Twilio Voice AI Hackathon** (Track 1: *The Voice AI Agent*).

- **Repository:** https://github.com/Rohit-Saini-Sfdc/claimconnect-voice-agent
- **Hackathon:** https://twilio.devpost.com (Submission deadline: Jan 25, 2027, 5:00 PM PT)
- **Use Case:** Auto Insurance First Notice of Loss (FNOL) Voice Agent — real-time phone call with safety-first triage, identity verification, mid-call MMS damage photo submission, strict no-fault/no-repair-cost guardrails, verbal confirmation gate, claim creation, and SMS receipt.

---

## Progress Overview

| Step | Milestone | Status | Date |
| --- | --- | --- | --- |
| Step 0 | Hackathon Research, Use Case Selection & Repo Creation | Done | 2026-12-21 – 2026-12-24 |
| Step 1 | Enroll in Hackathon & Set Up Twilio Account | Done | 2026-12-24 |
| Step 2 | Provision Twilio Phone Number (Voice + SMS + MMS) & Billing/Promo | Number Ready (Promo Pending Jan 5) | 2026-12-24 |
| Step 3 | Requirements, Specs & Technical Design (FRD → Specs → Tech Design) | Complete (Approved) | 2026-12-24 |
| Step 4 | Incremental Build & Local End-to-End Call Testing | Done (Milestones 1–4b Complete) | 2026-12-24 – 2026-12-26 |
| Step 5 | Live Railway Deployment, Production Hardening & Observability | Live on Railway (Twilio Promo Upgrade Pending Jan 5) | 2026-12-26 |
| Step 6 | Demo Video & Devpost Submission | Demo Script Ready (Recording Pending) | — |

---

## Step 0: Hackathon Research, Use Case Selection & Repo Creation
**Status:** Done *(2026-12-21 – 2026-12-24)*

- [x] Reviewed Twilio Voice AI Hackathon requirements, Track 1 (*The Voice AI Agent*), rules, prizes, and 4 judging criteria (Technological Implementation, Design, Potential Impact, Innovation & Presentation).
- [x] Studied Twilio voice architecture options (Conversation Relay vs. Twilio Agent Connect vs. Media Streams) and the TwilioDevs Voice + MMS reference demo.
- [x] Selected baseline FDE-aligned stack:
  - **Voice / Telephony:** Twilio Conversation Relay (+ Programmable Messaging for mid-call MMS / outbound SMS + Verify)
  - **Runtime & Orchestration:** Python + FastAPI + LangGraph
  - **LLM:** OpenAI GPT-4o / GPT-4.1 or Claude *(to be finalized in design step)*
  - **Memory:** Mem0 or Postgres + pgvector *(to be finalized in design step)*
  - **Observability:** LangSmith + structured logging
  - **Deployment:** Railway / Render / Fly.io *(to be finalized in design step)*
- [x] Locked in the personal solo project concept: **ClaimConnect Voice Agent** (Auto Insurance FNOL).
- [x] Created public GitHub repository: `https://github.com/Rohit-Saini-Sfdc/claimconnect-voice-agent`.
- [x] Initialized this `BUILD_STEPS.md` log to document every step incrementally.

---

## Step 1: Enroll in Hackathon & Set Up Twilio Account
**Status:** Done *(2026-12-24)*

- [x] **1.1 — Enroll on Devpost:** Joined the Twilio Voice AI Hackathon individually (`https://devpost.com/submit-to/31893-twilio-voice-ai-hackathon/manage/submissions`).
- [x] **1.2 — Personal Twilio Account:** Confirmed existing Twilio account is active (`Trial balance: $10.82`, `36 days remaining` — plenty for local dev & testing until promo credits arrive).
- [x] **1.3 — Request $25 Hackathon Promo Code:** Submitted the Twilio credit request Google Form for **Track 1 (The Voice AI Agent)** on Dec 24, 2026. *(Note: Form indicated promo code distribution is paused until **Jan 5, 2027**.)*
- [x] **1.4 — Verify Twilio Console Access:** Confirmed access to `console.twilio.com` (`Account SID` & `Auth Token` kept strictly local — never committed to Git).

**Notes / Outcomes:**
- **Devpost Enrolled (2026-12-24):** Confirmed via welcome email. Key official rules noted:
  - Demo video must be **under 3 minutes and public on YouTube**.
  - AI tools are allowed for coding, planning, and writing; submission must show a real working agent.
  - **Post-deadline freeze:** Do **not** edit the repo, video, or linked materials after **Jan 25, 2027, 5:00 PM PT** (fork/copy the repo if continuing work afterward).
  - Official Twilio Hackathon Discord: https://discord.gg/bss29kMnG2
- **Twilio Account & Credits (2026-12-24):**
  - Existing Twilio trial account has **$10.82** balance and **36 days** left (covers past Jan 25).
  - Can build & test locally on the trial account right away (using Verified Caller ID), then redeem the $25 promo code once distribution resumes after **Jan 5, 2027** to upgrade the account before judge testing.

---

## Step 2: Provision Twilio Phone Number & Billing/Promo
**Status:** Phone Number Ready — Promo Redemption Pending Jan 5 *(2026-12-24)*

- [x] **2.1 — Add US Verified Caller ID:** Verified personal US cell phone number in Twilio Console for trial testing.
- [x] **2.2 — Provision US Twilio Phone Number:** Purchased a US (`+1`) local Twilio phone number with **Voice + SMS + MMS** capabilities using trial credit.
- [x] **2.3 — Evaluate A2P 10DLC Registration:** Intentionally **skipped** A2P 10DLC for now (not allowed on trial accounts and incurs ~$21.50 in carrier fees; not required for inbound Voice, inbound MMS photos, or Twilio Verify OTP).
- [ ] **2.4 — Redeem $25 Promo Code & Upgrade Account (After Jan 5, 2027):** Apply hackathon credit once distributed so judges can dial in without trial-account restrictions.

---

## Step 3: Requirements, Specs & Technical Design
**Status:** Done *(2026-12-24 — updated continuously to stay aligned with production code)*

- [x] **3.0 — 3-Round Requirements & Architecture Grill:** Locked in hybrid Twilio Verify + PIN fallback, unknown judge demo policy auto-provisioning, mid-call MMS + skip path, all 6 user journeys (`J1`–`J6`), all 5 deterministic guardrails (`GR-01`–`GR-05`), live Adjuster Review Dashboard with 1-click status updates, model-agnostic LLM factory (Google Gemini default + OpenAI/Claude swap), Postgres + `pgvector` + Mem0, LangSmith evals, and Railway hosting.
- [x] **3.1 — Functional Requirements Document ([docs/01-FRD.md](./docs/01-FRD.md)):** Approved v1.3 (added structured Postgres storage & deterministic verification for policy coverages, dollar limits, active start/end dates, and covered vehicles; RAG reserved strictly for unstructured policy clause wording; no MCP required in V1).
- [x] **3.2 — Product & Behavioral Specifications ([docs/02-SPECS.md](./docs/02-SPECS.md)):** Updated v1.2 and pushed for review (18-stage state machine, normalized `Policy` / `PolicyCoverage` / `PolicyParticipant` / `Vehicle` schemas, live dashboard + telemetry spec, and 19-case LangSmith guardrail eval matrix).
- [x] **3.3 — Technical Design Document ([docs/03-TECH-DESIGN.md](./docs/03-TECH-DESIGN.md)):** Drafted and pushed for review (full Mermaid system & LangGraph architecture, Conversation Relay / Verify / MMS bridge protocols, anti-loop silence state machine, model-agnostic Gemini/OpenAI/Claude factory, Postgres+`pgvector` + Mem0 schema, SSE dashboard APIs, 19-case LangSmith eval blueprint, Railway deployment, and 5-milestone build plan).
- [x] **3.4 — Decisions Log ([docs/DECISIONS.md](./docs/DECISIONS.md)) & FAQs ([docs/FAQS.md](./docs/FAQS.md)):** Created and pushed ADR-style decisions log (`DEC-01`–`DEC-12` with decision, owner, alternatives, rationale, and review status) and living project FAQ (`Q1`–`Q11`).

---

## Step 4: Incremental Build & Local Phone Testing
**Status:** Done *(2026-12-24 – 2026-12-26)*

- [x] **4.1 — Walking Skeleton ("Hello World" Live Call Echo):**
  - Added `.gitignore`, MIT `LICENSE`, minimal `requirements.txt`, `.env.example`, `app/main.py` (`/health`, `/twiml`, `/ws` Conversation Relay echo + DTMF + `"goodbye"` auto-disconnect), and `tests/test_step4_1.py` (3/3 passing).
  - Running locally on port `8765` behind a Cloudflare quick tunnel to verify real PSTN phone call connectivity before adding Gemini, LangGraph, or Postgres.
- [x] **4.2 — Live Phone Call Test (Verified Dec 24, 2026):** Dialed `<YOUR_TWILIO_HOTLINE>`, passed trial prompt, heard Elena's `welcomeGreeting`, spoke live, verified Conversation Relay WebSocket STT → FastAPI → TTS round-trip echo! Documented exact 8-step live call lifecycle in [docs/FAQS.md](./docs/FAQS.md).
- [x] **4.3 — Live Streaming Elena + Barge-In + Anti-Loop Silence Guard:**
  - Benchmarked Gemini streaming TTFT live (`gemini-3.1-flash-lite` `minimal` = **348ms warm TTFT**, `gemini-3.5-flash-lite` = 510ms, `gemini-4-hydrogen` `budget=0` = 1,541ms) — chose `gemini-3.1-flash-lite` default for sub-second voice turns while reserving `gemini-4-hydrogen` for MMS vision.
  - Added `app/config.py`, `app/agent/prompts.py`, `app/agent/llm_factory.py` (Gemini default, OpenAI/Claude swap), `app/telephony/silence_guard.py`, upgraded `app/main.py` for token streaming, `interrupt` cancellation, and `[[END_CALL]]` clean hang-up, plus offline pytest suite (`tests/test_voice_streaming.py`).
- [x] **4.4 — Milestone 2: LangGraph State Machine, Authoritative DB & Guardrails (`GR-01`–`GR-05`):**
  - Added async SQLAlchemy ORM layer (`app/db/database.py`, `app/db/models.py`, `app/db/seed.py`) with normalized `policies`, `policy_coverages`, `policy_participants`, `vehicles`, `policy_doc_chunks`, `claims`, `confirmation_digests`, `photo_evidence`, `guardrail_audit_events`, `callback_requests`, and `call_telemetry` tables (SQLite locally; seamless PostgreSQL + `pgvector` on Railway via `DATABASE_URL`).
  - Added core services (`verification_service.py` hybrid Twilio Verify OTP + env-configured DTMF/spoken fallback PIN, `policy_service.py` cold-call 2-vehicle auto-provisioning + active date/limit checks + role auth, `claim_service.py` natural date parser + draft recovery + duplicate detection + SHA-256 confirmation digests + sequential `CLM-XXXX`, `rag_service.py` batch `gemini-embedding-001` grounded policy wording search, `audit_service.py`).
  - Built 18-stage LangGraph `StateGraph` (`app/agent/state.py`, `app/agent/graph.py`, `app/agent/tool_registry.py`) enforcing `GR-01`–`GR-05` deterministically in Python, wired into `app/main.py` with DTMF keypad PIN buffering and dropped-call draft persistence (`J6`).
  - Verified **21/21 automated pytest tests passing** (`tests/test_milestone2_workflow.py` + `tests/test_voice_streaming.py`) plus a full 8-turn live Gemini end-to-end smoke test producing `CLM-1001` in 578–1,637ms per turn.
- [x] **4.5 — Milestone 3: Mid-Call MMS Photo Vision, Live Adjuster Dashboard & Mem0:**
  - Added `ActiveCallRegistry` (`app/telephony/call_registry.py`), real-time SSE `DashboardEventBus` & `CallMetricsTracker` (`app/services/telemetry_service.py`), observable-only `GR-03` Pydantic Vision analyzer (`app/agent/vision_service.py`, `gemini-4-hydrogen` default + OpenAI swap), and `POST /mms` mid-call & out-of-call photo webhook (`app/telephony/mms_routes.py`) with `< 1s` anti-dead-air filler and disk storage.
  - Added async `MemoryService` (`app/services/memory_service.py`, Mem0 Cloud REST API + resilient local fallback, hard 1.5s read timeout) and best-effort outbound SMS claim receipt (`app/telephony/twilio_clients.py`) handling A2P Error `30034` gracefully.
  - Added Live Adjuster Review Dashboard (`app/api/dashboard_routes.py` + `app/static/dashboard.html`) with Judge Quick-Start Strip (`DR-06`), live SSE call monitor (`DR-01`), Claims/Drafts/Callbacks queue (`DR-02`), MMS photo & `GR-01`–`GR-05` audit inspector (`DR-03`, `DR-04`), **1-Click Adjuster Status Toggle (`DR-05`)** reflected immediately in Call #2, and collapsible live call telemetry/cost table (`DR-07`).
  - Verified **26/26 automated pytest tests passing** (`2.25s`) + live `gemini-4-hydrogen` structured Vision smoke test.

- [x] **4.6 — Milestone 4a: 19-Case Guardrail Eval Suite & LangSmith Integration:**
  - Added optional LangSmith tracing & Dashboard trace linking (`app/services/langsmith_service.py`, `app/config.py`, `app/agent/graph.py`, `app/main.py`, `app/static/dashboard.html`) — non-blocking and zero-crash without `LANGSMITH_API_KEY`.
  - Built canonical 19-scenario eval suite (`evals/dataset.py`, `evals/evaluators.py`, `evals/scenarios.py`, `evals/run_evals.py`) covering `EVAL-01`–`EVAL-19` in both `--mode offline` (`$0` CI) and `--mode live` (real Gemini + 429 rate-limit backoff + `--upload-langsmith` dataset/experiment sync).
  - Hardened `GeminiVisionService` (`app/agent/vision_service.py`) with a strict 12s timeout + automatic `gemini-3.1-flash-lite` resilience fallback on transient `504 DEADLINE_EXCEEDED`, plus improved `GR-01` opening safe-phrase recognition and Twilio SDK `code=30034` detection.
  - Added Q19–Q20 on Evals & LangSmith and Q22 step-by-step Railway deployment instructions to [docs/FAQS.md](./docs/FAQS.md).
- [x] **4.7 — Milestone 4b: Production Packaging & Submission Docs (Ready for Local Testing & Later Railway Deploy):**
  - Added production container & Railway packaging files (`Dockerfile`, `.dockerignore`, `railway.toml`) configured for single always-on container + `/health` probe + `/app/data/photos` volume.
  - Added complete open-source `README.md` with architecture diagram, `GR-01`–`GR-05` enforcement table, Judge Quick-Start, local Cloudflare tunnel guide, eval commands, and Railway deployment instructions.
  - Added deployment readiness checks to `tests/test_milestone4_evals_langsmith.py` (**31/31 pytest tests passing**).

---

## Step 5: Live Railway Deployment, Production Hardening & Observability
**Status:** Live on Railway *(2026-12-26 — Twilio `$25` promo upgrade pending Jan 5, 2027)*

- [x] **5.1 — Voice Persona, Guardrail & Intake Hardening (`75e9e6a` → `52dfb90`):**
  - Switched Elena's default TTS voice to warm female Google Journey (`en-US-Journey-O`).
  - Fixed live Dashboard transcript auto-scroll to stay pinned to newest messages while preserving manual scroll-up.
  - Upgraded `GR-01` with semantic `confirm_caller_safe` tool + hardened regexes backed by **223 permutation tests** (`50fa259`), eliminating bare-`"Yes"` false 911 escalations.
  - Enforced strict 1 verification attempt per turn (`470ada1`) and enabled real **Twilio Verify v2 SMS OTP** (bypassing US A2P 10DLC carrier delays).
  - Enforced warm, strict **1-question-at-a-time sequential intake** (`0ba7f86`) via single-field prompt isolation and auto-inference of `incident_type` from caller description.
  - Captured exact provider `usage_metadata` token counts & rendered interactive KPI cards (`52dfb90`).
- [x] **5.2 — Live Railway Production Launch (`028bcf2`):**
  - Isolated `CREATE EXTENSION IF NOT EXISTS vector` in its own transaction (`app/db/database.py`) for clean Railway Managed PostgreSQL startup.
  - Deployed live at **https://claimconnect-voice-agent-production.up.railway.app/** with Railway Managed PostgreSQL, `/app/data` persistent photo volume, LangSmith project `claimconnect-Twilio-Hackathon`, and permanent Twilio Voice (`/twiml`) & Messaging (`/mms`) webhooks on `<YOUR_TWILIO_HOTLINE>`.
- [x] **5.3 — Post-Launch Production Polish & Live-Call Bug Fixes (`a968dc1` → `74a04f6`):**
  - Added out-of-call `CLM-XXXX` owner-scoped MMS caption routing & mid-call plain-SMS (`NumMedia=0`) spoken nudge (`a968dc1`).
  - Fixed org-scoped **LangSmith** trace peek URLs via non-deprecated `GET /api/v1/sessions` and added live 6-step **Intake Sub-Stages row** (`9800099`).
  - Added `DELETE /api/photos/{photo_id}` & red Delete Photo button on the Dashboard (`0858524`).
  - Added pre-streaming durable state commits (`on_state_commit` / `_state_commit_var`) so mid-TTS barge-in cancellations never roll back `stage`/`intent`/`otp_sent` (`0c85077`).
  - Upgraded `DR-07` Call Telemetry with `claim_number`/`call_outcome` badges, `total_responses` (`completed + interrupted`), local Started time, claim-click sync, and **`Selected Call | All Calls (N)`** toggle (`914c921`).
  - Fixed Python 3.12 Docker `Any` annotation import in `app/main.py` and added an automated AST Python 3.12 compatibility guard test (`82b9610`).
  - Eliminated duplicate SMS OTPs by omitting `send_verification_otp` once `otp_sent=True` and adding a Python idempotency guard (`74a04f6`).
  - Added judge-only hotline protection (`CALLER_ACCESS_CODE` pre-answer DTMF gate, `BYPASS_ACCESS_CODE_PHONES`, `MAX_DAILY_CALLS`, `MAX_CALL_DURATION_SEC`, `PUBLIC_HIDE_DEMO_CREDENTIALS`, `CALLS_ENABLED` kill switch) and scrubbed all real hotline/PIN values from Git & docs (`b8a12f6`, `57ef777`).
  - Added read-only **Adjuster CTI Caller Screen-Pop** on Twilio `setup` (`lookup_caller_preview_by_phone` + Mem0 in parallel on `LiveCallSession.caller_preview`, keeping Elena's `call_state` strictly `GR-02` locked) (`f698db1`).
  - Verified live production end-to-end (Call #1 `CLM-1001`, Safety Escalation, Call #2 live `In Review` status + deductible/rental SQL Q&A + prompt-injection blocks) and **273/273 automated pytest tests passing**.
- [ ] **5.4 — Redeem `$25` Twilio Hackathon Promo Code (After Jan 5, 2027):** Upgrade off Twilio Trial so judges dialing cold never hear the Twilio trial banner.

---

## Step 6: Optional Polish, Demo Video & Devpost Submission
- [x] Created `2:45` high-impact recording script & checklist in [docs/DEMO-SCRIPT.md](./docs/DEMO-SCRIPT.md).
- [ ] *(Optional)* Create a free-tier Mem0 Cloud account (`app.mem0.ai`) and set `MEM0_API_KEY` on Railway (falls back cleanly to `/app/data/caller_memory.json` until then).
- [ ] *(Optional)* Run `.venv/bin/python -m evals.run_evals --mode live --upload-langsmith` to publish a live LangSmith experiment scorecard.
- [ ] Record ≤ 3-minute public YouTube demo video (live call in first 10–15 seconds), update README/Devpost video link, verify live judge phone number, and submit on Devpost before **Jan 25, 2027, 5:00 PM PT** (then freeze repo).
