"""Guardrail audit logging and human callback persistence."""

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
