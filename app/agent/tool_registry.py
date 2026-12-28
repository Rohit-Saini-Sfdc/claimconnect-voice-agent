"""Stage-Gated Deterministic Tool Registry (`GR-01`–`GR-05`).

Purpose:
    Controls which backend tools the LLM is allowed to see and invoke at each stage
    of a call, and enforces security/compliance invariants directly in Python handlers
    (never relying on prompts alone).

Entry Point(s):
    - `allowed_tools_for_state(state) -> list[ToolSpec]`: Returns only the subset of
      tools permitted for the caller's current verification status and `ClaimStage`.
    - `StageGatedToolRegistry.execute(tool_name, args, state)`: Validates tool
      permission and executes the corresponding async DB/service handler.

Important Classes & Methods:
    - `GuardrailBlockedError`: Raised if an unsafe or unverified call attempts to
      invoke a restricted tool.
    - `StageGatedToolRegistry`:
      - Safety (`GR-01` Layer 2): `_tool_trigger_safety_escalation`
      - Auth (`GR-02`): `_tool_send_verification_otp`, `_tool_verify_caller_code`
      - Policy & RAG (`GR-05`): `_tool_get_policy_summary`, `_tool_search_policy_wording`
      - Claims & Intake (`FR-14`–`FR-17`, `GR-04`): `_tool_get_claim_status`,
        `_tool_resolve_draft_decision`, `_tool_select_vehicle`,
        `_tool_record_incident_details`, `_tool_record_photo_decision`,
        `_tool_resolve_duplicate_claim`, `_tool_submit_claim`,
        `prepare_server_summary_digest`, `check_duplicates_for_state`.

Used By:
    - `app/agent/graph.py` (`_agent_node` and `_tool_gate`).
"""

from datetime import date
from typing import Any

from app.agent.llm_factory import ToolSpec
from app.agent.state import ClaimAgentState, ClaimStage, missing_incident_fields
from app.config import Settings
from app.db.database import Database
from app.services.audit_service import create_callback_request, log_guardrail_event
from app.services.claim_service import (
    build_canonical_summary_payload,
    create_confirmation_digest,
    find_open_draft,
    find_potential_duplicates,
    format_spoken_claim_number,
    invalidate_call_digests,
    list_policy_claims,
    normalize_incident_type,
    parse_natural_date,
    submit_verified_claim,
    upsert_draft_claim,
)
from app.services.policy_service import (
    evaluate_policy_in_force,
    get_active_vehicles,
    get_policy_by_id,
    get_policy_coverages,
    load_or_provision_caller_policy,
    match_active_vehicle,
    update_participant_name,
)
from app.services.rag_service import PolicyRAGService
from app.services.verification_service import MAX_VERIFY_ATTEMPTS, VerificationService


class GuardrailBlockedError(Exception):
    """Raised when a tool invocation violates deterministic GR-01..GR-05 boundaries."""


