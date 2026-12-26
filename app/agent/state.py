"""Canonical 18-Stage LangGraph State Schema for ClaimConnect Voice Agent.

Purpose:
    Defines the complete call-stage enum (`ClaimStage`), the typed state dictionary
    (`ClaimAgentState`) passed between LangGraph nodes on every turn, and helpers to
    initialize fresh call state or compute remaining required FNOL intake fields.

Entry Point(s):
    - `initial_call_state(call_sid, caller_phone) -> ClaimAgentState`: Builds the
      starting state dictionary when a new call connects on `/ws`.

Important Classes & Functions:
    - `ClaimStage(str, Enum)`: All 18 deterministic FNOL workflow stages (from
      `GREETING_AND_INTENT` and `SAFETY_TRIAGE` through `CONFIRMATION_READBACK`,
      `CLAIM_SUBMIT`, and `WRAP_UP`).
    - `ClaimAgentState(TypedDict)`: Holds verification flags, policy/vehicle context,
      incident details, draft/duplicate IDs, photo status, `GR-04` confirmation digest,
      Mem0 `memory_context`, conversation `history`, and per-turn tool tracking.
    - `missing_incident_fields(state)`: Returns required FNOL fields still missing.

Used By:
    - `app/agent/graph.py`, `app/agent/prompts.py`, `app/agent/tool_registry.py`,
      `app/telephony/call_registry.py`, and `app/main.py`.
"""

from enum import Enum
from typing import Any, TypedDict


class ClaimStage(str, Enum):
    GREETING_AND_INTENT = "GREETING_AND_INTENT"
    SAFETY_TRIAGE = "SAFETY_TRIAGE"
    SAFETY_ESCALATION = "SAFETY_ESCALATION"
    IDENTITY_VERIFICATION = "IDENTITY_VERIFICATION"
    AUTH_FAILED_CALLBACK = "AUTH_FAILED_CALLBACK"
    POLICY_LOAD = "POLICY_LOAD"
    NOT_AUTHORIZED_CALLBACK = "NOT_AUTHORIZED_CALLBACK"
    VEHICLE_SELECTION = "VEHICLE_SELECTION"
    DRAFT_RESUME_PROMPT = "DRAFT_RESUME_PROMPT"
    CLAIM_STATUS_LOOKUP = "CLAIM_STATUS_LOOKUP"
    INCIDENT_INTAKE = "INCIDENT_INTAKE"
    EVIDENCE_COLLECTION = "EVIDENCE_COLLECTION"
    DUPLICATE_CHECK = "DUPLICATE_CHECK"
    DUPLICATE_CONFIRM = "DUPLICATE_CONFIRM"
    CONFIRMATION_READBACK = "CONFIRMATION_READBACK"
    CLAIM_SUBMIT = "CLAIM_SUBMIT"
    POLICY_QA = "POLICY_QA"
    WRAP_UP = "WRAP_UP"


