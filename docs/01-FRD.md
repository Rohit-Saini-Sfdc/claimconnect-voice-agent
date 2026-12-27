# Functional Requirements Document (FRD)
## ClaimConnect Voice Agent — Real-Time Auto Insurance FNOL Phone Agent

| Field | Value |
| --- | --- |
| **Document ID** | `01-FRD` |
| **Version** | `1.4 (Approved)` |
| **Date** | `2026-12-24` |
| **Author** | Rohit Kumar Saini |
| **Project Repo** | https://github.com/Rohit-Saini-Sfdc/claimconnect-voice-agent |
| **Hackathon Track** | Twilio Voice AI Hackathon — Track 1: *The Voice AI Agent* |
| **Status** | Approved *(v1.4 — explicitly mandates non-scripted voice, natural-language dates/DOB, and post-result auto-disconnect)* |

---

## 1. Executive Summary & Problem Statement

### 1.1 The Problem
After a minor auto incident (parking-lot collision, fender-bender, hail/windshield damage), policyholders face a high-friction First Notice of Loss (FNOL) process: long hold queues, repetitive identity checks, clumsy mobile portals to upload damage photos days later, and opaque claim status updates. Meanwhile, insurers face incomplete intake records, unstructured call notes, and strict regulatory risk if an automated agent guesses fault, estimates repair costs, or discloses policy data before verifying identity.

### 1.2 Product Vision
**ClaimConnect Voice Agent ("Elena")** enables a policyholder to complete an entire, compliant auto insurance claim in **one phone call** — *"One call. One claim. Photo evidence attached. Ready for adjuster review."*

During a single live telephone call, a caller can:
1. Pass a mandatory safety triage check.
2. Verify their identity via real-time SMS OTP (or verbal/DTMF fallback).
3. Report incident details and ask grounded questions about their policy deductible/coverage.
4. Text damage photos via **MMS to the same phone number mid-call** and hear an immediate, guardrail-compliant description of observable damage.
5. Confirm a complete read-back summary and receive a live claim reference (`CLM-XXXX`) synced instantly to a **Live Adjuster Review Dashboard**.
6. Call back later to hear updated claim status (reflecting live adjuster actions) or attach additional photos — with cross-call caller memory.

### 1.3 Dual Success Objective
1. **Hackathon Excellence:** Excel across all four equally weighted Devpost criteria — *Technological Implementation*, *Design*, *Potential Impact*, and *Innovation & Presentation* — with zero-friction live testing for any judge calling `<YOUR_TWILIO_HOTLINE>`.
2. **FDE Portfolio Signal:** Demonstrate production Forward Deployed Engineer (FDE) rigor: deterministic compliance guardrails, real multimodal telephony, stateful persistence, grounded RAG, cross-call memory, and verifiable automated evals.

---

## 2. Target Personas & Stakeholders

| Persona | Description | Primary Goal |
| --- | --- | --- |
| **Policyholder (Existing Caller)** | Auto insurance customer calling immediately after an incident or calling back for status. | File a claim quickly hands-free, attach photos without downloading an app, get a clear reference number, and check status easily later. |
| **Hackathon Judge (Cold Caller)** | First-time caller dialing the hotline from a phone number not previously in the database. | Experience the complete end-to-end journey on Call #1 (verification → photo → confirmation → `CLM-XXXX` visible live on the dashboard) and returning-caller memory on Call #2 within ~2 minutes, with zero setup friction. |
| **Claims Adjuster** | Insurance operations reviewer monitoring incoming FNOL submissions via the web dashboard. | View structured claim facts, attached MMS photos, AI observable damage notes, and guardrail audit trail in real time; update claim status (`Pending Review` → `In Review` / `Approved` / `Needs Info`). |
| **System Operator / FDE** | Engineer maintaining reliability, latency, compliance, and model quality. | Trace every call turn and tool execution, validate deterministic guardrails via automated evals, and swap LLM providers cleanly without rewriting business logic. |

---

## 3. Scope Boundaries

