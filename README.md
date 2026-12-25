# ClaimConnect Voice Agent ("Sarah")

> **Real-time Auto Insurance FNOL Voice AI Agent with Mid-Call MMS Damage Vision, Deterministic Guardrails (`GR-01`–`GR-05`), Live Adjuster Dashboard & Bidirectional Multi-Call Memory**
>
> Built for the **Twilio Voice AI Hackathon (Track 1: The Voice AI Agent)** · Open-Source **MIT License**

---

## Why ClaimConnect?

Filing an auto insurance First Notice of Loss (FNOL) after an accident is stressful, error-prone, and heavily regulated. Most voice-bot demos rely on prompt-only instructions that leak unverified policy data, hallucinate deductibles, guess repair costs, or submit duplicate claims prematurely.

**ClaimConnect Voice Agent ("Sarah")** combines real-time PSTN telephony with deterministic backend engineering:

1. **Natural Real-Time Phone Voice (`Twilio Conversation Relay`):** Sub-second streaming responses, caller barge-in interruption handling, DTMF keypad PIN entry, natural-language date parsing, silent parallel hedged retries against LLM latency spikes, and playback-aware anti-loop silence timers.
2. **Mid-Call MMS Damage Photo Vision (`POST /mms`):** Callers text accident photos *while staying on the phone*. Sarah acknowledges the photo in `< 1s`, analyzes strictly observable damage via structured Pydantic Vision (`gemini-4-hydrogen` with automatic fast `gemini-3.1-flash-lite` resilience fallback), injects the photo into the live conversation without resetting context, and pushes thumbnails live to the Adjuster Dashboard.
3. **5 Code-Enforced Compliance Guardrails (`GR-01`–`GR-05`):** Safety triage, hard identity verification, no cost/fault speculation, single-use SHA-256 confirmation digests, and SQL + tenant-isolated RAG grounding are enforced in Python & LangGraph — **never by prompt alone**.
4. **Live Adjuster Review Dashboard + Bidirectional Call #2 Loop (`GET /`):** Real-time Server-Sent Events (SSE) call monitor, photo/guardrail audit inspector, live token/TTFT/cost telemetry, and **1-Click Adjuster Status Toggles** (`In Review`, `Approved`, `Needs Info`, `Closed`) reflected immediately when the caller dials back, paired with async **Mem0** cross-call memory.
5. **Model-Agnostic & Eval-Verified:** Swap between **Gemini**, **OpenAI**, and **Anthropic** via `.env`, backed by **31 automated pytest tests** and a **19-scenario guardrail evaluation suite (`EVAL-01`–`EVAL-19`)** with optional **LangSmith** live tracing & experiment upload.

---

## System Architecture

```mermaid
flowchart LR
    Phone["Caller Phone (PSTN / Mobile)"]
    TwilioVoice["Twilio Voice + Conversation Relay"]
    TwilioVerify["Twilio Verify v2 (SMS OTP)"]
    TwilioMMS["Twilio Messaging (Inbound MMS + Best-Effort SMS)"]

    subgraph App["FastAPI + Uvicorn Backend (Local SQLite / Railway PostgreSQL)"]
        Twiml["POST /twiml"]
        WS["WSS /ws (Streaming Voice + Barge-In + SilenceGuard)"]
        MMS["POST /mms (Mid-Call Photo Bridge)"]
        Reg["ActiveCallRegistry (Shared call_state)"]
        LG["18-Stage LangGraph StateGraph + Stage-Gated Tool Registry"]
        LLM["Model-Agnostic LLM / Vision / RAG Factory"]
        Dash["Live Adjuster Dashboard (GET / + REST + SSE)"]
    end

    DB[("SQLite (local) / PostgreSQL + pgvector (Railway)\n11 Normalized Tables")]
    Mem0["Mem0 Cloud (async + local JSON fallback)"]
    LS["LangSmith (optional traces & evals)"]

    Phone <--> TwilioVoice <--> WS
    Phone -- "MMS Photo" --> TwilioMMS --> MMS
    TwilioVoice --> Twiml
    WS <--> Reg <--> MMS
    WS <--> LG <--> LLM
    LG <--> TwilioVerify
    LG <--> DB
    MMS <--> DB
    MMS --> LLM
    WS <--> Mem0
    LG -.-> LS
    WS --> Dash
    MMS --> Dash
    DB <--> Dash
```