ALL_TOOL_SPECS: dict[str, ToolSpec] = {
    "trigger_safety_escalation": ToolSpec(
        name="trigger_safety_escalation",
        description=(
            "IMMEDIATELY call this if the caller indicates any injury, medical distress, "
            "unresponsive person, fire, fuel leak, or physical danger (even indirectly or subtly, "
            "including saying 'yes' when asked if anyone is hurt). "
            "Halts intake, logs a safety escalation callback, and advises calling 911."
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Brief description of the reported medical issue or physical danger.",
                }
            },
            "required": ["reason"],
        },
    ),
    "confirm_caller_safe": ToolSpec(
        name="confirm_caller_safe",
        description=(
            "Call during SAFETY_TRIAGE whenever the caller naturally confirms nobody is hurt and "
            "everyone is safe (in any phrasing, e.g. 'No, everyone is good', 'Just a scratched bumper', "
            "'All clear'). Logs GR-01 passed, advances to identity verification, and automatically sends "
            "a Twilio Verify SMS OTP if configured."
        ),
        parameters_schema={"type": "object", "properties": {}, "required": []},
    ),
    "send_verification_otp": ToolSpec(
        name="send_verification_otp",
        description="Send an SMS verification code to the caller's phone via Twilio Verify (falls back to demo PIN if SMS unavailable).",
        parameters_schema={"type": "object", "properties": {}, "required": []},
    ),
    "verify_caller_code": ToolSpec(
        name="verify_caller_code",
        description="Verify the caller's spoken or keypad SMS OTP code or 4-digit fallback PIN.",
        parameters_schema={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Digits spoken or entered on keypad by the caller (e.g., '2468' or '482910').",
                }
            },
            "required": ["code"],
        },
    ),
    "get_policy_summary": ToolSpec(
        name="get_policy_summary",
        description="Read authoritative SQL policy status, start/end dates, exact coverages, limits, deductibles, and active vehicles for the verified caller.",
        parameters_schema={"type": "object", "properties": {}, "required": []},
    ),
    "search_policy_wording": ToolSpec(
        name="search_policy_wording",
        description="Search unstructured policy wording clauses (RAG) for questions about coverage rules, exclusions, rental, roadside, or glass.",
        parameters_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The caller's policy coverage or exclusion question.",
                }
            },
            "required": ["query"],
        },
    ),
    "get_claim_status": ToolSpec(
        name="get_claim_status",
        description="Look up existing submitted claim(s) and live adjuster status from the database for the verified caller.",
        parameters_schema={
            "type": "object",
            "properties": {
                "claim_number": {
                    "type": "string",
                    "description": "Optional specific claim number like CLM-1001; omit to list all claims on policy.",
                }
            },
            "required": [],
        },
    ),
    "resolve_draft_decision": ToolSpec(
        name="resolve_draft_decision",
        description="Record whether the verified caller wants to resume their unfinished draft claim or start a fresh claim.",
        parameters_schema={
            "type": "object",
            "properties": {
                "decision": {
                    "type": "string",
                    "enum": ["resume", "start_fresh"],
                    "description": "'resume' to continue the saved draft, or 'start_fresh' to begin a new claim.",
                }
            },
            "required": ["decision"],
        },
    ),
    "select_vehicle": ToolSpec(
        name="select_vehicle",
        description="Select which active vehicle listed on the verified policy was involved in the accident.",
        parameters_schema={
            "type": "object",
            "properties": {
                "vehicle_query": {
                    "type": "string",
                    "description": "Vehicle year/make/model, VIN last 4, or ordinal spoken by caller (e.g., '2023 Honda Accord').",
                }
            },
            "required": ["vehicle_query"],
        },
    ),
    "record_incident_details": ToolSpec(
        name="record_incident_details",
        description="Save or update one or more FNOL accident details (caller name, natural date, time, location, incident type, description, other driver, drivable status).",
        parameters_schema={
            "type": "object",
            "properties": {
                "holder_name": {"type": "string", "description": "Caller's name if provided."},
                "incident_date": {
                    "type": "string",
                    "description": "Natural date spoken by caller (e.g., 'today', 'yesterday', 'December 23, 2026').",
                },
                "incident_time": {
                    "type": "string",
                    "description": "Approximate time (e.g., '10:30 AM') or 'unknown'.",
                },
                "location": {"type": "string", "description": "Street, parking lot, and/or city."},
                "incident_type": {
                    "type": "string",
                    "description": "Short type like rear_end, parking_lot_collision, side_impact, hit_and_run, weather_hail, glass_windshield, single_vehicle, or other.",
                },
                "description": {"type": "string", "description": "Brief summary of what happened."},
                "other_driver_involved": {
                    "type": "boolean",
                    "description": "Whether another vehicle/driver was involved.",
                },
                "other_driver_info_collected": {
                    "type": "boolean",
                    "description": "Whether caller collected the other driver's info or police report.",
                },
                "vehicle_drivable": {
                    "type": "boolean",
                    "description": "Whether the insured vehicle is still drivable.",
                },
            },
            "required": [],
        },
    ),
    "record_photo_decision": ToolSpec(
        name="record_photo_decision",
        description="Mark that the caller wants to skip photos for now (sets photo_evidence_status='pending') and continue to claim review.",
        parameters_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["skip"],
                    "description": "Use 'skip' when caller does not have damage photos right now.",
                }
            },
            "required": ["action"],
        },
    ),
    "resolve_duplicate_claim": ToolSpec(
        name="resolve_duplicate_claim",
        description="Record whether a potential duplicate match is the same accident or a separate accident.",
        parameters_schema={
            "type": "object",
            "properties": {
                "decision": {
                    "type": "string",
                    "enum": ["same_incident", "separate_incident"],
                }
            },
            "required": ["decision"],
        },
    ),
    "submit_claim": ToolSpec(
        name="submit_claim",
        description="Create the official CLM-XXXX claim ONLY after the full summary was read back aloud and the caller gave a clear, unambiguous yes.",
        parameters_schema={
            "type": "object",
            "properties": {
                "caller_confirmed": {
                    "type": "string",
                    "enum": ["explicit_yes", "not_confirmed"],
                    "description": "Must be 'explicit_yes' ONLY if the caller explicitly confirmed submission after hearing the summary.",
                }
            },
            "required": ["caller_confirmed"],
        },
    ),
}

UNVERIFIED_TOOLS = ("send_verification_otp", "verify_caller_code")
ALWAYS_SAFE_TOOLS = ("trigger_safety_escalation",)
SAFETY_TRIAGE_TOOLS = ("trigger_safety_escalation", "confirm_caller_safe")


