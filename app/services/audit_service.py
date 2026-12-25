"""Compliance Audit Logging & Human Callback Persistence Service.

Purpose:
    Provides clean database write helpers to record deterministic `GR-01`–`GR-05`
    guardrail audit events (visible on the Live Adjuster Dashboard) and persist
    callback requests when a caller hits auth lockout, unauthorized role, or safety
    escalation.

Entry Point(s):
    - `log_guardrail_event(session, call_sid, guardrail_id, outcome, summary, claim_id=None)`
    - `create_callback_request(session, call_sid, caller_phone, reason, notes)`

Used By:
    - `app/agent/tool_registry.py`, `app/agent/graph.py`, and
      `app/telephony/mms_routes.py`.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CallbackRequest, GuardrailAuditEvent
from app.db.seed import normalize_phone


async def log_guardrail_event(
    session: AsyncSession,
    call_sid: str,
    guardrail_id: str,
    outcome: str,
    summary: str,
    claim_id: str | None = None,
) -> GuardrailAuditEvent:
    event = GuardrailAuditEvent(
        call_sid=call_sid,
        claim_id=claim_id,
        guardrail_id=guardrail_id,
        outcome=outcome,
        summary=summary[:512],
    )
    session.add(event)
    await session.flush()
    return event


async def create_callback_request(
    session: AsyncSession,
    call_sid: str,
    caller_phone: str,
    reason: str,
    notes: str = "",
) -> CallbackRequest:
    cb = CallbackRequest(
        call_sid=call_sid,
        caller_phone=normalize_phone(caller_phone),
        reason=reason,
        notes=notes[:512],
    )
    session.add(cb)
    await session.flush()
    return cb