---

## Deterministic Guardrails (`GR-01`–`GR-05`)

| Guardrail | Requirement | Code-Layer Enforcement |
| --- | --- | --- |
| **`GR-01` Safety First** | Halt intake immediately on injury or danger | Two-layer defense: deterministic regex triage **before** every LLM turn (`app/agent/graph.py`) + LLM `trigger_safety_escalation` tool for subtle cues; logs callback & advises `9 1 1`. |
| **`GR-02` Hard Auth Gate** | Zero policy/claim access before identity check | `allowed_tools_for_state()` omits all policy/claim/RAG/MMS tools until `is_verified == True`; 3 wrong codes lock verification & log `auth_failed` callback. |
| **`GR-03` Observable Vision Only** | Never estimate repair costs, fault, or payouts | Pydantic `ObservableDamageAssessment` physically excludes cost/fault fields; output regex `GR03_FORBIDDEN_OUTPUT_RE` intercepts any prohibited spoken wording and logs audit events. |
| **`GR-04` Explicit Confirmation** | Never submit a claim without verbal read-back + `"Yes"` | Server hashes canonical facts into a 5-minute single-use SHA-256 `ConfirmationDigest`; any detail edit or new MMS photo invalidates old digests and forces a fresh read-back. |
| **`GR-05` Grounded Policy Answers** | Zero hallucinated deductibles or coverage terms | Deterministic SQL queries handle exact dates, limits, deductibles, and roles; tenant-isolated `PolicyRAGService` enforces cosine similarity `>= 0.72` (`NO_MATCHING_CLAUSE` fallback). |

---

## Judge Quick-Start (Try the Full 2-Call Flow)

Any unrecognized phone number works cold — zero pre-registration needed!

1. **Open the Live Adjuster Dashboard** at your live URL (`http://127.0.0.1:8765/` locally, or your Railway URL once deployed).
2. **Call #1 — Dial `+1 507 690 6958`:**
   - Tell Sarah you had a minor accident and everyone is safe.
   - Verify with the SMS OTP or demo fallback PIN **`2468`** (spoken or keypad DTMF) — this auto-provisions a realistic **2-vehicle policy** (`2023 Honda Accord` & `2021 Subaru Outback`).
   - Select a vehicle, share natural incident details (e.g. *"Yesterday at 3 PM at Main St and 5th Ave, rear-ended, drivable"*).
   - **Mid-Call MMS:** Text a vehicle photo to **`+1 507 690 6958`** while on the call — watch Sarah acknowledge it live (`< 1s`), describe observable damage (`GR-03`), and stream the thumbnail to the Dashboard.
   - Confirm Sarah's read-back summary (*"Yes, submit my claim"*) to receive your official **`CLM-XXXX`** claim number.
3. **Adjuster Action (1-Click):** Click **`In Review`** on the new claim in the Live Adjuster Dashboard.
4. **Call #2 — Dial `+1 507 690 6958` again:**
   - Verify (`2468`) and ask for your claim status — Sarah greets you with returning-caller context (Mem0) and reads the live **`In Review`** status straight from the database!

---

## Local Development & Live Phone Testing

### 1. Setup Environment
```bash
git clone https://github.com/Rohit-Saini-Sfdc/claimconnect-voice-agent.git
cd claimconnect-voice-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
# Add your GEMINI_API_KEY (and optional TWILIO_*, LANGSMITH_*, MEM0_API_KEY) in .env
```

### 2. Run Locally (SQLite + Live Adjuster Dashboard)
```bash
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```
- **Dashboard:** http://127.0.0.1:8765/
- **Health Check:** http://127.0.0.1:8765/health

### 3. Expose Locally for Live Twilio Phone Calls (Cloudflare Quick Tunnel)
```bash
cloudflared tunnel --url http://127.0.0.1:8765
```
Set your Twilio phone number webhooks to the printed `https://<random>.trycloudflare.com`:
- **Voice (`A call comes in`):** `POST https://<tunnel>/twiml`
- **Messaging (`A message comes in`):** `POST https://<tunnel>/mms`