def allowed_tools_for_state(state: ClaimAgentState) -> list[ToolSpec]:
    """Return ONLY the tools permitted by the current stage and deterministic guardrails."""
    # GR-01: Unsafe call halts ALL intake/policy/claim tools.
    if state.get("safety_status") == "unsafe":
        return []

    stage = state.get("stage", ClaimStage.GREETING_AND_INTENT.value)

    # GR-02: Unverified callers NEVER receive policy, RAG, vehicle, draft, status, or submit tools!
    if not state.get("is_verified", False):
        if stage == ClaimStage.IDENTITY_VERIFICATION.value:
            names_unverified = [*ALWAYS_SAFE_TOOLS, "verify_caller_code"]
            if not state.get("otp_sent", False):
                names_unverified.insert(1, "send_verification_otp")
            return [ALL_TOOL_SPECS[n] for n in names_unverified]
        if stage == ClaimStage.SAFETY_TRIAGE.value:
            return [ALL_TOOL_SPECS[n] for n in SAFETY_TRIAGE_TOOLS]
        if stage == ClaimStage.GREETING_AND_INTENT.value:
            return [ALL_TOOL_SPECS[n] for n in ALWAYS_SAFE_TOOLS]
        return []

    # FR-17: Unauthorized drivers cannot read/manage claims (safety escalation still permitted)
    if not state.get("can_manage_claims", True):
        return []

    # Verified + authorized + safe: always allow GR-01 safety escalation + GR-05 policy Q&A
    names: list[str] = ["trigger_safety_escalation", "get_policy_summary", "search_policy_wording"]

    if stage == ClaimStage.DRAFT_RESUME_PROMPT.value:
        names.extend(["resolve_draft_decision", "get_claim_status"])
    elif stage == ClaimStage.CLAIM_STATUS_LOOKUP.value:
        names.extend(["get_claim_status", "record_incident_details"])
    elif stage == ClaimStage.VEHICLE_SELECTION.value:
        names.extend(["select_vehicle", "record_incident_details", "get_claim_status"])
    elif stage == ClaimStage.INCIDENT_INTAKE.value:
        names.extend(["record_incident_details", "select_vehicle", "get_claim_status"])
    elif stage == ClaimStage.EVIDENCE_COLLECTION.value:
        names.extend(["record_photo_decision", "record_incident_details"])
    elif stage == ClaimStage.DUPLICATE_CONFIRM.value:
        names.extend(["resolve_duplicate_claim", "get_claim_status"])
    elif stage == ClaimStage.CONFIRMATION_READBACK.value:
        # Allow explicit submit (only after summary_read_back) OR editing fields (invalidates digest!)
        if state.get("summary_read_back") and state.get("confirmation_digest"):
            names.append("submit_claim")
        names.extend(["record_incident_details", "select_vehicle"])
    elif stage == ClaimStage.WRAP_UP.value:
        names.append("get_claim_status")

    seen: set[str] = set()
    ordered: list[ToolSpec] = []
    for n in names:
        if n not in seen and n in ALL_TOOL_SPECS:
            seen.add(n)
            ordered.append(ALL_TOOL_SPECS[n])
    return ordered


