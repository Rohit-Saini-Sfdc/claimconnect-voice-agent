# ClaimConnect AI — Devpost Demo Video Script (`2:45` Target · Hard Cap `< 3:00`)

> **Track:** Twilio Voice AI Hackathon — Track 1 (*The Voice AI Agent*)  
> **Target Runtime:** `2:40 – 2:50` (leaves a clean 10–20s buffer under the strict `3:00` YouTube limit)  
> **Core Rule:** Show the **live working phone call in the first 10 seconds** — no intro slides, no login screens, no dead air.

---

## 1. What Matters Most to Judges (Why This Demo Wins)

Judges watch dozens of "hello world" voice bots. To stand out immediately, this script hits **five high-impact proof points** in under 3 minutes:

1. **Live Phone Call in Second 5:** Real PSTN call to **`<YOUR_TWILIO_HOTLINE>`** over **Twilio Conversation Relay** with natural female voice (`en-US-Journey-O`) and live barge-in.
2. **Multi-Channel Twilio Mastery in One Call:** Combines **Voice (Conversation Relay)** + **Twilio Verify v2 (real 6-digit SMS OTP)** + **Inbound Twilio MMS (mid-call damage photo while staying on the phone)** + **Live SSE Adjuster Dashboard**.
3. **Code-Enforced Insurance Guardrails (`GR-01`–`GR-05`):** Proves this is a real deterministic **18-stage LangGraph** engine, not a fragile prompt — live safety triage, hard auth gate, grounded SQL/RAG deductible Q&A (`$500`), observable-only Vision (zero cost/fault guesses), and SHA-256 confirmation readback.
4. **The Two-Call "Live System" Loop:** Adjuster clicks **"Mark In Review"** on the Dashboard → Call #2 (15s later) hears returning-caller memory + live SQL status update immediately.
5. **Production Observability & Judge Self-Test:** Flashes exact Gemini `usage_metadata` KPI cards (`Selected Call | All Calls`, ~`$0.0003–$0.006`/call!), live 6-step **Intake Sub-Stages row**, clickable org-scoped **LangSmith** trace, **271+ automated tests + 19 guardrail evals**, and invites judges to dial the live hotline from Devpost Testing Instructions (zero signup — auto-provisions a sandbox policy live!).

---

## 2. Pre-Recording Setup Checklist (5 Minutes Before Recording)