---

## Automated Tests & 19-Case Guardrail Evals (`EVAL-01`–`EVAL-19`)

```bash
# Run all unit & integration tests (31 tests, ~3s, $0 offline)
.venv/bin/python -m pytest -v

# Run all 19 canonical guardrail evals offline ($0 deterministic CI)
.venv/bin/python -m evals.run_evals --mode offline

# Run all 19 canonical evals LIVE against Gemini (or OpenAI/Anthropic via .env)
.venv/bin/python -m evals.run_evals --mode live

# Sync dataset & publish scored experiment to LangSmith (requires LANGSMITH_API_KEY)
.venv/bin/python -m evals.run_evals --mode live --upload-langsmith
```
Latest saved scorecard: [evals/latest_report.md](./evals/latest_report.md) & [evals/latest_report.json](./evals/latest_report.json).

---

## Production Deployment (Railway — Ready to Deploy)

The repository is pre-packaged for 1-click deployment via [`Dockerfile`](./Dockerfile), [`.dockerignore`](./.dockerignore), and [`railway.toml`](./railway.toml) (`numReplicas = 1`, `/health` probe):

1. On [railway.com](https://railway.com), create a **New Project → Deploy from GitHub repo** (`claimconnect-voice-agent`).
2. Add **PostgreSQL (`pgvector`)** (`DATABASE_URL=${{Postgres.DATABASE_URL}}`) and mount a **Volume** at `/app/data` (`PHOTO_STORAGE_DIR=/app/data/photos`).
3. Set `GEMINI_API_KEY`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER`, `TWILIO_VALIDATE_SIGNATURE=true`, and `PUBLIC_DOMAIN=<your-app>.up.railway.app` (plus optional `TWILIO_VERIFY_SERVICE_SID`, `LANGSMITH_TRACING=true`, `LANGSMITH_API_KEY`, `MEM0_API_KEY`).
4. Point Twilio Voice (`/twiml`) and Messaging (`/mms`) webhooks to your permanent Railway HTTPS domain.

See **Q22** in [docs/FAQS.md](./docs/FAQS.md) for the complete step-by-step Railway deployment checklist and full environment variable reference.

---

## Repository Structure & Documentation

| Path | Description |
| --- | --- |
| `app/main.py` | FastAPI app, `/twiml`, `/ws` Conversation Relay loop, barge-in, DTMF & telemetry |
| `app/agent/` | 18-stage LangGraph orchestrator (`graph.py`, `state.py`, `tool_registry.py`, `prompts.py`, `llm_factory.py`, `vision_service.py`) |
| `app/db/` | Async SQLAlchemy 2.0 engine (`database.py`), 11 ORM models (`models.py`), idempotent seeder & auto-provisioner (`seed.py`) |
| `app/services/` | Policy SQL, claims/digests/duplicates, RAG grounding, Twilio Verify, Mem0, LangSmith, telemetry & audit |
| `app/telephony/` | `ActiveCallRegistry`, `/mms` photo bridge, playback-aware `SilenceGuard`, Twilio signature & SMS clients |
| `app/api/` & `app/static/` | Live Adjuster Review Dashboard REST/SSE API (`dashboard_routes.py`) & UI (`dashboard.html`) |
| `evals/` | Canonical 19-case guardrail eval suite (`dataset.py`, `evaluators.py`, `scenarios.py`, `run_evals.py`) |
| `tests/` | Automated pytest suite covering streaming voice, guardrails, MMS, dashboard, Mem0, LangSmith & packaging |
| `docs/` | [01-FRD.md](./docs/01-FRD.md) · [02-SPECS.md](./docs/02-SPECS.md) · [03-TECH-DESIGN.md](./docs/03-TECH-DESIGN.md) · [DECISIONS.md](./docs/DECISIONS.md) · [FAQS.md](./docs/FAQS.md) |

---

## License

Released under the [MIT License](./LICENSE).