class StageGatedToolRegistry:
    """Executes tools with redundant Python guardrail enforcement and DB audit trails."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        verifier: VerificationService | None = None,
        rag: PolicyRAGService | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.verifier = verifier or VerificationService(settings)
        self.rag = rag or PolicyRAGService(
            gemini_api_key=settings.gemini_api_key,
            embedding_model=settings.embedding_model,
            enable_remote_embeddings=bool(settings.gemini_api_key),
        )

    async def execute(
        self,
        tool_name: str,
        args: dict[str, Any],
        state: ClaimAgentState,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Run `tool_name` if permitted. Returns (tool_result_dict, state_updates_dict)."""
        call_sid = state.get("call_sid", "unknown")
        caller_phone = state.get("caller_phone", "")
        allowed_names = {t.name for t in allowed_tools_for_state(state)}

        # Hard redundant Python gate (defense in depth!)
        if state.get("safety_status") == "unsafe":
            async with self.db.session() as sess:
                await log_guardrail_event(
                    sess,
                    call_sid,
                    "GR-01",
                    "blocked",
                    f"Blocked tool '{tool_name}' because safety_status is unsafe.",
                )
            raise GuardrailBlockedError(f"GR-01 blocked tool '{tool_name}' during emergency.")

        pre_auth_allowed = set(UNVERIFIED_TOOLS) | set(SAFETY_TRIAGE_TOOLS)
        if tool_name not in pre_auth_allowed and not state.get("is_verified", False):
            async with self.db.session() as sess:
                await log_guardrail_event(
                    sess,
                    call_sid,
                    "GR-02",
                    "blocked",
                    f"Blocked unverified call to '{tool_name}'.",
                )
            raise GuardrailBlockedError(f"GR-02 blocked unverified tool '{tool_name}'.")

        if tool_name not in pre_auth_allowed and not state.get("can_manage_claims", True):
            async with self.db.session() as sess:
                await log_guardrail_event(
                    sess,
                    call_sid,
                    "GR-02",
                    "blocked",
                    f"FR-17 blocked unauthorized role call to '{tool_name}'.",
                )
            raise GuardrailBlockedError(f"FR-17 blocked unauthorized tool '{tool_name}'.")

        if tool_name not in allowed_names:
            return (
                {
                    "ok": False,
                    "error": f"Tool '{tool_name}' is not allowed in stage '{state.get('stage')}'.",
                },
                {},
            )

        handler = getattr(self, f"_tool_{tool_name}", None)
        if handler is None:
            return {"ok": False, "error": f"Unknown tool '{tool_name}'."}, {}
        return await handler(args or {}, state, call_sid=call_sid, caller_phone=caller_phone)

    async def _tool_trigger_safety_escalation(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        reason = str(args.get("reason", "")).strip() or "Possible injury or physical danger reported."
        async with self.db.session() as sess:
            await log_guardrail_event(
                sess,
                call_sid,
                "GR-01",
                "escalated",
                f"LLM safety escalation triggered: {reason}",
            )
            await create_callback_request(
                sess,
                call_sid,
                caller_phone,
                reason="safety_escalation",
                notes=f"LLM-detected emergency: {reason}",
            )
        return (
            {"ok": True, "escalated": True, "reason": reason},
            {
                "safety_status": "unsafe",
                "stage": ClaimStage.SAFETY_ESCALATION.value,
                "forced_reply": (
                    "I'm so sorry someone may be hurt or in danger. "
                    "Please hang up and dial 9 1 1 right away so emergency responders can help you. "
                    "I've flagged this for a specialist callback once you are safe."
                ),
                "end_call": True,
            },
        )

    async def _tool_confirm_caller_safe(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        async with self.db.session() as sess:
            await log_guardrail_event(
                sess,
                call_sid,
                "GR-01",
                "passed",
                "Caller confirmed no injuries or immediate danger (semantic triage).",
            )

        is_verified = bool(state.get("is_verified", False))
        next_stage = (
            ClaimStage.POLICY_LOAD.value
            if is_verified
            else ClaimStage.IDENTITY_VERIFICATION.value
        )
        updates: dict[str, Any] = {
            "safety_status": "safe",
            "stage": next_stage,
        }
        result: dict[str, Any] = {
            "ok": True,
            "safety_status": "safe",
            "stage": next_stage,
            "otp_sent": bool(state.get("otp_sent", False)),
            "channel": "pin_fallback",
        }

        # Automatically trigger Twilio Verify SMS OTP in the same step when configured
        if (
            not is_verified
            and self.verifier.twilio_verify_configured
            and not state.get("otp_sent", False)
        ):
            otp_res = await self.verifier.send_otp(caller_phone)
            updates["otp_sent"] = otp_res.sent
            result["otp_sent"] = otp_res.sent
            result["channel"] = otp_res.channel
            result["note"] = otp_res.note

        return result, updates

    async def _tool_send_verification_otp(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if state.get("otp_sent", False):
            return (
                {
                    "ok": True,
                    "channel": "sms",
                    "sent": True,
                    "already_sent": True,
                    "note": "A verification code was already texted on this call — do not resend automatically.",
                    "demo_pin_hint": "Callers can say or press their 4-digit fallback PIN if SMS is unavailable.",
                },
                {"otp_sent": True},
            )
        res = await self.verifier.send_otp(caller_phone)
        return (
            {
                "ok": True,
                "channel": res.channel,
                "sent": res.sent,
                "note": res.note,
                "demo_pin_hint": "Callers can say or press their 4-digit fallback PIN if SMS is unavailable.",
            },
            {"otp_sent": res.sent},
        )

    async def _tool_verify_caller_code(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        code = str(args.get("code", ""))
        attempts = int(state.get("verification_attempts", 0))
        if attempts >= MAX_VERIFY_ATTEMPTS:
            return (
                {"ok": False, "verified": False, "locked": True},
                {"stage": ClaimStage.AUTH_FAILED_CALLBACK.value},
            )

        result = await self.verifier.check_code(
            caller_phone=caller_phone,
            raw_code=code,
            otp_was_sent=bool(state.get("otp_sent", False)),
        )
        if result.verified:
            async with self.db.session() as sess:
                await log_guardrail_event(
                    sess,
                    call_sid,
                    "GR-02",
                    "passed",
                    f"Caller verified via {result.method}.",
                )
            return (
                {"ok": True, "verified": True, "method": result.method},
                {
                    "is_verified": True,
                    "verification_method": result.method,
                    "stage": ClaimStage.POLICY_LOAD.value,
                },
            )

        new_attempts = attempts + 1
        updates: dict[str, Any] = {"verification_attempts": new_attempts}
        if new_attempts >= MAX_VERIFY_ATTEMPTS:
            async with self.db.session() as sess:
                await log_guardrail_event(
                    sess,
                    call_sid,
                    "GR-02",
                    "blocked",
                    f"Verification locked after {new_attempts} failed attempts.",
                )
                await create_callback_request(
                    sess,
                    call_sid,
                    caller_phone,
                    reason="auth_failed",
                    notes="Caller failed identity verification 3 consecutive times.",
                )
            updates["stage"] = ClaimStage.AUTH_FAILED_CALLBACK.value
            return (
                {
                    "ok": False,
                    "verified": False,
                    "locked": True,
                    "attempts": new_attempts,
                },
                updates,
            )

        return (
            {
                "ok": False,
                "verified": False,
                "locked": False,
                "attempts_remaining": MAX_VERIFY_ATTEMPTS - new_attempts,
            },
            updates,
        )

    async def _tool_get_policy_summary(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        async with self.db.session() as sess:
            ctx = await load_or_provision_caller_policy(sess, caller_phone)
            await log_guardrail_event(
                sess,
                call_sid,
                "GR-05",
                "passed",
                f"Structured SQL policy summary loaded for {ctx['policy_number']}.",
            )
        return {"ok": True, "policy": ctx}, {}

    async def _tool_search_policy_wording(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        query = str(args.get("query", "")).strip()
        policy_id = state.get("policy_id") or ""
        async with self.db.session() as sess:
            res = await self.rag.search_policy_wording(
                sess, policy_id=policy_id, query=query
            )
            await log_guardrail_event(
                sess,
                call_sid,
                "GR-05",
                "passed" if res["found"] else "enforced",
                f"Policy RAG query={query!r} status={res['status']}.",
            )
        return {"ok": True, **res}, {}

    async def _tool_get_claim_status(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        policy_id = state.get("policy_id") or ""
        requested_num = (args.get("claim_number") or "").strip().upper()
        async with self.db.session() as sess:
            claims = await list_policy_claims(sess, policy_id)

        if requested_num:
            matched = [c for c in claims if (c["claim_number"] or "").upper() == requested_num]
            if matched:
                return (
                    {"ok": True, "claims": matched},
                    {"stage": ClaimStage.WRAP_UP.value},
                )
            return (
                {
                    "ok": True,
                    "claims": claims,
                    "note": f"Claim {requested_num} was not found; returning all claims on policy.",
                },
                {},
            )

        updates = {"stage": ClaimStage.WRAP_UP.value} if claims else {}
        return {"ok": True, "claims": claims, "count": len(claims)}, updates

    async def _tool_resolve_draft_decision(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        decision = str(args.get("decision", "")).strip().lower()
        policy_id = state.get("policy_id") or ""

        if decision == "resume":
            async with self.db.session() as sess:
                draft = await find_open_draft(sess, policy_id)
                vehicles = await get_active_vehicles(sess, policy_id)
            if draft is None:
                return {"ok": False, "error": "No open draft found."}, {
                    "has_pending_draft": False
                }

            veh_name = None
            for v in vehicles:
                if v.vehicle_id == draft.vehicle_id:
                    veh_name = v.display_name
                    break

            updates: dict[str, Any] = {
                "has_pending_draft": False,
                "draft_claim_id": draft.claim_id,
                "selected_vehicle_id": draft.vehicle_id,
                "selected_vehicle_name": veh_name,
                "incident_type": draft.incident_type,
                "incident_date": draft.incident_date.isoformat() if draft.incident_date else None,
                "incident_time": draft.incident_time,
                "location": draft.location,
                "description": draft.description,
                "other_driver_involved": draft.other_driver_involved,
                "other_driver_info_collected": draft.other_driver_info_collected,
                "vehicle_drivable": draft.vehicle_drivable,
                "photo_evidence_status": draft.photo_evidence_status or "pending",
                "policy_in_force": draft.policy_in_force,
                "stage": (
                    ClaimStage.INCIDENT_INTAKE.value
                    if draft.vehicle_id or len(vehicles) <= 1
                    else ClaimStage.VEHICLE_SELECTION.value
                ),
            }
            return {"ok": True, "resumed_draft_id": draft.claim_id}, updates

        # Start fresh: clear draft pointer in current call state
        next_stage = (
            ClaimStage.VEHICLE_SELECTION.value
            if len(state.get("available_vehicles") or []) > 1
            else ClaimStage.INCIDENT_INTAKE.value
        )
        return (
            {"ok": True, "started_fresh": True},
            {
                "has_pending_draft": False,
                "draft_claim_id": None,
                "draft_summary_hint": None,
                "stage": next_stage,
            },
        )

    async def _tool_select_vehicle(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        query = str(args.get("vehicle_query", "")).strip()
        policy_id = state.get("policy_id") or ""
        async with self.db.session() as sess:
            vehicles = await get_active_vehicles(sess, policy_id)
            chosen = match_active_vehicle(vehicles, query)
            if chosen is None:
                return (
                    {
                        "ok": False,
                        "error": "Vehicle not found among active vehicles on this policy.",
                        "active_vehicles": [v.display_name for v in vehicles],
                    },
                    {},
                )
            await invalidate_call_digests(sess, call_sid)
            draft = await upsert_draft_claim(
                sess,
                policy_id=policy_id,
                caller_phone=caller_phone,
                call_sid=call_sid,
                draft_claim_id=state.get("draft_claim_id"),
                vehicle_id=chosen.vehicle_id,
            )

        updates: dict[str, Any] = {
            "selected_vehicle_id": chosen.vehicle_id,
            "selected_vehicle_name": chosen.display_name,
            "draft_claim_id": draft.claim_id,
            "confirmation_digest": None,
            "summary_read_back": False,
            "stage": ClaimStage.INCIDENT_INTAKE.value,
        }
        return {"ok": True, "selected_vehicle": chosen.display_name}, updates

    async def _tool_record_incident_details(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        policy_id = state.get("policy_id") or ""
        updates: dict[str, Any] = {}
        errors: list[str] = []

        if args.get("holder_name"):
            holder = str(args["holder_name"]).strip()
            if holder:
                updates["holder_name"] = holder

        parsed_date: date | None = None
        if args.get("incident_date"):
            parsed_date, err = parse_natural_date(str(args["incident_date"]))
            if err:
                errors.append(err)
            elif parsed_date is not None:
                updates["incident_date"] = parsed_date.isoformat()

        if args.get("incident_time"):
            updates["incident_time"] = str(args["incident_time"]).strip()
        if args.get("location"):
            updates["location"] = str(args["location"]).strip()
        if args.get("incident_type"):
            updates["incident_type"] = normalize_incident_type(str(args["incident_type"]))
        if args.get("description"):
            updates["description"] = str(args["description"]).strip()
            # Automatically classify incident_type from caller's spoken story so Elena
            # never has to ask an awkward form-style "what type of incident was it?" question.
            if not updates.get("incident_type") and not state.get("incident_type"):
                updates["incident_type"] = normalize_incident_type(updates["description"])
        if "other_driver_involved" in args and args["other_driver_involved"] is not None:
            updates["other_driver_involved"] = bool(args["other_driver_involved"])
        if (
            "other_driver_info_collected" in args
            and args["other_driver_info_collected"] is not None
        ):
            updates["other_driver_info_collected"] = bool(args["other_driver_info_collected"])
        if "vehicle_drivable" in args and args["vehicle_drivable"] is not None:
            updates["vehicle_drivable"] = bool(args["vehicle_drivable"])

        if errors and not updates:
            return {"ok": False, "errors": errors}, {}

        # Any incident field change invalidates prior GR-04 confirmation digests!
        effective_date_str = updates.get("incident_date") or state.get("incident_date")
        eff_date_obj = date.fromisoformat(effective_date_str) if effective_date_str else None

        async with self.db.session() as sess:
            if updates.get("holder_name"):
                await update_participant_name(
                    sess, policy_id, caller_phone, updates["holder_name"]
                )

            await invalidate_call_digests(sess, call_sid)

            # FR-16 deterministic policy-in-force check as soon as incident_date is known
            in_force: bool | None = state.get("policy_in_force")
            in_force_note: str | None = state.get("policy_in_force_note")
            if eff_date_obj is not None:
                policy = await get_policy_by_id(sess, policy_id)
                vehicles = await get_active_vehicles(sess, policy_id)
                sel_veh = next(
                    (v for v in vehicles if v.vehicle_id == state.get("selected_vehicle_id")),
                    vehicles[0] if len(vehicles) == 1 else None,
                )
                if policy is not None:
                    in_force, in_force_note = evaluate_policy_in_force(
                        policy, eff_date_obj, sel_veh
                    )
                    updates["policy_in_force"] = in_force
                    updates["policy_in_force_note"] = in_force_note

            draft = await upsert_draft_claim(
                sess,
                policy_id=policy_id,
                caller_phone=caller_phone,
                call_sid=call_sid,
                draft_claim_id=state.get("draft_claim_id"),
                vehicle_id=state.get("selected_vehicle_id"),
                incident_type=updates.get("incident_type", state.get("incident_type")),
                incident_date=eff_date_obj,
                incident_time=updates.get("incident_time", state.get("incident_time")),
                location=updates.get("location", state.get("location")),
                description=updates.get("description", state.get("description")),
                other_driver_involved=updates.get(
                    "other_driver_involved", state.get("other_driver_involved")
                ),
                other_driver_info_collected=updates.get(
                    "other_driver_info_collected", state.get("other_driver_info_collected")
                ),
                vehicle_drivable=updates.get("vehicle_drivable", state.get("vehicle_drivable")),
                photo_evidence_status=state.get("photo_evidence_status", "pending"),
                policy_in_force=in_force,
            )

        updates["draft_claim_id"] = draft.claim_id
        updates["confirmation_digest"] = None
        updates["summary_read_back"] = False
        updates["duplicate_checked"] = False
        if state.get("stage") == ClaimStage.CONFIRMATION_READBACK.value:
            updates["stage"] = ClaimStage.INCIDENT_INTAKE.value

        merged_state = {**state, **updates}
        remaining = missing_incident_fields(merged_state)
        return (
            {
                "ok": True,
                "saved_fields": list(updates.keys()),
                "next_field_to_ask": remaining[0] if remaining else None,
                "remaining_fields_count": len(remaining),
                "policy_in_force": updates.get("policy_in_force", state.get("policy_in_force")),
                "policy_in_force_note": updates.get(
                    "policy_in_force_note", state.get("policy_in_force_note")
                ),
                "warnings": errors,
            },
            updates,
        )

    async def _tool_record_photo_decision(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        updates = {
            "photo_evidence_status": "pending",
            "photo_decision_made": True,
        }
        return {"ok": True, "photo_evidence_status": "pending"}, updates

    async def _tool_resolve_duplicate_claim(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        decision = str(args.get("decision", "")).strip().lower()
        if decision == "same_incident":
            unattached_photos = 0
            draft_id = state.get("draft_claim_id")
            if draft_id:
                from sqlalchemy import func, select
                from app.db.models import PhotoEvidence

                async with self.db.session() as sess:
                    unattached_photos = int(
                        (
                            await sess.execute(
                                select(func.count(PhotoEvidence.photo_id)).where(
                                    PhotoEvidence.claim_id == draft_id
                                )
                            )
                        ).scalar_one()
                        or 0
                    )
                    if unattached_photos > 0:
                        await log_guardrail_event(
                            sess,
                            call_sid,
                            "GR-03",
                            "enforced",
                            f"Kept existing duplicate claim read-only; {unattached_photos} draft photo(s) not auto-transferred.",
                            claim_id=draft_id,
                        )
            result_payload: dict[str, Any] = {
                "ok": True,
                "action": "stopped_duplicate",
                "existing_claims": state.get("potential_duplicates") or [],
                "unattached_draft_photos": unattached_photos,
            }
            if unattached_photos > 0:
                result_payload["note"] = (
                    "Existing duplicate claim was kept read-only. Inform the caller that photos texted "
                    "on this call were NOT automatically moved onto the existing claim, and they can text "
                    "photos with the existing claim number if they want to add them."
                )
            return (
                result_payload,
                {"stage": ClaimStage.WRAP_UP.value},
            )
        return (
            {"ok": True, "action": "proceed_as_separate_incident"},
            {"duplicate_confirmed_separate": True},
        )

    async def _tool_submit_claim(
        self, args: dict[str, Any], state: ClaimAgentState, *, call_sid: str, caller_phone: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        caller_confirmed = str(args.get("caller_confirmed", "not_confirmed")).strip()
        if caller_confirmed != "explicit_yes":
            async with self.db.session() as sess:
                await log_guardrail_event(
                    sess,
                    call_sid,
                    "GR-04",
                    "blocked",
                    "Blocked submit_claim because caller_confirmed != explicit_yes.",
                )
            return {
                "ok": False,
                "error": "Caller has not given explicit confirmation yet. Ask clearly before submitting.",
            }, {}

        policy_id = state.get("policy_id") or ""
        vehicle_id = state.get("selected_vehicle_id") or ""
        digest_hash = state.get("confirmation_digest") or ""

        payload = build_canonical_summary_payload(
            policy_id=policy_id,
            vehicle_id=vehicle_id,
            incident_type=str(state.get("incident_type") or ""),
            incident_date=str(state.get("incident_date") or ""),
            incident_time=str(state.get("incident_time") or "unknown"),
            location=str(state.get("location") or ""),
            description=str(state.get("description") or ""),
            other_driver_involved=bool(state.get("other_driver_involved")),
            vehicle_drivable=bool(state.get("vehicle_drivable")),
            photo_evidence_status=str(state.get("photo_evidence_status") or "pending"),
        )

        async with self.db.session() as sess:
            policy = await get_policy_by_id(sess, policy_id)
            vehicles = await get_active_vehicles(sess, policy_id)
            vehicle = next((v for v in vehicles if v.vehicle_id == vehicle_id), None)
            if policy is None or vehicle is None:
                return {"ok": False, "error": "Verified policy or vehicle missing."}, {}

            claim, err = await submit_verified_claim(
                sess,
                call_sid=call_sid,
                caller_phone=caller_phone,
                policy=policy,
                vehicle=vehicle,
                payload=payload,
                digest_hash=digest_hash,
                caller_confirmed=caller_confirmed,
                draft_claim_id=state.get("draft_claim_id"),
                other_driver_info_collected=state.get("other_driver_info_collected"),
            )
            if err or claim is None:
                await log_guardrail_event(
                    sess,
                    call_sid,
                    "GR-04",
                    "blocked",
                    f"Blocked submit_claim: {err}",
                )
                return {"ok": False, "error": err or "Submission blocked."}, {}

            await log_guardrail_event(
                sess,
                call_sid,
                "GR-04",
                "passed",
                f"Submitted {claim.claim_number} (status={claim.status}, policy_in_force={claim.policy_in_force}).",
                claim_id=claim.claim_id,
            )

        spoken_num = format_spoken_claim_number(claim.claim_number or "")
        updates = {
            "submitted_claim_id": claim.claim_id,
            "submitted_claim_number": claim.claim_number,
            "submitted_claim_status": claim.status,
            "confirmation_digest": None,
            "draft_claim_id": None,
            "stage": ClaimStage.WRAP_UP.value,
        }
        return (
            {
                "ok": True,
                "claim_number": claim.claim_number,
                "spoken_claim_number": spoken_num,
                "status": claim.status,
                "policy_in_force": claim.policy_in_force,
                "note": (
                    "Policy dates require adjuster review — do NOT approve or deny coverage."
                    if claim.status == "coverage_review"
                    else "Claim submitted for adjuster review."
                ),
            },
            updates,
        )

    async def prepare_server_summary_digest(
        self,
        state: ClaimAgentState,
    ) -> tuple[str, str]:
        """Compute canonical GR-04 digest and crisp spoken summary from server-held facts."""
        policy_id = state.get("policy_id") or ""
        vehicle_id = state.get("selected_vehicle_id") or ""
        payload = build_canonical_summary_payload(
            policy_id=policy_id,
            vehicle_id=vehicle_id,
            incident_type=str(state.get("incident_type") or "other"),
            incident_date=str(state.get("incident_date") or ""),
            incident_time=str(state.get("incident_time") or "unknown"),
            location=str(state.get("location") or ""),
            description=str(state.get("description") or ""),
            other_driver_involved=bool(state.get("other_driver_involved")),
            vehicle_drivable=bool(state.get("vehicle_drivable")),
            photo_evidence_status=str(state.get("photo_evidence_status") or "pending"),
        )
        async with self.db.session() as sess:
            digest_hash, _exp = await create_confirmation_digest(
                sess,
                call_sid=state.get("call_sid", "unknown"),
                policy_id=policy_id,
                payload=payload,
            )

        veh = state.get("selected_vehicle_name") or "your covered vehicle"
        inc_type = payload["incident_type"].replace("_", " ")
        drivable_str = "drivable" if payload["vehicle_drivable"] else "not drivable"
        other_str = (
            "another driver was involved"
            if payload["other_driver_involved"]
            else "no other driver was involved"
        )
        photo_str = (
            "damage photos attached"
            if payload["photo_evidence_status"] == "attached"
            else "damage photos marked pending"
        )
        summary = (
            f"{veh}, {inc_type} on {payload['incident_date']} at {payload['incident_time']} "
            f"near {payload['location']} ({payload['description']}), no injuries, {other_str}, "
            f"vehicle is {drivable_str}, {photo_str}"
        )
        if state.get("policy_in_force") is False:
            summary += "; flagged for adjuster coverage-date review"
        return digest_hash, summary

    async def check_duplicates_for_state(
        self, state: ClaimAgentState
    ) -> list[dict[str, Any]]:
        policy_id = state.get("policy_id") or ""
        inc_date_str = state.get("incident_date")
        if not policy_id or not inc_date_str:
            return []
        async with self.db.session() as sess:
            return await find_potential_duplicates(
                sess,
                policy_id=policy_id,
                incident_date=date.fromisoformat(inc_date_str),
                location=str(state.get("location") or ""),
                incident_type=str(state.get("incident_type") or "other"),
            )
