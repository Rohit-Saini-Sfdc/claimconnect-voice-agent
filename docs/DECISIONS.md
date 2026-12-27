# Architecture & Product Decisions Log (ADRs)
## ClaimConnect Voice Agent

A living record of every major product, architecture, and infrastructure decision for **ClaimConnect Voice Agent**, including ownership, evaluated alternatives, rationale, and review checkpoints.

- **Repository:** https://github.com/Rohit-Saini-Sfdc/claimconnect-voice-agent
- **Related Docs:** [01-FRD.md](./01-FRD.md) · [02-SPECS.md](./02-SPECS.md) · [03-TECH-DESIGN.md](./03-TECH-DESIGN.md) · [FAQS.md](./FAQS.md)

---

## Summary Index

| ID | Decision | Chosen Option | Owner | Review Status |
| --- | --- | --- | --- | --- |
| `DEC-01` | Telephony & Voice Transport | Twilio Conversation Relay | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-02` | LLM & Vision Provider Strategy | Model-Agnostic Factory (Gemini default; OpenAI/Claude swap) | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-03` | Agent Orchestration & Guardrails | LangGraph + Deterministic Stage-Gated Tool Registry | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-04` | Structured Policy Checks vs. RAG vs. MCP | Postgres SQL for structured facts; `pgvector` RAG for clauses only; no MCP in V1 | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-05` | Cross-Call Caller Memory | Async Mem0 + Authoritative Postgres | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-06` | Caller Identity Auth & Cold-Call Judge UX | Hybrid Twilio Verify OTP + PIN Fallback + Auto-Provisioned 2-Vehicle Demo Policy | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-07` | US A2P 10DLC SMS Registration | Skip A2P in V1; Best-Effort SMS + Dashboard Receipt Fallback | Rohit Kumar Saini | Approved — Revisit Jan 5 |
| `DEC-08` | Mid-Call Photo Evidence | Inbound MMS to Same Twilio Number + Observable-Only Vision + Skip Path | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-09` | Compliance Guardrail Enforcement | 5 Deterministic Guardrails (`GR-01`–`GR-05`) + Confirmation Digest | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-10` | Cloud Hosting & Database | Railway (FastAPI + Managed Postgres/`pgvector` + Persistent Volume) | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-11` | Observability, Telemetry & Evals | LangSmith Tracing + 19 Evals + In-Dashboard Live Telemetry | Rohit Kumar Saini | Approved (2026-12-24) |
| `DEC-12` | V1 Scope Boundaries | Live Adjuster Dashboard (1-Click Status); Defer Warm Transfer, Multi-Party & 3rd-Party SaaS | Rohit Kumar Saini | Approved (2026-12-24) |

---

## Detailed Decision Records

### DEC-01: Telephony & Voice Transport
- **Decision:** Use **Twilio Conversation Relay** for real-time phone calls (plus Twilio Verify for OTP and Twilio Messaging for inbound MMS / best-effort SMS).
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Twilio Agent Connect (TAC) + GPT-Live-1* — Minimal code (~100 lines), hosted Twilio memory, but hides server/orchestration control behind OpenAI speech-to-speech.
  2. *Twilio Programmable Voice + Bidirectional Media Streams* — Low-level raw audio streaming; needed for native speech-to-speech models, adds codec/audio framing complexity.
  3. *Elastic SIP Trunking* — Overkill for a single-hotline Python FastAPI app.
- **Why:** Fastest, cleanest architecture for a **text-streaming LangGraph agent** with deterministic Python tool gating, built-in STT/TTS, native DTMF keypad events, and clean barge-in (`interrupt`) events — strong FDE portfolio signal.
- **Review:** Approved `2026-12-24`. Revisit only if Conversation Relay TTS/STT latency exceeds `NFR-01` (`≤ 1.5s` TTFT) during Milestone 1 live phone testing.

---

### DEC-02: LLM & Vision Provider Strategy
- **Decision:** Build a **model-agnostic factory** (`app/agent/llm_factory.py` & `app/agent/vision_service.py`) defaulting to **Google Gemini** — **`gemini-3.1-flash-lite`** (`thinking_level="minimal"`) for sub-second streaming voice turns, **`gemini-4-hydrogen`** (`thinking_budget=0`, with automatic 12s timeout fallback to `gemini-3.1-flash-lite`) for observable-only MMS vision, and **`gemini-embedding-001`** for policy RAG — with 1-env-var swap to **OpenAI** (`gpt-4.1` / `gpt-4.1-mini`) or **Anthropic** (`claude-sonnet-4-20250514`).
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Gemini 4 Live (`gemini-4-live`) + Twilio Media Streams* — Ultra-low speech-to-speech latency with native 8kHz telephony VAD and 2,000+ voices, but requires a custom Twilio μ-law ↔ PCM audio bridge and locks the voice channel to one vendor.
  2. *`gemini-4-hydrogen` for voice turns too* — Live TTFT benchmark measured `1,541ms` warm TTFT vs. `348ms` on `gemini-3.1-flash-lite`; splitting fast voice (`3.1-flash-lite`) and deep vision (`4-hydrogen`) delivers the best latency + accuracy trade-off.
  3. *OpenAI-only (`gpt-4.1` / `gpt-4o`)* — Strong tool reliability, higher API cost during heavy dev/eval runs.
  4. *Claude-only* — Great tone and safety adherence, higher cost and slightly higher TTFT for voice.
- **Why:** Delivers sub-second streaming TTFT (`~350–600ms`), strong structured tool calling, native multimodal vision, and sub-cent per-call cost (`~$0.0003–$0.006`/call), while keeping the codebase provider-agnostic via direct official SDK adapters.
- **Review:** Approved `2026-12-24`; benchmarked and confirmed live on Railway `2026-12-26`.

---

### DEC-03: Agent Orchestration & Tool Execution
- **Decision:** Use **LangGraph** (`StateGraph` + `AsyncPostgresSaver`) combined with a **stage-gated Python tool registry**.
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Single prompt + raw function calling loop* — Hard to audit, prone to skipping safety/auth steps.
  2. *CrewAI / AutoGen* — Multi-agent overhead adds voice latency without improving single-call compliance.
  3. *Pure hardcoded IVR / menu tree* — Robotic UX; explicitly penalized by Devpost judges.
- **Why:** LangGraph is the de facto production standard in enterprise FDE roles and interviews, supports Postgres checkpointing for dropped-call recovery (`J6`), and cleanly pairs deterministic guardrail routing with natural streaming responses.
- **Review:** Approved `2026-12-24`. Revisit during Milestone 2 integration tests.

---

### DEC-04: Structured Policy Verification vs. RAG vs. MCP
- **Decision:** Store authoritative policy metadata (start/end dates, status, coverages, dollar limits, deductibles, covered vehicles, driver roles) in **PostgreSQL SQL tables** for deterministic checks; use **`pgvector` RAG strictly for unstructured policy clause wording**; **omit MCP in V1**.
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Put all policy details into RAG documents only* — Unreliable for exact date comparisons, numeric limits, or vehicle coverage checks; risks hallucination.
  2. *Expose DB via MCP servers* — Adds network hops, latency, and deployment complexity with no user-facing benefit inside a single FastAPI service.
- **Why:** Relational SQL guarantees zero-hallucination verification of active dates, limits, and covered vehicles (`FR-15`, `FR-16`), while `pgvector` handles natural wording questions (`J5`). Direct Python tools keep latency minimal and tool gating strict.
- **Review:** Approved `2026-12-24`. Revisit MCP post-hackathon if connecting external enterprise SaaS systems.

---

### DEC-05: Cross-Call Caller Memory
- **Decision:** Use **Mem0** (async non-blocking read at `setup` with 1.5s timeout, async write post-call) for cross-call personalization, while keeping **PostgreSQL** as the sole source of truth for claim status, policy details, and auth state.
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Postgres-only custom memory table* — Fewer moving parts, less semantic personalization across free-form caller preferences.
  2. *Twilio Conversation Memory* — Managed convenience, but tightly coupled to Twilio Agent Connect rather than portable FDE stack.
- **Why:** Mem0 is a widely recognized default in FDE architectures; running reads with a strict timeout and writes post-call ensures Mem0 can never slow down or break a live phone call (`NFR-04`).
- **Review:** Approved `2026-12-24`. Revisit if Mem0 latency/quota causes friction in Milestone 3 (fallback to Postgres-only memory cleanly behind `memory_service.py`).

---

### DEC-06: Caller Identity Verification & Cold-Call Judge Experience
- **Decision:** Implement **Hybrid Verification** (Twilio Verify SMS OTP primary + env-configured verbal/DTMF fallback PIN via `DEMO_FALLBACK_PIN` or caller phone's last 4 digits) paired with **automatic 2-vehicle sandbox policy provisioning** for unrecognized caller phone numbers and a pre-answer `CALLER_ACCESS_CODE` keypad gate for judge-only hotline protection.
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Twilio Verify SMS OTP only* — Fails for landlines, VoIP judges, or Trial accounts calling unverified numbers.
  2. *Pre-seeded personas only (judge must read README policy #/DOB/ZIP)* — High friction during 2-minute judge testing.
  3. *Web pre-registration form before calling* — Extra step before dialing the hotline.
- **Why:** Guarantees zero dead ends for any Devpost judge dialing `<YOUR_TWILIO_HOTLINE>` cold, proves real Twilio Verify integration on upgraded accounts, and enables an instant Call #1 → Dashboard toggle → Call #2 memory loop.
- **Review:** Approved `2026-12-24`. Twilio Verify v2 real SMS OTP verified live on Railway `2026-12-26` (with single-OTP idempotency guard); full judge cold-call experience completes once Trial is upgraded after Jan 5.

---

### DEC-07: US A2P 10DLC Carrier Registration
- **Decision:** **Skip A2P 10DLC registration in V1.** Use Twilio Verify for OTPs, accept inbound MMS (no A2P needed), and treat outbound SMS claim receipts as **best-effort** with non-blocking fallback to the Live Adjuster Dashboard receipt.
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Register Sole Proprietor A2P 10DLC* — Blocked on Trial accounts, costs ~$21.50 in carrier/vetting fees (consuming nearly the entire $25 hackathon promo credit), and takes 3–5+ business days for approval.
  2. *Add SMTP/Resend Email receipts* — Extra signup/config and requires asking callers to spell their email aloud over the phone (poor voice UX).
- **Why:** Preserves hackathon credits and avoids carrier approval delays while keeping outbound SMS working on verified test phones for the demo video and failing gracefully for unregistered judge numbers.
- **Review:** Approved `2026-12-24`. Revisit after **Jan 5, 2027** promo credit arrival only if outbound SMS to arbitrary US numbers becomes critical.

---

### DEC-08: Mid-Call Photo Evidence & Vision Processing
- **Decision:** Accept **inbound MMS damage photos on the same Twilio phone number (`<YOUR_TWILIO_HOTLINE>`)** during an active call via `ActiveCallRegistry`, emit an instant anti-dead-air filler (`≤ 1s`), extract **observable-only damage JSON (`GR-03`)**, and support graceful photo skip (`photo_evidence = pending`).
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Mandatory photo required to submit claim* — Blocks callers on landlines or without photos handy.
  2. *Web-only photo upload link* — Breaks the phone-native "one call, one claim" UX.
- **Why:** Showcases Twilio's multimodal Voice + MMS superpower in one phone thread without ever dead-ending a caller who skips photos.
- **Review:** Approved `2026-12-24`. Test live MMS latency and image sizing in Milestone 3.

---

### DEC-09: Regulated Compliance Guardrails & Confirmation Gate
- **Decision:** Enforce 5 guardrails deterministically in Python code in strict precedence (`GR-01` Safety → `GR-02` Auth & Driver Role → `GR-03` No Fault/Cost → `GR-04` Verbal Read-Back + Single-Use Confirmation Digest → `GR-05` DB/RAG Grounding), logging every check to `guardrail_audit_events`.
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *System prompt instructions only* — Fragile under adversarial or interrupted voice calls; insufficient for enterprise FDE scrutiny.
- **Why:** Deterministic code enforcement + single-use SHA-256 summary digests + 19 automated LangSmith evals (`EVAL-01`–`EVAL-19`) prove production reliability.
- **Review:** Approved `2026-12-24`. Reviewed continuously via `evals/run_evals.py` in Milestone 4.

---

### DEC-10: Cloud Hosting & Infrastructure
- **Decision:** Deploy on **Railway** (FastAPI web service + Railway managed PostgreSQL with `pgvector` + persistent mounted volume for MMS photos).
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Render* — Free tier sleeps on inactivity, causing cold-start failures when judges dial in; separate storage setup.
  2. *Fly.io + Supabase/Neon* — Great global edge WebSockets, but splits app + DB across two platforms with extra CLI/networking setup.
  3. *AWS ECS / GCP Cloud Run* — Cloud Run has WebSocket timeout limits & IAM/VPC overhead; slower to ship in a 5-week hackathon.
- **Why:** Single dashboard, instant GitHub auto-deploy, always-on WebSockets, one-click managed Postgres (`pgvector`), persistent volume support, and low cost (~$5/month Hobby tier).
- **Review:** Approved `2026-12-24`. Deployed live at https://claimconnect-voice-agent-production.up.railway.app/ (`2026-12-26`) with Railway Managed Postgres + `/app/data` persistent volume and clean pgvector transaction fallback.

---

### DEC-11: Observability, Live Telemetry & Automated Evals
- **Decision:** Use **LangSmith** for full call tracing and automated guardrail evaluation runs (`EVAL-01`–`EVAL-19`), paired with an **in-dashboard collapsible Call Telemetry panel (`DR-07`)** showing TTFT latency, interruptions, tokens, tool counts, and estimated LLM cost.
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Structured console logs only* — Misses LangSmith eval dashboard signal expected in FDE interviews.
  2. *LangSmith only (no dashboard telemetry)* — Judges viewing the live web app wouldn't immediately see real-time latency and token/cost discipline.
- **Why:** Combines external enterprise tracing/evals (LangSmith) with immediate visual proof during live judge demos.
- **Review:** Approved `2026-12-24`. Live on Railway (`2026-12-26`) with exact provider `usage_metadata` tokens, `Selected Call | All Calls` dashboard rollup, and org-scoped LangSmith peek URLs resolved via non-deprecated `GET /api/v1/sessions`.

---

### DEC-12: V1 Scope Boundaries (What We Deliberately Deferred)
- **Decision:** Ship the **Live Adjuster Review Dashboard with 1-click status updates** (`Pending` → `In Review` / `Approved` / `Needs Info`) in V1; explicitly defer **live warm transfers, multi-party / 3rd-person conference calls, Google Calendar, and external CRM/ticketing connectors** to post-V1.
- **Owner:** Rohit Kumar Saini
- **Alternatives Considered:**
  1. *Add Google Calendar + Email + Linear + Multi-party calls in V1* — High OAuth/token fragility and scope creep before the Jan 25 deadline.
- **Why:** Keeps V1 laser-focused, rock-solid, and zero-flake for judge testing while still delivering a dramatic live two-way enterprise ops loop (Call #1 → Dashboard 1-click status toggle → Call #2 reflects update aloud).
- **Review:** Approved `2026-12-24`. Re-evaluate stretch integrations only after Milestone 4 passes all 19 evals and live phone QA.
