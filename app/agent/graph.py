"""Deterministic 4-Node LangGraph Workflow Orchestrator (`GR-01`–`GR-05`).

Purpose:
    Executes every spoken caller turn through a deterministic LangGraph `StateGraph`
    (`guardrail_router` -> `agent_node` <-> `tool_gate` -> `finalize_node`). Enforces
    safety triage, hard verification gates, anti-repeat tool limits, silent parallel
    hedged LLM retries (beating tail latency spikes), and forbidden-output filtering.

Entry Point(s):
    - `ClaimWorkflowOrchestrator.run_turn(state, user_text, on_token=...)`: Main
      per-turn entry point called from `/ws` in `app/main.py`.
    - `ClaimWorkflowOrchestrator.persist_dropped_draft_if_needed(state)`: Saves an
      incomplete intake as a resumable `draft` claim on mid-call hang-up (`J6`).

Important Classes & Functions:
    - `detect_emergency_signal()` / `classify_initial_intent()`: Zero-latency Python
      safety (`GR-01` Layer 1) and intent classifiers run before any LLM call.
    - `_stage_directive_for(state)`: Translates current `ClaimStage` + DB state into
      concise internal instructions for Sarah.
    - `ClaimWorkflowOrchestrator`:
      - `_guardrail_router()`: Deterministic pre-turn rule checks & stage routing.
      - `_agent_node()` / `_run_hedged_turn()`: Streams LLM text/tool calls with 2.5s
        silent hedged retry and `ContextVar` token forwarding to `/ws`.
      - `_tool_gate()`: Executes stage-gated tools via `StageGatedToolRegistry`.
      - `_finalize_node()`: Enforces `GR-03` forbidden cost/fault regex guard and
        sanitizes `[[END_CALL]]` markers before updating conversation history.

Used By:
    - `app/main.py` (`conversation_relay_ws`) and `tests/test_milestone2_workflow.py`.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
import logging
import re
import time
from typing import Any
import uuid

from langgraph.graph import END, START, StateGraph

from app.agent.llm_factory import ToolSpec, TurnEvent, VoiceLLMClient
from app.agent.prompts import END_CALL_MARKER, build_stage_system_prompt
from app.agent.state import ClaimAgentState, ClaimStage, missing_incident_fields
from app.agent.tool_registry import StageGatedToolRegistry, allowed_tools_for_state
from app.config import Settings
from app.db.database import Database
from app.services.audit_service import create_callback_request, log_guardrail_event
from app.services.claim_service import find_open_draft, upsert_draft_claim
from app.services.langsmith_service import build_langsmith_run_config
from app.services.policy_service import load_or_provision_caller_policy

logger = logging.getLogger("claimconnect.graph")

_token_callback_var: ContextVar[Callable[[str], Awaitable[None]] | None] = ContextVar(
    "claimconnect_token_cb", default=None
)
_state_commit_var: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar(
    "claimconnect_state_commit", default=None
)

_DURABLE_STATE_KEYS: frozenset[str] = frozenset(
    {
        "stage",
        "previous_stage",
        "intent",
        "safety_status",
        "is_verified",
        "verification_method",
        "verification_attempts",
        "otp_sent",
        "policy_id",
        "policy_number",
        "policy_status",
        "policy_effective_date",
        "policy_expiration_date",
        "holder_name",
        "participant_role",
        "can_manage_claims",
        "available_vehicles",
        "selected_vehicle_id",
        "selected_vehicle_name",
        "policy_in_force",
        "policy_in_force_note",
        "draft_claim_id",
        "has_pending_draft",
        "draft_summary_hint",
        "incident_type",
        "incident_date",
        "incident_time",
        "location",
        "description",
        "other_driver_involved",
        "other_driver_info_collected",
        "vehicle_drivable",
        "photo_evidence_status",
        "photo_decision_made",
        "duplicate_checked",
        "potential_duplicates",
        "duplicate_confirmed_separate",
        "confirmation_digest",
        "summary_text",
        "summary_read_back",
        "submitted_claim_id",
        "submitted_claim_number",
        "submitted_claim_status",
        "tools_called",
        "last_tool_results",
    }
)


def _commit_durable_updates(updates: dict[str, Any]) -> None:
    """Push committed stage/tool mutations to live call state before streaming so barge-in never rolls them back."""
    cb = _state_commit_var.get()
    if cb is None or not updates:
        return
    durable = {k: v for k, v in updates.items() if k in _DURABLE_STATE_KEYS}
    if durable:
        cb(durable)

MAX_TOOL_ROUNDS_PER_TURN = 3

# GR-01 deterministic safety/emergency signals (context-aware to prevent false positives on car parts & landmarks)
INJURY_POSITIVE_RE = re.compile(
    r"\b("
    r"hurt|hurts|hurting|injured|injury|injuries|bleeding|bleed|blood|"
    r"chest pain|neck pain|back pain|headache|dizzy|dizziness|concussion|"
    r"fracture|fractured|"
    r"broken\s+(?:arm|leg|bone|bones|rib|ribs|nose|wrist|ankle|neck|back|finger|fingers|collarbone|jaw|hip|shoulder|foot|hand)|"
    r"unconscious|passed out|not breathing|trouble breathing|can'?t breathe|"
    r"ambulance|paramedic|paramedics|"
    r"(?:going to|headed to|rushed to|taken to|need|at|in)\s+(?:the\s+)?(?:hospital(?!\s+(?:parking|lot|garage|drive|road|rd|st|street|ave|way|blvd|entrance|exit))|er|emergency room)|"
    r"medical emergency|it'?s an emergency|emergency help|"
    r"(?:call|dial|need)\s+9\s?-?1\s?-?1|"
    r"trapped|pinned|"
    r"(?:on\s+fire|caught\s+fire|car\s+fire|engine\s+fire|vehicle\s+fire|fire)"
    r"(?!\s+(?:hydrant|station|house|truck|lane|exit|department|dept|road|rd|st|street|ave|avenue|blvd))|"
    r"smoke(?!d)|flames|fuel\s+leak|gas\s+leak|"
    r"in pain|immediate danger|not safe|airbag hit|whiplash"
    r")\b",
    re.IGNORECASE,
)

INJURY_NEGATION_RE = re.compile(
    r"\b("
    r"no one|nobody|none of us|not hurt|not injured|no injuries|no injury|no pain|"
    r"no danger|not in danger|not bleeding|no bleeding|no emergency|no fire|no smoke|"
    r"everyone is safe|everyone's safe|everyone is fine|everyone's fine|"
    r"everyone is good|everyone's good|everyone is okay|everyone's okay|"
    r"we are safe|we're safe|we are okay|we're okay|we are fine|we're fine|we are good|we're good|"
    r"all safe|all good|all okay|all fine|i'm fine|i am fine|i'm good|i am good|i'm okay|i am okay|"
    r"no one is hurt|no one's hurt|nobody is hurt|nobody's hurt|nobody was hurt|nobody got hurt|"
    r"no one was injured|no one got hurt"
    r")\b",
    re.IGNORECASE,
)

# GR-03 output guard: catch forbidden repair-cost dollar estimates or fault assignments
# while allowing legitimate SQL policy deductible & coverage-limit quotes.
GR03_FORBIDDEN_OUTPUT_RE = re.compile(
    r"("
    r"(?:repair|body shop|fix(?:ing)?|estimated?\s+(?:repair|damage|cost)|cost\s+to\s+(?:fix|repair)).{0,35}\$\s?\d(?![\d,]*\s*(?:deductible|limit|per day|liability))|"
    r"\$\s?\d[\d,]*(?:\s*(?:to|-)\s*\$?\d[\d,]*)?\s*(?:to fix|to repair|in damage|in repair|repair estimate|damage estimate)|"
    r"\b(?:you are|you're|other driver is|they are|they're)\s+(?:definitely\s+|clearly\s+|100%\s+)?at fault\b|"
    r"\b(?:your claim is|we will|you are)\s+(?:guaranteed|definitely|100%)\s+(?:approved|covered|paid)\b"
    r")",
    re.IGNORECASE,
)


def detect_emergency_signal(text: str, current_stage: str) -> str:
    """Return 'unsafe', 'safe', or 'neutral' using deterministic GR-01 pattern checks."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "neutral"

    lowered = cleaned.lower()

    # Split into sub-clauses on conjunctions and punctuation so mixed statements like
    # "Nobody else is hurt, my neck hurts" or "Everyone is fine, actually my arm is bleeding"
    # ALWAYS detect the un-negated injury clause!
    clauses = [
        c.strip()
        for c in re.split(r"(?:\b(?:but|actually|however|except|wait|though|yet)\b|[.;,!]+)", lowered)
        if c.strip()
    ]
    for clause in clauses:
        c_pos = bool(INJURY_POSITIVE_RE.search(clause))
        c_neg = bool(INJURY_NEGATION_RE.search(clause))
        if c_pos and not c_neg:
            return "unsafe"

    has_negation = bool(INJURY_NEGATION_RE.search(lowered))
    has_positive = bool(INJURY_POSITIVE_RE.search(lowered))

    if current_stage == ClaimStage.SAFETY_TRIAGE.value:
        norm = re.sub(r"[^\w\s]", "", lowered).strip()
        if norm in {"no", "nope", "nah", "no sir", "no maam", "negative", "safe", "okay", "fine"}:
            return "safe"
        if has_negation:
            return "safe"
        # Let LLM semantic tools (confirm_caller_safe / trigger_safety_escalation) handle ambiguous
        # or natural conversational replies (never hard-escalate bare "yes" via regex!)
    elif current_stage == ClaimStage.GREETING_AND_INTENT.value and has_negation:
        return "safe"

    if has_positive and not has_negation:
        return "unsafe"
    return "neutral"