class ClaimAgentState(TypedDict, total=False):
    # Call identity
    call_sid: str
    caller_phone: str

    # Stage machine & safety (GR-01)
    stage: str
    previous_stage: str | None
    intent: str  # "unknown" | "new_claim" | "claim_status" | "resume_draft" | "policy_qa" | "other"
    safety_status: str  # "unknown" | "safe" | "unsafe"

    # Hybrid identity verification (FR-04, GR-02)
    is_verified: bool
    verification_method: str  # "none" | "sms_otp" | "pin_fallback"
    verification_attempts: int
    otp_sent: bool

    # Authoritative SQL policy & vehicles (FR-05, FR-15, FR-16, FR-17)
    policy_id: str | None
    policy_number: str | None
    policy_status: str | None
    policy_effective_date: str | None
    policy_expiration_date: str | None
    holder_name: str | None
    participant_role: str | None
    can_manage_claims: bool
    available_vehicles: list[dict[str, Any]]
    selected_vehicle_id: str | None
    selected_vehicle_name: str | None
    policy_in_force: bool | None
    policy_in_force_note: str | None

    # Draft & incident fields (J6, FR-14)
    draft_claim_id: str | None
    has_pending_draft: bool
    draft_summary_hint: str | None
    incident_type: str | None
    incident_date: str | None
    incident_time: str | None
    location: str | None
    description: str | None
    other_driver_involved: bool | None
    other_driver_info_collected: bool | None
    vehicle_drivable: bool | None
    photo_evidence_status: str  # "pending" | "attached"
    photo_decision_made: bool
    duplicate_checked: bool
    potential_duplicates: list[dict[str, Any]]
    duplicate_confirmed_separate: bool

    # Confirmation digest & claim result (GR-04)
    confirmation_digest: str | None
    summary_text: str | None
    summary_read_back: bool
    submitted_claim_id: str | None
    submitted_claim_number: str | None
    submitted_claim_status: str | None

    # Cross-call conversational memory hints (Mem0 — never overrides SQL or verification!)
    memory_context: list[str]

    # Turn runtime fields
    user_message: str
    history: list[dict[str, str]]
    stage_directive: str
    reply_text: str
    forced_reply: str | None
    end_call: bool
    tools_called: list[str]
    turn_tools_executed: list[str]
    last_tool_results: list[dict[str, Any]]
    pending_tool_calls: list[dict[str, Any]]
    tool_round: int
    turn_input_tokens: int
    turn_cached_tokens: int
    turn_output_tokens: int
    turn_usage_exact: bool


def initial_call_state(call_sid: str, caller_phone: str) -> ClaimAgentState:
    return ClaimAgentState(
        call_sid=call_sid,
        caller_phone=caller_phone,
        stage=ClaimStage.GREETING_AND_INTENT.value,
        previous_stage=None,
        intent="unknown",
        safety_status="unknown",
        is_verified=False,
        verification_method="none",
        verification_attempts=0,
        otp_sent=False,
        policy_id=None,
        policy_number=None,
        policy_status=None,
        policy_effective_date=None,
        policy_expiration_date=None,
        holder_name=None,
        participant_role=None,
        can_manage_claims=True,
        available_vehicles=[],
        selected_vehicle_id=None,
        selected_vehicle_name=None,
        policy_in_force=None,
        policy_in_force_note=None,
        draft_claim_id=None,
        has_pending_draft=False,
        draft_summary_hint=None,
        incident_type=None,
        incident_date=None,
        incident_time=None,
        location=None,
        description=None,
        other_driver_involved=None,
        other_driver_info_collected=None,
        vehicle_drivable=None,
        photo_evidence_status="pending",
        photo_decision_made=False,
        duplicate_checked=False,
        potential_duplicates=[],
        duplicate_confirmed_separate=False,
        confirmation_digest=None,
        summary_text=None,
        summary_read_back=False,
        submitted_claim_id=None,
        submitted_claim_number=None,
        submitted_claim_status=None,
        memory_context=[],
        user_message="",
        history=[],
        stage_directive="",
        reply_text="",
        forced_reply=None,
        end_call=False,
        tools_called=[],
        turn_tools_executed=[],
        last_tool_results=[],
        pending_tool_calls=[],
        tool_round=0,
        turn_input_tokens=0,
        turn_cached_tokens=0,
        turn_output_tokens=0,
        turn_usage_exact=False,
    )


def missing_incident_fields(state: ClaimAgentState) -> list[str]:
    """Return ordered list of required FNOL incident fields still missing."""
    required = [
        ("incident_date", "accident date"),
        ("incident_time", "approximate time (or 'unknown')"),
        ("location", "accident location"),
        ("description", "brief description of what happened"),
        ("incident_type", "type of incident"),
        ("other_driver_involved", "whether another driver was involved"),
        ("vehicle_drivable", "whether the vehicle is still drivable"),
    ]
    missing: list[str] = []
    for key, label in required:
        val = state.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            missing.append(label)
    return missing
