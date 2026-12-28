"""In-Memory Active Call Directory Bridging `/ws` Voice, `/mms` Photos & Dashboard.

Purpose:
    Tracks all currently active Conversation Relay calls inside the FastAPI process
    so separate HTTP endpoints (`POST /mms`, `/api/*`) can locate a live call by
    phone number or `call_sid`, inject photo context into its shared LangGraph state,
    and push spoken TTS updates straight down the open WebSocket.

Entry Point(s):
    - `ActiveCallRegistry`: Process-wide registry accessed via `app/main.py`
      (`_get_call_registry()`).

Important Classes & Methods:
    - `LiveCallSession`: Per-call runtime handle holding `call_sid`, normalized phone,
      shared `state`, rolling `transcript`/`photos`, and WebSocket/silence callbacks
      (`send_text`, `cancel_silence`, `arm_silence`, `to_dashboard_dict()`).
    - `ActiveCallRegistry`: `register()`, `unregister()`, `get_by_sid()`,
      `get_by_phone()`, `list_active()`, `clear()`.

Used By:
    - `app/main.py`, `app/telephony/mms_routes.py`, and `app/api/dashboard_routes.py`.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.agent.state import ClaimAgentState
from app.db.seed import mask_phone, normalize_phone

INTAKE_SUBSTEP_FIELDS: tuple[tuple[str, str], ...] = (
    ("incident_date", "When"),
    ("incident_time", "Time"),
    ("location", "Where"),
    ("description", "What Happened"),
    ("other_driver_involved", "Other Driver"),
    ("vehicle_drivable", "Drivable?"),
)


def build_intake_substeps(state: ClaimAgentState) -> list[dict[str, Any]]:
    """Compute live per-field sub-stage progress for the Dashboard Intake row."""
    stage = state.get("stage", "GREETING_AND_INTENT")
    in_intake = stage == "INCIDENT_INTAKE"
    found_active = False
    substeps: list[dict[str, Any]] = []
    for key, label in INTAKE_SUBSTEP_FIELDS:
        val = state.get(key)
        filled = val is not None and (not isinstance(val, str) or bool(val.strip()))
        if filled:
            status = "done"
        elif in_intake and not found_active:
            status = "active"
            found_active = True
        else:
            status = "pending"
        preview = None
        if filled:
            if isinstance(val, bool):
                preview = "Yes" if val else "No"
            else:
                preview = str(val).strip()[:48]
        substeps.append(
            {"key": key, "label": label, "status": status, "preview": preview}
        )
    return substeps


@dataclass
class LiveCallSession:
    """In-memory handle for an active Conversation Relay voice session."""

    call_sid: str
    caller_phone: str  # Normalized E.164
    state: ClaimAgentState
    send_text: Callable[[str], Awaitable[None]]
    cancel_silence: Callable[[], None]
    arm_silence: Callable[[bool, str], None]
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    transcript: list[dict[str, Any]] = field(default_factory=list)
    photos: list[dict[str, Any]] = field(default_factory=list)
    caller_preview: dict[str, Any] = field(default_factory=dict)
    state_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    record_vision: Callable[[str, int, int, int], Awaitable[None]] | None = None

    def to_dashboard_dict(self) -> dict[str, Any]:
        return {
            "call_sid": self.call_sid,
            "caller_phone_masked": mask_phone(self.caller_phone),
            "stage": self.state.get("stage", "GREETING_AND_INTENT"),
            "intent": self.state.get("intent", "unknown"),
            "safety_status": self.state.get("safety_status", "unknown"),
            "is_verified": bool(self.state.get("is_verified", False)),
            "verification_method": self.state.get("verification_method", "none"),
            "holder_name": self.state.get("holder_name"),
            "policy_number": self.state.get("policy_number"),
            "selected_vehicle_name": self.state.get("selected_vehicle_name"),
            "intake_substeps": build_intake_substeps(self.state),
            "caller_preview": dict(self.caller_preview),
            "photo_count": len(self.photos),
            "photos": list(self.photos[-5:]),
            "transcript": list(self.transcript[-16:]),
            "started_at": self.started_at.isoformat(),
        }


class ActiveCallRegistry:
    """Thread/async-safe registry mapping normalized E.164 phone and CallSid to live calls."""

    def __init__(self) -> None:
        self._by_sid: dict[str, LiveCallSession] = {}
        self._by_phone: dict[str, str] = {}  # normalized phone -> call_sid

    def register(self, session: LiveCallSession) -> None:
        phone = normalize_phone(session.caller_phone)
        session.caller_phone = phone
        self._by_sid[session.call_sid] = session
        if phone:
            self._by_phone[phone] = session.call_sid

    def unregister(self, call_sid: str) -> LiveCallSession | None:
        session = self._by_sid.pop(call_sid, None)
        if session and session.caller_phone:
            if self._by_phone.get(session.caller_phone) == call_sid:
                self._by_phone.pop(session.caller_phone, None)
        return session

    def get_by_sid(self, call_sid: str) -> LiveCallSession | None:
        return self._by_sid.get(call_sid)

    def get_by_phone(self, phone: str) -> LiveCallSession | None:
        normalized = normalize_phone(phone)
        sid = self._by_phone.get(normalized)
        return self._by_sid.get(sid) if sid else None

    def list_active(self) -> list[LiveCallSession]:
        return list(self._by_sid.values())

    def clear(self) -> None:
        self._by_sid.clear()
        self._by_phone.clear()