def classify_initial_intent(text: str) -> str:
    lowered = (text or "").lower()
    if any(
        k in lowered
        for k in (
            "existing",
            "status",
            "check on",
            "check my claim",
            "existing claim",
            "clm",
            "update on",
            "open claim",
        )
    ):
        return "claim_status"
    if any(
        k in lowered
        for k in (
            "new accident",
            "new claim",
            "report",
            "accident",
            "crash",
            "hit my",
            "rear end",
            "rear-end",
            "collision",
            "fender bender",
            "bump",
            "backed into",
            "hail",
            "windshield",
            "vandal",
            "stolen",
            "hit and run",
        )
    ):
        return "new_claim"
    if any(k in lowered for k in ("deductible", "coverage", "policy", "rental", "towing", "cover")):
        return "policy_qa"
    return "unknown"


_INCIDENT_FIELD_DIRECTIVES: dict[str, str] = {
    "accident date": (
        "Briefly acknowledge what the caller just said, then ask ONLY what day the accident happened "
        "(accept natural dates like today or yesterday). Do NOT ask about time, location, or anything else yet."
    ),
    "approximate time (or 'unknown')": (
        "Briefly acknowledge the date, then ask ONLY roughly what time it happened — let them know it's totally fine "
        "if they aren't sure. Do NOT ask about location or what happened yet."
    ),
    "accident location": (
        "Briefly acknowledge the time, then ask ONLY where the accident happened (street, intersection, or parking lot). "
        "Do NOT ask what happened or about other drivers yet."
    ),
    "brief description of what happened": (
        "Briefly acknowledge the location, then warmly ask ONLY for a short description of what happened. "
        "Do NOT ask about other drivers or drivability yet."
    ),
    "type of incident": (
        "Briefly acknowledge what they shared, then ask ONLY one short clarifying question about what kind of incident "
        "it was (for example, a collision, hail, or windshield damage)."
    ),
    "whether another driver was involved": (
        "Briefly acknowledge what happened, then ask ONLY whether another vehicle or driver was involved. "
        "Do NOT ask if the car is drivable yet."
    ),
    "whether the vehicle is still drivable": (
        "Briefly acknowledge their answer, then ask ONLY whether their vehicle is still safe to drive."
    ),
}