- [ ] **Split Screen Layout (`1920×1080`):**
  - **Left 65%:** Live Adjuster Review Dashboard (https://claimconnect-voice-agent-production.up.railway.app/), zoomed cleanly (`100%`–`110%`), with **Call Telemetry & Cost** collapsed initially.
  - **Right 35%:** Mirrored iPhone/Android screen (QuickTime / scrcpy) showing the Phone Dialer + Messages app ready with `camry_rear_bumper_damage.jpg` in Recents! *(Alternatively, hold phone clearly on speakerphone with good mic audio and edit in a clean screen overlay of the SMS OTP & MMS photo.)*
- [ ] **Privacy Before Recording:** Set `PUBLIC_HIDE_DEMO_CREDENTIALS=true`, `CALLER_ACCESS_CODE=<4-digit judge code>`, and `BYPASS_ACCESS_CODE_PHONES=<your personal E.164 phone>` in Railway Variables so the Dashboard hides the hotline & PIN on camera AND your own phone skips the keypad gate cleanly during recording!
- [ ] **Clean Test State:** Reset test claims if desired so Call #1 creates a fresh `CLM-1001` cleanly. Keep **Do Not Disturb** on (except Messages from Twilio) so random notifications don't pop up.
- [ ] **Tab #2 Ready:** Keep LangSmith project `claimconnect-Twilio-Hackathon` open in a second browser tab (optional 5s flash at `2:20`).
- [ ] **Voice Energy:** Speak clearly, naturally, and briskly — avoid long pauses; let Elena finish key sentences, and show **one natural barge-in** during intake to highlight real-time Conversation Relay!

---

## 3. Second-by-Second Recording Script (`2:45` Total)

| Time | Scene / Screen Focus | Exact Narration / Live Call Dialogue | Why It Hits Judges |
| --- | --- | --- | --- |
| **0:00 – 0:12** | **Split screen:** Dashboard (left) + Phone dialing `<YOUR_TWILIO_HOTLINE>` (right) | *(Narration, 1 crisp sentence while ringing)*<br>**You (VO):** *"After a car accident, callers wait 25 minutes on hold — or fight rigid IVRs. Watch **ClaimConnect AI**, a real-time Twilio Voice FNOL agent with live MMS Vision and strict compliance guardrails."*<br>**Elena (Live Phone):** *"Hi, this is Elena with ClaimConnect AI. Are you calling to report a new accident, or check on an existing claim?"* | Live phone call answering within **10 seconds**. Instant problem + working product. |
| **0:12 – 0:32** | **Dashboard** live transcript + stepper moving `Safety -> Verify`; **Phone** receives real SMS OTP banner | **You (to Elena):** *"I just had a fender bender — I need to report a new accident."*<br>**Elena:** *"I'm so sorry to hear that. First, is anyone hurt or in immediate danger?"*<br>**You:** *"No, everyone is fine."*<br>*(Real 6-digit Twilio Verify SMS pops up on phone!)*<br>**Elena:** *"I'm glad everyone is okay. I just texted a verification code to your phone — could you read that back?"*<br>**You:** *(Read the 6-digit SMS code)* | Proves **`GR-01` Safety First**, **Twilio Verify v2** real SMS OTP, and **`GR-02` Hard Auth Gate** (zero data exposed before verify). |
| **0:32 – 1:15** | **Dashboard** flips badge `Unverified -> Verified`, shows auto-provisioned 2-vehicle policy; stepper moves `Vehicle -> Intake` | **Elena:** *"Thanks for verifying! Which vehicle on your policy was involved — your 2023 Honda Accord or 2021 Subaru Outback?"*<br>**You:** *"The 2023 Honda Accord."*<br>**Elena:** *"Got it. What day did the accident happen?"*<br>**You:** *"Today around 10 AM on Main Street — someone rear-ended me at a stop sign. Oh, and quick question: what's my collision deductible?"*<br>**Elena:** *"Your collision deductible on file is 500 dollars. Was another driver involved?"* *(or skips already-answered fields cleanly!)*<br>**You:** *"Yes, and my car is still drivable."* | Showcases **strict 1-question intake**, multi-fact extraction, AND **`GR-05` Grounded Policy Q&A** (`$500` from SQL mid-call, then seamless return to intake!). |
| **1:15 – 1:42** | **Phone** texts `camry_rear_bumper_damage.jpg` to `<YOUR_TWILIO_HOTLINE>` while STILL on the call; **Dashboard** attaches photo + observable findings live via SSE | **Elena:** *"Thanks for sharing those details. Would you like to text any damage photos to this number now, or skip photos for now?"*<br>**You:** *"Sending a photo right now."* *(Send MMS on phone)*<br>**Elena (in `<1s`):** *"Got your photo — give me just a moment to take a quick look."*<br>**Elena (live Vision):** *"I can see a dent and paint scuffs on the rear bumper. A licensed adjuster will handle any repair estimates or fault review. Here's your summary: 2023 Honda Accord, rear-end collision today at 10 AM on Main Street, drivable, 1 photo attached. Does everything sound right, and should I submit this claim?"* | **THE SHOWSTOPPER MOMENT!** Live mid-call Twilio MMS → `<1s` anti-dead-air filler → **observable-only Vision (`GR-03`)** → **SHA-256 summary readback (`GR-04`)**. |
| **1:42 – 2:00** | **Dashboard** pops `CLM-1001` into **Submitted** queue with photo + audit timeline; you click **"Mark In Review"**! | **You:** *"Yes, please submit it."*<br>**Elena:** *"Your claim C-L-M, one zero zero one is submitted for adjuster review. Is there anything else I can help you with today?"*<br>**You:** *"No, that's all, thank you."*<br>**Elena:** *"You're very welcome — take care and have a safe rest of your day."* *(Auto-hangs up cleanly!)*<br>**You (VO while clicking button):** *"Instantly, `CLM-1001` appears on the Live Adjuster Dashboard with the Vision damage tags and full compliance audit trail. Watch what happens when an adjuster clicks **Mark In Review**..."* | Proves **`GR-04` submission**, **clean auto-disconnect**, real-time **SSE Dashboard**, and **1-click adjuster workflow**. |
| **2:00 – 2:22** | **Phone** dials hotline for quick **Call #2**; **Dashboard** streams Call #2 live | **You (VO):** *"...and the customer calls back 15 seconds later."*<br>**Elena:** *"Hi, this is Elena with ClaimConnect AI..."*<br>**You:** *"I want to check the status of my existing claim."*<br>**Elena:** *(Verifies via SMS OTP / fallback PIN)* → *"Welcome back! Your claim C-L-M, one zero zero one is currently **In Review** with an adjuster. Is there anything else I can help with?"*<br>**You:** *"No, thanks!"* *(Clean hang-up)* | Proves **end-to-end persistence**, live SQL status reflection (`DR-05`), and **Mem0 returning-caller context**. |
| **2:22 – 2:45** | **Dashboard:** Expand **Call Telemetry & Cost** KPI cards (toggle **`Selected Call | All Calls`**) + click **`LangSmith ↗`** trace (5s flash) + end card with GitHub URL | **You (VO):** *"Under the hood, every turn runs through a deterministic 18-stage LangGraph state machine — not prompt-only guardrails — deployed live on Railway with PostgreSQL, model-agnostic Gemini voice and vision, exact token and cost telemetry — under a cent per full claim — full LangSmith tracing, and over 270 automated tests plus a 19-case guardrail eval suite. Judges can dial the live hotline in our Devpost Testing Instructions right now with zero signup — it auto-provisions a sandbox policy live. Thanks for watching!"* | Nails **Architecture**, **Observability/Cost**, **Testing rigor**, and **Frictionless Judge Testing**. |

---

## 4. High-Impact Recording & Editing Tips

- **Jump-Cut Waiting Only, Never Fake Anything:** Keep every spoken turn real; you may trim 2–3 seconds of ringing or typing the MMS text so pace stays crisp and under `2:45`.
- **Highlight Guardrails Visually (Subtle Captions):** Add tiny bottom-corner callout tags during editing when each guardrail triggers:
  - `GR-01 Safety First` (`0:18`)
  - `GR-02 Twilio Verify SMS OTP` (`0:25`)
  - `GR-05 Grounded SQL/RAG Policy Q&A` (`0:55`)
  - `GR-03 Live MMS Vision (No Cost / Fault Guesses)` (`1:22`)
  - `GR-04 SHA-256 Readback & Confirmation` (`1:35`)
  - `Live SSE Adjuster Loop + Mem0` (`1:55` & `2:12`)
- **Backup Safety-Escalation Clip (Optional 10s B-Roll):** If you end up at `2:30` after editing, splice a crisp 10-second picture-in-picture clip showing *"My passenger's neck hurts"* → instant `0ms` Layer-1 `GR-01` 9-1-1 halt + red `safety_escalation` callback row on the Dashboard!
- **Before Final Upload:** Double-check your screen recording never exposes `.env`, API keys, your personal phone number, your Twilio hotline number, or your `CALLER_ACCESS_CODE` / `DEMO_FALLBACK_PIN` (set `PUBLIC_HIDE_DEMO_CREDENTIALS=true` in Railway before recording, and blur the dialed number / Messages contact header on your phone screen!).