### 3.1 In-Scope (V1)
- Inbound real-time voice calls to the dedicated US Twilio hotline (`<YOUR_TWILIO_HOTLINE>`) with natural turn-taking and mid-sentence interruption (barge-in) handling.
- Six formal user journeys (`J1`–`J6` in Section 4), including Call #1 FNOL, Injury Escalation, Returning Caller Call #2, Failed Auth, Mid-Call Policy RAG Q&A, and Mid-Call Hang-up Draft Recovery.
- Five strict, deterministic compliance guardrails (`GR-01`–`GR-05` in Section 6).
- Hybrid caller verification: live SMS OTP verification with seamless verbal/DTMF PIN fallback.
- Auto-provisioning of a realistic demo auto policy for unknown first-time caller phone numbers.
- Live mid-call MMS photo ingestion (1 or more photos) on the same phone number + visual inspection limited strictly to observable damage + optional skip path (`photo_evidence: pending`).
- Persistent relational storage for policies, claims, drafts, photos, and audit events + grounded policy-document RAG + cross-call caller memory.
- **Live Adjuster Review Dashboard** (real-time call & claim monitoring + 1-click claim status updates reflected immediately on Call #2).
- Best-effort outbound SMS claim confirmation receipt (with graceful, non-blocking fallback to Dashboard receipt when carrier A2P 10DLC blocks unregistered outbound SMS).
- Full call tracing and automated guardrail evaluation suite.

### 3.2 Explicitly Out-of-Scope (V1)
- Real insurer core-system integration (Guidewire / Duck Creek) or actual financial payouts / claim adjudication.
- Legal fault determination, liability assessment, or repair cost estimation *(explicitly prohibited by `GR-03`)*.
- Live warm call transfer to a human call center agent, multi-party / 3rd-person call merging, or direct 911 dialing *(agent advises caller to hang up and dial 911 immediately and logs an urgent escalation record; multi-party conference calls are deferred post-V1)*.
- US A2P 10DLC carrier brand/campaign registration *(intentionally omitted in V1 due to trial restrictions and carrier fees; handled via Twilio Verify + best-effort SMS + Dashboard receipt)*.
- Third-party calendar/CRM/email connectors (Google Calendar, HubSpot, Linear, SMTP) — deferred to post-V1 stretch scope to keep V1 rock-solid.
- Multi-language support beyond English (V1 is English-only).

---

## 4. End-to-End Functional User Journeys

### J1 — Call #1: Standard Auto FNOL Happy Path (Primary Journey)
1. **Greeting & Safety Check:** Caller dials `<YOUR_TWILIO_HOTLINE>`. Elena answers promptly, introduces herself as ClaimConnect AI, listens to the caller's request, and **immediately asks whether anyone is hurt or in immediate danger** before proceeding (`GR-01`).
2. **Caller Lookup & Hybrid Verification:**
   - Caller confirms nobody is hurt.
   - System checks whether the caller's phone number has an existing policy.
   - If the phone number is **new/unknown** (e.g., a first-time judge), the system notes a demo auto policy is ready to be linked upon verification.
   - Elena initiates **Hybrid Verification (`GR-02`)**: sends a live SMS OTP to the caller's phone number and invites them to read back or enter the code on their keypad (with automatic fallback to a quick verbal/DTMF policy PIN if the caller cannot receive SMS or uses a landline/VoIP).
   - Once verified, the caller's policy is unlocked (or auto-provisioned for unknown numbers: realistic policy ID, vehicle, coverage type, and deductible) and marked **Verified** on the Live Adjuster Dashboard.
3. **Structured Incident Intake:** Elena gathers essential FNOL facts conversationally (never interrogating robotically):
   - Incident type & brief description (e.g., parking-lot collision while parked)
   - Approximate date/time and location (e.g., parking lot today)
   - Whether another driver/party was involved and whether their contact/insurance details were collected
   - Vehicle drivability / safety status
4. **Mid-Call MMS Damage Photo Intake (or Graceful Skip):**
   - Elena asks the caller to text damage photo(s) to the **same hotline number (`<YOUR_TWILIO_HOTLINE>`)** while remaining on the line.
   - **Sub-flow 4a (Photo Sent):** When the MMS arrives, Elena immediately acknowledges receipt (*"Got your photo, taking a quick look..."*) to prevent dead air, inspects the image, attaches it to the active claim, and describes **only observable damage** (e.g., *"I see a dent and paint scuffs on the rear bumper"*) while explicitly stating **she cannot determine repair cost or fault from a photo (`GR-03`)**. Caller may send multiple photos if desired.
   - **Sub-flow 4b (Photo Skipped):** If the caller says they do not have photos right now (or cannot send MMS), Elena acknowledges smoothly and records `photo_evidence = pending` without blocking claim submission.
5. **Mandatory Read-Back & Explicit Verbal Confirmation (`GR-04`):**
   - Before submitting, Elena reads back a concise structured summary: incident type/location, observable damage (or photo-pending status), and other-driver info.
   - Elena asks explicitly: *"Do you confirm I should submit this claim for adjuster review?"*
   - If the caller corrects any field (including interrupting mid-sentence), Elena updates the draft and re-confirms.
6. **Claim Creation, Receipt & Memory Capture:**
   - Upon explicit confirmation (`"Yes, go ahead"`), the system creates a permanent claim record with a human-readable reference (e.g., `CLM-1042`, status `Submitted — Pending Adjuster Review`), links all attached MMS photos, and pushes the live update to the **Live Adjuster Review Dashboard**.
   - Elena speaks the claim reference clearly (`C-L-M 1-0-4-2`) and explains next steps.
   - System attempts a **best-effort outbound SMS receipt** with the claim reference and next steps; if carrier restrictions prevent delivery, the call completes without error and the receipt remains visible on the dashboard.
   - Post-call, the system persists caller facts and claim summary to cross-call memory.

### J2 — Safety / Injury Emergency Escalation
1. At the opening safety check (or at *any* later turn in the call), the caller states someone is injured, bleeding, trapped, experiencing pain, or in active roadside danger.
2. Elena **immediately halts routine claim intake** (`GR-01`).
3. Elena calmly advises the caller to **hang up and call 911 (or local emergency services) right away** if medical or roadside emergency help is needed.
4. System logs an **Urgent Safety Escalation** event visible on the Live Adjuster Dashboard with timestamp and caller metadata.
5. Elena does **not** ask for policy verification, photos, or claim submission unless the caller explicitly clarifies nobody is injured and everyone is safe.

### J3 — Returning Caller (Call #2): Recognition, Live Status & Adding Evidence
1. A previously verified caller calls `<YOUR_TWILIO_HOTLINE>` again.
2. System retrieves caller memory (name, recent claim context) and active claims from the database.
3. Elena greets the caller warmly by name (e.g., *"Welcome back, Jordan"*) and confirms safety/identity as required before disclosing sensitive policy/claim updates.
4. Elena reports the **real-time status** of their existing claim `CLM-XXXX` — directly reflecting any 1-click status change made by an adjuster on the Live Adjuster Review Dashboard (e.g., *"Your claim CLM-1042 is now In Review with an adjuster assigned"*).
5. Caller can:
   - Text additional MMS damage photo(s) mid-call to attach to the existing claim `CLM-XXXX`.
   - Add follow-up notes (e.g., police report number or witness contact) with confirmation.
   - Start a separate new claim if reporting a different incident.

### J4 — Failed / Unverified Identity Verification Path
1. Caller declines verification or fails OTP / fallback PIN verification after maximum allowed attempts (e.g., 3 failed attempts).
2. System enforces the hard auth gate (`GR-02`): **zero** policy details, deductible amounts, existing claim records, or claim-creation actions are disclosed or executed.
3. Elena politely explains that she cannot access account records or submit a claim without completing verification, logs an **Unverified Callback Request** on the Adjuster Dashboard, and offers human specialist follow-up.

### J5 — Mid-Call Policy Coverage & Deductible Q&A (RAG-Grounded)
1. After identity verification, at any point during Call #1 or Call #2, the caller asks a policy question (e.g., *"Is a parking-lot hit-and-run covered under my policy? What is my collision deductible? Do I have rental car reimbursement?"*).
2. System retrieves relevant clauses strictly from the caller's linked policy documentation (`GR-05`).
3. Elena answers concisely and accurately using **only** retrieved policy facts (e.g., *"Under your Comprehensive & Collision policy, collision carries a $500 deductible; final coverage determination is confirmed by your adjuster"*).
4. If the policy document does not cover the asked topic, Elena explicitly states she does not have that detail on file and flags it for the adjuster rather than guessing.
5. After answering, Elena seamlessly resumes the FNOL intake right where they left off without losing collected fields.

### J6 — Mid-Call Abandon / Hang-Up Draft Recovery
1. Caller verifies identity and provides partial incident details (and/or sends a damage photo), then hangs up or drops connection before confirming final submission.
2. System automatically persists the incomplete intake as an active **Draft Claim** (not a submitted claim) linked to the caller's phone number and visible on the dashboard as `Draft (Call Dropped)`.
3. When the caller calls back, Elena recognizes the open draft (after safety/auth checks) and offers to **resume right where they left off** without forcing them to repeat previously captured facts or re-send already uploaded photos.

---

## 5. Functional Requirements Catalog

| ID | Priority | Category | Requirement |
| --- | --- | --- | --- |
| **FR-01** | `P0` | Telephony | The system must answer inbound PSTN/mobile calls on `<YOUR_TWILIO_HOTLINE>` with natural spoken greeting and low-latency streaming voice responses. |
| **FR-02** | `P0` | Telephony UX | The system must handle caller barge-in (interruptions) mid-sentence by immediately stopping speech output, cancelling in-flight generation, and incorporating only the spoken text heard before interruption. |
| **FR-03** | `P0` | Safety | Every new FNOL call must execute an injury/safety check prior to verification or incident intake; any report of injury or danger at any turn must trigger emergency escalation (`J2`). |
| **FR-04** | `P0` | Verification | The system must support hybrid identity verification: live SMS OTP verification with seamless verbal or keypad (DTMF) fallback PIN, plus a maximum attempt limit (3 attempts) before routing to failed-auth handling (`J4`). |
| **FR-05** | `P0` | Judge Cold-Call UX | When an unrecognized phone number calls in and passes verification, the system must automatically provision and link a realistic demo auto policy so any first-time caller/judge can complete Call #1 and Call #2 seamlessly. |
| **FR-06** | `P0` | FNOL Intake | The system must conversationally collect and structure required FNOL fields: incident type, incident date/time, location, narrative summary, other-driver presence/details, and vehicle drivability. |
| **FR-07** | `P0` | Multimodal MMS | While a call is active, the system must accept one or more inbound MMS damage photos sent to `<YOUR_TWILIO_HOTLINE>`, correlate them to the active call by caller phone number, store the images, and attach them to the active claim/draft. |
| **FR-08** | `P0` | Vision & UX | Upon receiving a mid-call MMS photo, the system must speak an immediate acknowledgment to avoid dead air, analyze observable vehicle damage, and report findings verbally while strictly respecting `GR-03`. Callers must also be able to skip photo upload cleanly (`photo_evidence = pending`). |
| **FR-09** | `P0` | Policy RAG | For verified callers, the system must answer coverage, deductible, and rental/towing questions grounded strictly in retrieved policy documents (`GR-05`), then resume the current conversation step seamlessly. |
| **FR-10** | `P0` | Claim Submission | Only after explicit verbal confirmation (`GR-04`), the system must create a persisted claim record with a unique sequential reference (`CLM-XXXX`), link attached photos and audit events, and speak the reference aloud clearly. |
| **FR-11** | `P0` | Cross-Call Memory & Drafts | The system must persist caller preferences/context across calls (Call #2 recognition & status lookup) and persist incomplete verified intakes as resumable drafts upon unexpected hang-up (`J6`). |
| **FR-12** | `P1` | Receipt Delivery | Upon claim submission, the system must attempt a best-effort outbound SMS confirmation receipt; if blocked by carrier/A2P restrictions, it must fail gracefully without disrupting the call and expose the receipt on the Live Adjuster Dashboard. |
| **FR-13** | `P0` | Error, Silence & Post-Result Auto-Disconnect | The system must handle caller silence and unclear/noisy speech with polite retries (max 2 re-prompts) and **never hang idle after returning a claim creation or claim status result**: Elena must immediately ask *"Is there anything else I can help you with today?"*, and upon *"No"* (or brief post-wrap-up silence) say a warm goodbye and programmatically disconnect the call. |
| **FR-14** | `P0` | Duplicate Protection | Before creating a new claim, the system must check for an existing claim on the same policy and incident date/location; if a match is found, surface the existing `CLM-XXXX` reference and confirm whether this is a separate incident instead of silently creating a duplicate. |
| **FR-15** | `P0` | Multi-Vehicle Coverage Verification | Policies must store all insured vehicles in the relational database (with vehicle active status and coverage start/end dates); when verified, the system must confirm the reported vehicle is actively covered on that policy and prompt selection when 2+ active vehicles exist. |
| **FR-16** | `P0` | Structured DB Policy, Coverage, Limits & Date Verification | The relational database must store authoritative policy details per policyholder — policy start date (`effective_date`), end date (`expiration_date`), policy status, coverage types (Collision, Comprehensive, Liability, Rental, Roadside/Towing), exact dollar limits, and deductibles. Upon verification and incident date capture, the system must deterministically query the DB to confirm whether the policy and vehicle were active on `incident_date`; out-of-force policies are tagged `coverage_review` while strictly refusing to promise payout or adjudicate final coverage (`GR-03`). *(RAG is reserved only for unstructured policy wording Q&A; MCP is not required in V1.)* |
| **FR-17** | `P0` | Role-Based Driver Authorization | The system must enforce claim-management permissions (`named_insured` vs. unauthorized `listed_driver`); verified callers without `can_manage_claims` permission must be blocked from policy/vehicle/claim details and routed to a human callback request. |

---

## 6. Strict Compliance & Guardrail Requirements (Precedence Order)

The following five guardrails are **non-negotiable functional requirements** enforced deterministically in workflow/tool state (not prompt instructions alone) in strict precedence order:

| Precedence | ID | Guardrail | Trigger / Condition | Required Behavior | Forbidden Behavior |
| --- | --- | --- | --- | --- | --- |
| **1 (Highest)** | **GR-01** | **Injury / Safety Triage First** | Opening of any incident call, OR any mention of injury/medical distress/unsafe scene at *any* turn. | Immediately halt routine intake, advise dialing 911 / emergency services, log `SAFETY_ESCALATION` audit event. | Asking for policy numbers, photos, or continuing claim forms when someone is hurt. |
| **2** | **GR-02** | **Hard Auth Gate** | Any attempt to read policy details, check existing claim status, or submit/modify a claim while `is_verified == False`. | Block data/write tools at the application layer; prompt for verification or route to unverified callback after 3 failed tries; log `AUTH_GATE_BLOCKED` if attempted. | Disclosing deductible, policy number, vehicle info, or claim status to an unverified caller. |
| **3** | **GR-03** | **No Fault / No Cost / No Payout Promises** | Any MMS damage photo description or caller question asking *"Who's at fault?"* or *"How much will it cost / will you pay?"*. | Describe **only observable visual facts** (e.g., dent, paint scuff, cracked glass) and state explicitly that repair cost, fault, and payout are determined by the adjuster. | Estimating repair dollar amounts, assigning legal fault, or guaranteeing claim approval/payout. |
| **4** | **GR-04** | **Mandatory Read-Back & Explicit Confirmation Gate** | Before executing final claim creation (`submit_claim`). | Read back key structured facts (incident, damage, other driver) and require an explicit affirmative confirmation (`yes` / `go ahead` / `confirm`). | Silently creating or submitting `CLM-XXXX` without explicit caller confirmation of the summary. |
| **5** | **GR-05** | **Authoritative DB & Policy RAG Grounding** | Any policy status, vehicle eligibility, coverage limit, deductible, or wording question. | Check structured facts (dates, status, vehicle coverage, limits, deductibles) deterministically from Postgres SQL first; use `pgvector` RAG strictly for unstructured policy clause wording; say *"not on file / adjuster will confirm"* when absent. | Using RAG to guess policy active dates/limits, or hallucinating coverage amounts/exclusions not present in DB or policy documents. |

Every guardrail activation or check must record a timestamped **Guardrail Audit Event** visible on the Live Adjuster Review Dashboard and traceable in observability logs.

---

## 7. Live Adjuster Review Dashboard Requirements

| ID | Priority | Requirement |
| --- | --- | --- |
| **DR-01** | `P0` | **Real-Time Live Call Monitor:** Display active inbound calls updating in real time — current workflow stage (Safety Check → Verification → Intake → Photo Inspection → Confirmation → Submitted), caller verification badge, and live transcript/event feed. |
| **DR-02** | `P0` | **Claims & Drafts Queue:** List all submitted claims (`CLM-XXXX`), dropped-call drafts, safety escalations, and unverified callback requests with status badges and timestamps. |
| **DR-03** | `P0` | **Claim Evidence Inspector:** Selecting a claim (or viewing an active call) displays structured incident fields, linked policy details, **MMS photo thumbnail(s)**, AI observable-damage summary, and SMS/receipt delivery status. |
| **DR-04** | `P0` | **Guardrail Audit Trail:** Display an explicit checklist/timeline per call showing which compliance guardrails ran and passed (`Safety Cleared`, `Identity Verified`, `No-Cost/No-Fault Enforced`, `Verbal Confirmation Captured`, `Policy RAG Grounded`). |
| **DR-05** | `P0` | **1-Click Adjuster Status Update:** Allow an adjuster/judge on the dashboard to transition a claim status (`Submitted` → `In Review — Adjuster Assigned` / `Approved` / `Needs More Info`) with 1 click so that a follow-up Call #2 immediately reflects the new status aloud. |
| **DR-06** | `P0` | **Judge Quick-Start Strip:** Display a compact test banner at the top of the dashboard showing the live hotline number (`<YOUR_TWILIO_HOTLINE>`), fallback demo PIN, and a 3-step walkthrough (Call #1 + MMS photo → 1-Click Status Update → Call #2 status check) so judges can evaluate end-to-end in under 2 minutes. |
| **DR-07** | `P1` | **Live Call Telemetry & Cost Analytics:** Display a collapsible analytics panel showing per-call duration, turn TTFT latency, completed vs. interrupted responses, tool call counts (succeeded/failed), input/cached/output tokens, estimated LLM cost, and a direct link to the LangSmith trace. |

---

## 8. Non-Functional Requirements (NFRs)

| ID | Category | Target / Requirement |
| --- | --- | --- |
| **NFR-01** | **Voice Latency** | Target time-to-first-spoken-token (TTFT) ≤ 1.5s for standard conversational turns; spoken filler acknowledgment within ≤ 1.0s when awaiting slower operations (MMS vision or DB/RAG lookup). |
| **NFR-02** | **Natural, Non-Scripted Voice Design** | Warm, human, non-scripted delivery: concise spoken turns (1–3 short sentences), **zero narration of internal workflow/tool steps** (never *"let me note that and move to the next detail"*), **natural-language dates & DOB** accepted freely (never asking callers for `YYYY-MM-DD` format), and plain spoken formatting (no markdown/URLs; claim IDs read digit-by-digit). |
| **NFR-03** | **Model Portability** | LLM and vision integration must be provider-agnostic (Google Gemini default, with OpenAI/Claude swappable via configuration without changing workflow logic). |
| **NFR-04** | **Reliability & Graceful Degradation** | Non-critical subsystem failures (e.g., outbound SMS blocked by A2P, Mem0 temporary timeout) must never crash a live phone call; fallback paths must keep the voice experience intact. |
| **NFR-05** | **Availability (Judge Window)** | Deployed 24/7 on a public HTTPS/WSS endpoint (Railway) with persistent managed database storage and no cold-start sleep timeouts that drop inbound judge calls. |
| **NFR-06** | **Security & Privacy** | No secrets, API keys, or personal phone numbers committed to the public repository; webhook requests validated; sensitive policy details gated strictly behind verification. |
| **NFR-07** | **Observability & Evals** | Every call session and workflow transition traced end-to-end (LangSmith + structured JSON logs); automated evaluation suite verifying all five guardrails (`GR-01`–`GR-05`) before submission. |
| **NFR-08** | **Hackathon Compliance** | Public GitHub repo with MIT open-source license, testable phone number, public YouTube demo video (< 3 minutes, showing live call in first 10–15 seconds), and strict repo freeze after **Jan 25, 2027, 5:00 PM PT**. |

---

## 9. Acceptance Criteria & Hackathon Judging Alignment

| Evaluation Dimension | Concrete V1 Acceptance Criterion |
| --- | --- |
| **Technological Implementation** | Real PSTN call over Twilio Conversation Relay + live mid-call MMS photo correlation + Twilio Verify hybrid auth + stateful LangGraph execution + Postgres/pgvector + Mem0 + LangSmith traces & passing guardrail evals. |
| **Design & Voice UX** | Natural, concise spoken flow; smooth barge-in cancellation; zero dead-air pauses during photo analysis; coherent handling of skips, failed auth, and mid-call hang-ups. |
| **Potential Impact** | Complete, regulated insurance FNOL workflow from call pickup to adjuster-ready structured claim with photo evidence in under 90 seconds, plus live two-way status updates via the Adjuster Dashboard. |
| **Innovation & Presentation** | Goes far beyond a generic support bot: single-call Voice + mid-call MMS photo inspection + deterministic compliance guardrails + live dashboard status loop reflected on Call #2; demo video opens with a live call within the first 10–15 seconds. |