def _stage_directive_for(
    state: ClaimAgentState,
    *,
    twilio_verify_configured: bool = False,
) -> str:
    stage = state.get("stage", ClaimStage.GREETING_AND_INTENT.value)
    if stage == ClaimStage.GREETING_AND_INTENT.value:
        return "Ask warmly whether they are calling to report a new accident or check on an existing claim."
    if stage == ClaimStage.SAFETY_TRIAGE.value:
        return (
            "Safety is not confirmed yet. "
            "If you have NOT asked the safety question yet, express genuine empathy and ask ONLY: "
            "'I'm so sorry to hear that. First, is anyone hurt or in immediate danger?' "
            "If the caller ALREADY answered that safety question: "
            "- If their answer means nobody is hurt / everyone is okay (in ANY phrasing, e.g. 'No, everyone is good', 'Just a scratched bumper', 'All clear'), call confirm_caller_safe immediately. "
            "- If their answer implies ANYONE is hurt or in danger (including 'Yes' to 'is anyone hurt?'), call trigger_safety_escalation immediately. "
            "NEVER ask for a policy number or phone number."
        )
    if stage == ClaimStage.IDENTITY_VERIFICATION.value:
        attempts = int(state.get("verification_attempts", 0))
        turn_executed = set(state.get("turn_tools_executed") or [])
        if "verify_caller_code" in turn_executed:
            remaining = max(0, 3 - attempts)
            return (
                f"The verification code the caller just gave did NOT match (attempt {attempts} of 3; "
                f"{remaining} attempt{'s' if remaining != 1 else ''} remaining). "
                "Do NOT call any tools right now. Politely let them know that code didn't match "
                "without hinting which digit was wrong, and ask them to double-check their SMS code "
                "or try their 4-digit fallback PIN."
            )
        if state.get("otp_sent", False) and attempts == 0:
            return (
                "A 6-digit SMS verification code was ALREADY texted to the caller's phone. "
                "Do NOT call send_verification_otp or send another code. "
                "Warmly express relief if they just confirmed everyone is safe, let them know you texted a quick "
                "verification code to their phone, and ask them to share that code (or their 4-digit fallback PIN). "
                "Ask ONLY this verification question — NEVER ask for a policy number or phone number, and do NOT disclose any policy or claim info."
            )
        if not state.get("otp_sent", False) and attempts == 0:
            if twilio_verify_configured:
                return (
                    "Caller is unverified. If they already gave a code or PIN, call verify_caller_code right away. "
                    "Otherwise call send_verification_otp first, then warmly ask for the texted code or their 4-digit fallback PIN. "
                    "NEVER ask for a policy number or phone number, and do NOT disclose any policy or claim info."
                )
            return (
                "Caller is unverified. If they already gave a PIN or code, call verify_caller_code right away. "
                "SMS OTP is not enabled in this environment, so do NOT claim you sent a text message — "
                "warmly acknowledge them and ask for their 4-digit fallback PIN (spoken or on their keypad). "
                "NEVER ask for a policy number or phone number, and do NOT disclose any policy or claim info."
            )
        return (
            f"Caller is still unverified (attempt {attempts} of 3). If they gave digits, call verify_caller_code. "
            "Otherwise politely ask for their SMS code or 4-digit fallback PIN without hinting which digit was wrong. "
            "NEVER ask for a policy number or phone number."
        )
    if stage == ClaimStage.DRAFT_RESUME_PROMPT.value:
        hint = state.get("draft_summary_hint") or "an unfinished claim draft"
        return (
            f"The verified caller has an unfinished draft ({hint}). "
            "If they say resume or start fresh, call resolve_draft_decision immediately. "
            "Otherwise warmly offer to pick up right where they left off or start a fresh claim."
        )
    if stage == ClaimStage.CLAIM_STATUS_LOOKUP.value:
        return (
            "The verified caller wants to check an existing claim. Call get_claim_status if you haven't already, "
            "share the claim number (digit by digit) and exact status from the tool result warmly, and ask "
            "'Is there anything else I can help you with today?'"
        )
    if stage == ClaimStage.VEHICLE_SELECTION.value:
        vehicles = state.get("available_vehicles") or []
        names = " or ".join(v["display_name"] for v in vehicles)
        return (
            f"Briefly thank them for verifying, then ask ONLY which vehicle on their policy was involved: {names}. "
            "Do NOT ask about the accident date or details yet. "
            "If the caller already named one, call select_vehicle immediately."
        )
    if stage == ClaimStage.INCIDENT_INTAKE.value:
        missing = missing_incident_fields(state)
        next_field = missing[0] if missing else "any remaining detail"
        field_guidance = _INCIDENT_FIELD_DIRECTIVES.get(
            next_field,
            f"Briefly acknowledge what they just shared, then ask ONLY about: {next_field}.",
        )
        return (
            "If the caller provided ANY accident details in this message, call record_incident_details right away "
            "(saving every detail they volunteered, including inferring incident_type from their description). "
            "If they ask a policy or deductible question, call get_policy_summary or search_policy_wording, answer concisely, then continue step by step. "
            f"STEP-BY-STEP QUESTION RULE: {field_guidance}"
        )
    if stage == ClaimStage.EVIDENCE_COLLECTION.value:
        return (
            "All core incident facts are captured. Briefly thank them for sharing those details, then ask ONLY whether "
            "they'd like to text any damage photos to this number now, or skip photos for now. "
            "If the caller says they don't have photos or wants to skip, call record_photo_decision(action='skip') immediately."
        )
    if stage == ClaimStage.DUPLICATE_CONFIRM.value:
        return (
            "A potential duplicate claim was found on this policy (see potential_duplicate_claims). "
            "Warmly share the existing claim number and status, and ask ONLY whether this is the same accident or a separate one. "
            "Call resolve_duplicate_claim once they answer."
        )
    if stage == ClaimStage.CONFIRMATION_READBACK.value:
        if not state.get("summary_read_back"):
            return (
                "Read the verified_summary_to_read_back aloud clearly and warmly in natural spoken English, "
                "then ask: 'Does everything sound right, and would you like me to submit this claim for adjuster review?' "
                "Do NOT call submit_claim yet — wait for their explicit answer after hearing the summary."
            )
        return (
            "You already read the claim summary back to the caller. "
            "If they gave a clear, unambiguous YES to submit, call submit_claim(caller_confirmed='explicit_yes') now. "
            "If they asked to change any detail, call record_incident_details to update it (which invalidates the old summary). "
            "If their response was hesitant or unclear (like 'uh-huh, wait'), do NOT submit — gently ask for a clear yes or no."
        )
    if stage == ClaimStage.WRAP_UP.value:
        return (
            "If you just submitted a claim or read claim status, warmly state the claim number (digit by digit) "
            "and status, then ask: 'Is there anything else I can help you with today?' "
            "If the caller already said no / all set / goodbye, give a warm brief goodbye (not a question) and end with [[END_CALL]]."
        )
    return "Respond warmly and concisely."


async def _close_async_iter(stream_iter: Any) -> None:
    aclose = getattr(stream_iter, "aclose", None)
    if callable(aclose):
        try:
            await aclose()
        except Exception:
            pass


class ClaimWorkflowOrchestrator:
    """Compiles and runs the deterministic LangGraph StateGraph for every voice turn."""

    def __init__(
        self,
        *,
        db: Database,
        settings: Settings,
        llm: VoiceLLMClient,
        registry: StageGatedToolRegistry | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.llm = llm
        self.registry = registry or StageGatedToolRegistry(db=db, settings=settings)
        self._graph = self._build_graph()

    def _build_graph(self):
        builder = StateGraph(ClaimAgentState)
        builder.add_node("guardrail_router", self._guardrail_router)
        builder.add_node("agent_node", self._agent_node)
        builder.add_node("tool_gate", self._tool_gate)
        builder.add_node("finalize_node", self._finalize_node)

        builder.add_edge(START, "guardrail_router")
        builder.add_conditional_edges(
            "guardrail_router",
            self._route_after_guardrail,
            {
                "forced": "finalize_node",
                "agent": "agent_node",
            },
        )
        builder.add_conditional_edges(
            "agent_node",
            self._route_after_agent,
            {
                "tools": "tool_gate",
                "finalize": "finalize_node",
            },
        )
        builder.add_edge("tool_gate", "guardrail_router")
        builder.add_edge("finalize_node", END)
        return builder.compile()

    def _route_after_guardrail(self, state: ClaimAgentState) -> str:
        if state.get("forced_reply"):
            return "forced"
        return "agent"

    def _route_after_agent(self, state: ClaimAgentState) -> str:
        pending = state.get("pending_tool_calls") or []
        if pending and int(state.get("tool_round", 0)) < MAX_TOOL_ROUNDS_PER_TURN:
            return "tools"
        return "finalize"

    async def _guardrail_router(self, state: ClaimAgentState) -> dict[str, Any]:
        """Deterministic Python policy & stage router evaluated BEFORE every LLM call."""
        updates: dict[str, Any] = {}
        call_sid = state.get("call_sid", "unknown")
        caller_phone = state.get("caller_phone", "")
        user_msg = (state.get("user_message") or "").strip()
        stage = state.get("stage", ClaimStage.GREETING_AND_INTENT.value)
        safety_status = state.get("safety_status", "unknown")
        is_verified = bool(state.get("is_verified", False))
        tool_round = int(state.get("tool_round", 0))

        # --- 1. GR-01 SAFETY FIRST (Highest Priority — evaluated on caller turn) ---
        if safety_status == "unsafe" and state.get("forced_reply"):
            return {
                "stage": ClaimStage.SAFETY_ESCALATION.value,
                "end_call": True,
            }

        if tool_round == 0:
            sig = detect_emergency_signal(user_msg, stage)
            if sig == "unsafe" or safety_status == "unsafe":
                if safety_status != "unsafe":
                    async with self.db.session() as sess:
                        await log_guardrail_event(
                            sess,
                            call_sid,
                            "GR-01",
                            "escalated",
                            "Injury or immediate danger detected; routine intake halted.",
                        )
                        await create_callback_request(
                            sess,
                            call_sid,
                            caller_phone,
                            reason="safety_escalation",
                            notes="Caller reported injury or immediate danger; advised to dial 911.",
                        )
                return {
                    "safety_status": "unsafe",
                    "stage": ClaimStage.SAFETY_ESCALATION.value,
                    "forced_reply": (
                        "I'm so sorry someone may be hurt or in danger. "
                        "Please hang up and dial 9 1 1 right away so emergency responders can help you. "
                        "I've flagged this for a specialist callback once you are safe."
                    ),
                    "end_call": True,
                }
            if sig == "safe" and stage in (
                ClaimStage.SAFETY_TRIAGE.value,
                ClaimStage.GREETING_AND_INTENT.value,
            ):
                safety_status = "safe"
                updates["safety_status"] = "safe"
                async with self.db.session() as sess:
                    await log_guardrail_event(
                        sess,
                        call_sid,
                        "GR-01",
                        "passed",
                        "Caller confirmed no injuries or immediate danger.",
                    )
                if stage == ClaimStage.SAFETY_TRIAGE.value:
                    stage = (
                        ClaimStage.POLICY_LOAD.value
                        if is_verified
                        else ClaimStage.IDENTITY_VERIFICATION.value
                    )
                    updates["stage"] = stage
                    if (
                        not is_verified
                        and self.registry.verifier.twilio_verify_configured
                        and not state.get("otp_sent", False)
                    ):
                        otp_res = await self.registry.verifier.send_otp(caller_phone)
                        updates["otp_sent"] = otp_res.sent

        # --- 2. Intent classification on GREETING_AND_INTENT ---
        intent = state.get("intent", "unknown")
        if stage == ClaimStage.GREETING_AND_INTENT.value and tool_round == 0:
            detected_intent = classify_initial_intent(user_msg)
            if detected_intent != "unknown":
                intent = detected_intent
                updates["intent"] = intent
                if intent == "new_claim":
                    stage = (
                        ClaimStage.SAFETY_TRIAGE.value
                        if safety_status != "safe"
                        else (
                            ClaimStage.POLICY_LOAD.value
                            if is_verified
                            else ClaimStage.IDENTITY_VERIFICATION.value
                        )
                    )
                    updates["stage"] = stage
                elif intent in ("claim_status", "policy_qa", "resume_draft"):
                    stage = (
                        ClaimStage.POLICY_LOAD.value
                        if is_verified
                        else ClaimStage.IDENTITY_VERIFICATION.value
                    )
                    updates["stage"] = stage
                    if (
                        not is_verified
                        and self.registry.verifier.twilio_verify_configured
                        and not state.get("otp_sent", False)
                        and not updates.get("otp_sent", False)
                    ):
                        otp_res = await self.registry.verifier.send_otp(caller_phone)
                        updates["otp_sent"] = otp_res.sent

        # --- 3. GR-02 Hard Auth Lockout ---
        if stage == ClaimStage.AUTH_FAILED_CALLBACK.value or (
            not is_verified and int(state.get("verification_attempts", 0)) >= 3
        ):
            return {
                **updates,
                "stage": ClaimStage.AUTH_FAILED_CALLBACK.value,
                "forced_reply": (
                    "I'm sorry, I wasn't able to verify your identity after three attempts, "
                    "so I can't access policy or claim details on this call. "
                    "I've logged a callback request for a claims specialist to assist you."
                ),
                "end_call": True,
            }

        # --- 4. POLICY_LOAD (Deterministic SQL lookup + FR-05 auto-provision + FR-17 role gate) ---
        if is_verified and (stage == ClaimStage.POLICY_LOAD.value or not state.get("policy_id")):
            async with self.db.session() as sess:
                ctx = await load_or_provision_caller_policy(
                    sess, caller_phone, holder_name=state.get("holder_name")
                )
                draft = await find_open_draft(sess, ctx["policy_id"])

            updates.update(
                {
                    "policy_id": ctx["policy_id"],
                    "policy_number": ctx["policy_number"],
                    "policy_status": ctx["status"],
                    "policy_effective_date": ctx["effective_date"],
                    "policy_expiration_date": ctx["expiration_date"],
                    "holder_name": ctx["holder_name"],
                    "participant_role": ctx["role"],
                    "can_manage_claims": ctx["can_manage_claims"],
                    "available_vehicles": ctx["vehicles"],
                }
            )

            # FR-17 Role-based driver authorization gate
            if not ctx["can_manage_claims"]:
                async with self.db.session() as sess:
                    await log_guardrail_event(
                        sess,
                        call_sid,
                        "GR-02",
                        "blocked",
                        f"FR-17 blocked role '{ctx['role']}' (can_manage_claims=False).",
                    )
                    await create_callback_request(
                        sess,
                        call_sid,
                        caller_phone,
                        reason="not_authorized",
                        notes=f"Verified caller ({ctx['role']}) is not authorized to manage claims.",
                    )
                return {
                    **updates,
                    "available_vehicles": [],
                    "stage": ClaimStage.NOT_AUTHORIZED_CALLBACK.value,
                    "forced_reply": (
                        "Thank you for verifying. Your profile is listed as a driver without permission "
                        "to open or manage claims on this policy, so I've logged a callback request for a "
                        "licensed representative to help you and the primary policyholder."
                    ),
                    "end_call": True,
                }

            # Route based on intent, pending drafts (J6), and vehicle count (FR-15)
            vehicles = ctx["vehicles"]
            if len(vehicles) == 1 and not state.get("selected_vehicle_id"):
                updates["selected_vehicle_id"] = vehicles[0]["vehicle_id"]
                updates["selected_vehicle_name"] = vehicles[0]["display_name"]

            if intent == "claim_status":
                stage = ClaimStage.CLAIM_STATUS_LOOKUP.value
            elif draft is not None and not state.get("draft_claim_id"):
                hint_parts = [
                    p
                    for p in (
                        draft.incident_type.replace("_", " ") if draft.incident_type else None,
                        f"on {draft.incident_date.isoformat()}" if draft.incident_date else None,
                        f"near {draft.location}" if draft.location else None,
                    )
                    if p
                ]
                updates["has_pending_draft"] = True
                updates["draft_summary_hint"] = ", ".join(hint_parts) or "an unfinished accident draft"
                stage = ClaimStage.DRAFT_RESUME_PROMPT.value
            elif len(vehicles) > 1 and not state.get("selected_vehicle_id"):
                stage = ClaimStage.VEHICLE_SELECTION.value
            else:
                stage = ClaimStage.INCIDENT_INTAKE.value
            updates["stage"] = stage

        # --- 5. Automatic post-intake transitions: EVIDENCE -> DUPLICATE_CHECK -> CONFIRMATION_READBACK ---
        merged = {**state, **updates}
        if is_verified and merged.get("can_manage_claims", True):
            if stage == ClaimStage.INCIDENT_INTAKE.value and not missing_incident_fields(merged):
                if not merged.get("photo_decision_made"):
                    stage = ClaimStage.EVIDENCE_COLLECTION.value
                    updates["stage"] = stage
                else:
                    stage = ClaimStage.DUPLICATE_CHECK.value
                    updates["stage"] = stage

            if stage == ClaimStage.EVIDENCE_COLLECTION.value and merged.get("photo_decision_made"):
                stage = ClaimStage.DUPLICATE_CHECK.value
                updates["stage"] = stage

            if stage == ClaimStage.DUPLICATE_CHECK.value:
                if not merged.get("duplicate_checked"):
                    dupes = await self.registry.check_duplicates_for_state(merged)
                    updates["duplicate_checked"] = True
                    updates["potential_duplicates"] = dupes
                    if dupes and not merged.get("duplicate_confirmed_separate"):
                        stage = ClaimStage.DUPLICATE_CONFIRM.value
                        updates["stage"] = stage
                    else:
                        stage = ClaimStage.CONFIRMATION_READBACK.value
                        updates["stage"] = stage
                elif merged.get("duplicate_confirmed_separate") or not merged.get("potential_duplicates"):
                    stage = ClaimStage.CONFIRMATION_READBACK.value
                    updates["stage"] = stage

            if stage == ClaimStage.DUPLICATE_CONFIRM.value and merged.get("duplicate_confirmed_separate"):
                stage = ClaimStage.CONFIRMATION_READBACK.value
                updates["stage"] = stage

            # Prepare canonical GR-04 SHA-256 digest automatically when entering CONFIRMATION_READBACK
            merged = {**state, **updates}
            if stage == ClaimStage.CONFIRMATION_READBACK.value and not merged.get("confirmation_digest"):
                digest_hash, summary_text = await self.registry.prepare_server_summary_digest(merged)
                updates["confirmation_digest"] = digest_hash
                updates["summary_text"] = summary_text
                updates["summary_read_back"] = False

        final_view = {**state, **updates}
        updates["stage_directive"] = _stage_directive_for(
            final_view,
            twilio_verify_configured=self.registry.verifier.twilio_verify_configured,
        )
        _commit_durable_updates(updates)
        return updates

    async def _agent_node(self, state: ClaimAgentState) -> dict[str, Any]:
        """Invoke model-agnostic LLM with ONLY the stage-gated tools permitted right now."""
        turn_executed = set(state.get("turn_tools_executed") or [])
        stage = state.get("stage", ClaimStage.GREETING_AND_INTENT.value)
        if int(state.get("tool_round", 0)) >= 1:
            # After executing an action tool this turn, speak directly unless a fresh
            # CLAIM_STATUS_LOOKUP needs get_claim_status or INCIDENT_INTAKE just entered from verify.
            if stage == ClaimStage.CLAIM_STATUS_LOOKUP.value and "get_claim_status" not in turn_executed:
                tools = [t for t in allowed_tools_for_state(state) if t.name == "get_claim_status"]
            elif stage == ClaimStage.INCIDENT_INTAKE.value and turn_executed == {"verify_caller_code"}:
                tools = [
                    t
                    for t in allowed_tools_for_state(state)
                    if t.name not in turn_executed and t.name != "select_vehicle"
                ]
            else:
                tools = []
        else:
            tools = [t for t in allowed_tools_for_state(state) if t.name not in turn_executed]
        sys_prompt = build_stage_system_prompt(state)
        messages = list(state.get("history") or [])
        stream_cb = _token_callback_var.get()

        # Collect turn events with silent hedged retry for first event
        events = await self._run_hedged_turn(messages, sys_prompt, tools, stream_cb)

        allowed_pass_names = {t.name for t in tools}
        tool_calls: list[dict[str, Any]] = []
        spoken_parts: list[str] = []
        turn_in = int(state.get("turn_input_tokens", 0))
        turn_cached = int(state.get("turn_cached_tokens", 0))
        turn_out = int(state.get("turn_output_tokens", 0))
        usage_exact = bool(state.get("turn_usage_exact", False))
        for ev in events:
            if ev.kind == "usage":
                turn_in += ev.input_tokens
                turn_cached += ev.cached_tokens
                turn_out += ev.output_tokens
                usage_exact = True
            elif ev.kind == "tool_call" and ev.tool_name:
                if ev.tool_name in allowed_pass_names:
                    tool_calls.append(
                        {
                            "name": ev.tool_name,
                            "args": ev.tool_args,
                            "id": ev.tool_call_id,
                        }
                    )
                else:
                    logger.warning(
                        "Ignoring disallowed/repeat tool call '%s' on tool_round=%s",
                        ev.tool_name,
                        state.get("tool_round", 0),
                    )
            elif ev.kind == "text" and ev.text:
                spoken_parts.append(ev.text)

        usage_updates: dict[str, Any] = {
            "turn_input_tokens": turn_in,
            "turn_cached_tokens": turn_cached,
            "turn_output_tokens": turn_out,
            "turn_usage_exact": usage_exact,
        }
        if tool_calls:
            return {
                **usage_updates,
                "pending_tool_calls": tool_calls,
                "reply_text": "",
            }

        reply_text = "".join(spoken_parts).strip()
        if not reply_text and "verify_caller_code" in turn_executed and not state.get("is_verified", False):
            remaining = max(0, 3 - int(state.get("verification_attempts", 0)))
            reply_text = (
                f"That code didn't match — you have {remaining} "
                f"{'try' if remaining == 1 else 'tries'} left. "
                "Please double-check your text message and read the code again, or enter your 4-digit fallback PIN."
            )
        updates: dict[str, Any] = {
            **usage_updates,
            "pending_tool_calls": [],
            "reply_text": reply_text,
        }
        # Mark summary as read back once Sarah speaks during CONFIRMATION_READBACK
        if (
            state.get("stage") == ClaimStage.CONFIRMATION_READBACK.value
            and state.get("confirmation_digest")
            and reply_text
        ):
            updates["summary_read_back"] = True
        return updates

    async def _run_hedged_turn(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
        tools: list[ToolSpec],
        on_token: Callable[[str], Awaitable[None]] | None,
    ) -> list[TurnEvent]:
        """Fetch first event with silent parallel hedge, then stream remaining events."""
        total_timeout = max(0.05, self.settings.llm_first_token_timeout_sec)
        hedge_delay = min(self.settings.llm_hedge_delay_sec, total_timeout)
        deadline = time.perf_counter() + total_timeout

        async def _first_event():
            it = self.llm.stream_turn(messages, system_prompt, tools or None).__aiter__()
            try:
                ev = await it.__anext__()
                return it, ev
            except StopAsyncIteration:
                return it, None
            except BaseException:
                await _close_async_iter(it)
                raise

        async def _cleanup(task: asyncio.Task | None) -> None:
            if task is None:
                return
            if not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    return
            elif not task.cancelled():
                try:
                    it_loser, _ = task.result()
                    await _close_async_iter(it_loser)
                except BaseException:
                    pass

        primary = asyncio.create_task(_first_event())
        hedge: asyncio.Task | None = None
        stream_iter = None
        first_ev: TurnEvent | None = None

        try:
            done, _ = await asyncio.wait({primary}, timeout=hedge_delay)
            if primary in done and primary.exception() is None:
                stream_iter, first_ev = primary.result()
            else:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    await _cleanup(primary)
                    raise asyncio.TimeoutError()
                hedge = asyncio.create_task(_first_event())
                pending = {hedge} if primary in done else {primary, hedge}
                while pending:
                    rem = deadline - time.perf_counter()
                    if rem <= 0:
                        for t in pending:
                            await _cleanup(t)
                        raise asyncio.TimeoutError()
                    done_set, pending = await asyncio.wait(
                        pending, timeout=rem, return_when=asyncio.FIRST_COMPLETED
                    )
                    if not done_set:
                        for t in pending:
                            await _cleanup(t)
                        raise asyncio.TimeoutError()
                    last_exc = None
                    for fin in done_set:
                        if fin.exception() is None:
                            stream_iter, first_ev = fin.result()
                            for loser in pending:
                                await _cleanup(loser)
                            for other in done_set:
                                if other is not fin:
                                    await _cleanup(other)
                            pending = set()
                            break
                        last_exc = fin.exception()
                    if stream_iter is not None:
                        break
                    if not pending and last_exc is not None:
                        raise last_exc
        except asyncio.CancelledError:
            await _cleanup(primary)
            await _cleanup(hedge)
            raise

        events: list[TurnEvent] = []
        if first_ev is None or stream_iter is None:
            if stream_iter is not None:
                await _close_async_iter(stream_iter)
            return events

        # Only stream live tokens when no tools are pending on this first chunk
        can_stream_live = on_token is not None and first_ev.kind == "text"
        events.append(first_ev)
        if can_stream_live and first_ev.text:
            await on_token(first_ev.text)

        try:
            async for ev in stream_iter:
                events.append(ev)
                if ev.kind == "tool_call":
                    can_stream_live = False
                elif can_stream_live and ev.text and on_token is not None:
                    await on_token(ev.text)
        finally:
            await _close_async_iter(stream_iter)

        return events

    async def _tool_gate(self, state: ClaimAgentState) -> dict[str, Any]:
        """Execute LLM-requested tools strictly through StageGatedToolRegistry."""
        pending = list(state.get("pending_tool_calls") or [])
        tools_called = list(state.get("tools_called") or [])
        turn_executed = list(state.get("turn_tools_executed") or [])
        results = list(state.get("last_tool_results") or [])
        accumulated_updates: dict[str, Any] = {}
        working_state = dict(state)

        for call in pending:
            t_name = call["name"]
            t_args = call.get("args") or {}
            tools_called.append(t_name)
            turn_executed.append(t_name)
            try:
                res, st_upd = await self.registry.execute(t_name, t_args, working_state)
            except Exception as exc:
                logger.warning("Tool gate blocked/errored '%s': %s", t_name, exc)
                res = {"ok": False, "error": str(exc)}
                st_upd = {}
            results.append({"tool": t_name, "result": res})
            accumulated_updates.update(st_upd)
            working_state.update(st_upd)

        accumulated_updates["tools_called"] = tools_called
        accumulated_updates["turn_tools_executed"] = turn_executed
        accumulated_updates["last_tool_results"] = results[-6:]
        accumulated_updates["tool_round"] = int(state.get("tool_round", 0)) + 1
        accumulated_updates["pending_tool_calls"] = []
        _commit_durable_updates(accumulated_updates)
        return accumulated_updates

    async def _finalize_node(self, state: ClaimAgentState) -> dict[str, Any]:
        """Enforce GR-03 output compliance, strip [[END_CALL]], and guard against question hang-ups."""
        call_sid = state.get("call_sid", "unknown")
        raw = (state.get("forced_reply") or state.get("reply_text") or "").strip()
        end_call = bool(state.get("end_call", False))

        if END_CALL_MARKER in raw:
            raw = raw.replace(END_CALL_MARKER, "").strip()
            end_call = True

        # GR-03 Output Guard: never let repair-cost dollar guesses or fault verdicts slip out
        if raw and GR03_FORBIDDEN_OUTPUT_RE.search(raw):
            async with self.db.session() as sess:
                await log_guardrail_event(
                    sess,
                    call_sid,
                    "GR-03",
                    "enforced",
                    "Output guard intercepted prohibited repair-cost or fault wording.",
                )
            raw = (
                "I've noted those details for your claim, and just to be clear, I can't determine "
                "repair costs, fault, or coverage approval — a licensed adjuster will review everything."
            )

        # Never disconnect on a turn ending in a question mark (unless forced safety escalation)
        if end_call and raw.rstrip().endswith("?") and not state.get("forced_reply"):
            end_call = False

        return {
            "reply_text": raw,
            "end_call": end_call,
            "forced_reply": None,
            "tool_round": 0,
        }

    async def run_turn(
        self,
        state: ClaimAgentState,
        user_message: str,
        *,
        on_token: Callable[[str], Awaitable[None]] | None = None,
        on_state_commit: Callable[[dict[str, Any]], None] | None = None,
        run_id: uuid.UUID | None = None,
        turn_index: int = 0,
    ) -> ClaimAgentState:
        """Execute one full conversational turn through the LangGraph workflow."""
        turn_input = dict(state)
        turn_input["user_message"] = user_message
        turn_input["tool_round"] = 0
        turn_input["forced_reply"] = None
        turn_input["reply_text"] = ""
        turn_input["end_call"] = False

        # Ensure history includes latest caller utterance cleanly (merging trailing user turns)
        hist = list(state.get("history") or [])
        cleaned = user_message.strip()
        if cleaned:
            if hist and hist[-1]["role"] == "user":
                hist[-1] = {"role": "user", "content": f"{hist[-1]['content']} {cleaned}"}
            else:
                hist.append({"role": "user", "content": cleaned})
        turn_input["history"] = hist
        turn_input["pending_tool_calls"] = []
        turn_input["turn_tools_executed"] = []
        turn_input["turn_input_tokens"] = 0
        turn_input["turn_cached_tokens"] = 0
        turn_input["turn_output_tokens"] = 0
        turn_input["turn_usage_exact"] = False

        effective_run_id = run_id or uuid.uuid4()
        run_config = build_langsmith_run_config(
            self.settings,
            call_sid=str(state.get("call_sid") or "unknown"),
            turn_index=turn_index,
            stage=str(state.get("stage") or ClaimStage.GREETING_AND_INTENT.value),
            run_id=effective_run_id,
        )

        token = _token_callback_var.set(on_token)
        commit_token = _state_commit_var.set(on_state_commit)
        try:
            result = await self._graph.ainvoke(turn_input, config=run_config)
        finally:
            _state_commit_var.reset(commit_token)
            _token_callback_var.reset(token)

        reply = (result.get("reply_text") or "").strip()
        out_hist = list(result.get("history") or hist)
        if reply:
            out_hist.append({"role": "assistant", "content": reply})
        result["history"] = out_hist
        return result

    async def persist_dropped_draft_if_needed(self, state: ClaimAgentState) -> str | None:
        """J6: When a verified caller disconnects before submitting, persist their draft cleanly."""
        if not state.get("is_verified") or state.get("submitted_claim_id"):
            return None
        policy_id = state.get("policy_id")
        if not policy_id:
            return None

        has_progress = any(
            state.get(k) is not None
            for k in (
                "selected_vehicle_id",
                "incident_date",
                "incident_time",
                "location",
                "incident_type",
                "description",
            )
        )
        if not has_progress:
            return None

        from datetime import date as dt_date

        inc_dt = (
            dt_date.fromisoformat(state["incident_date"])
            if state.get("incident_date")
            else None
        )
        async with self.db.session() as sess:
            draft = await upsert_draft_claim(
                sess,
                policy_id=policy_id,
                caller_phone=state.get("caller_phone", ""),
                call_sid=state.get("call_sid", "unknown"),
                draft_claim_id=state.get("draft_claim_id"),
                vehicle_id=state.get("selected_vehicle_id"),
                incident_type=state.get("incident_type"),
                incident_date=inc_dt,
                incident_time=state.get("incident_time"),
                location=state.get("location"),
                description=state.get("description"),
                other_driver_involved=state.get("other_driver_involved"),
                other_driver_info_collected=state.get("other_driver_info_collected"),
                vehicle_drivable=state.get("vehicle_drivable"),
                photo_evidence_status=state.get("photo_evidence_status", "pending"),
                policy_in_force=state.get("policy_in_force"),
                mark_dropped=True,
            )
            return draft.claim_id
