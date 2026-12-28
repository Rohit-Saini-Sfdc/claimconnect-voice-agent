"""Live Dashboard SSE EventBus & Per-Call Telemetry / Cost Collector (`DR-01`, `DR-07`).

Purpose:
    Handles two real-time observability responsibilities: (1) fanning out live call,
    photo, claim, and metric events to connected Adjuster Dashboard browsers over
    Server-Sent Events (SSE), and (2) tracking per-call TTFT latency, interruptions,
    tool success/failure counts, token estimates, and USD cost in `CallTelemetry`.

Entry Point(s):
    - `DashboardEventBus` (`publish`, `subscribe`): In-memory async pub/sub powering
      `GET /api/events/stream`.
    - `CallMetricsTracker`: Per-call accumulator instantiated on `/ws` `setup`.

Important Functions & Methods:
    - `estimate_cost_usd()` / `estimate_tokens_from_text()`: Computes per-call cost
      from `MODEL_PRICING_PER_1M` rates.
    - `CallMetricsTracker.record_turn()` / `record_interruption()` / `persist(db)`:
      Updates rolling metrics and upserts `CallTelemetry` rows in DB.
    - `list_recent_telemetry(session)`: Queries recent call metrics for Dashboard `DR-07`.

Used By:
    - `app/main.py`, `app/telephony/mms_routes.py`, and `app/api/dashboard_routes.py`.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import time
from typing import Any

from sqlalchemy import desc, select

from app.db.database import Database
from app.db.models import CallbackRequest, CallTelemetry, Claim
from app.db.seed import mask_phone

_CALLBACK_REASON_LABELS: dict[str, str] = {
    "safety_escalation": "Safety Escalation",
    "auth_failed": "Auth Callback",
    "not_authorized": "Not Authorized",
}


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _resolve_call_outcome(
    call_sid: str,
    is_active: bool,
    claim_num_by_sid: dict[str, str],
    draft_sids: set[str],
    callback_reason_by_sid: dict[str, str],
) -> tuple[str | None, str]:
    claim_num = claim_num_by_sid.get(call_sid)
    if claim_num:
        return claim_num, claim_num
    cb_reason = callback_reason_by_sid.get(call_sid)
    if cb_reason:
        return None, _CALLBACK_REASON_LABELS.get(
            cb_reason, cb_reason.replace("_", " ").title()
        )
    if call_sid in draft_sids:
        return None, "Draft Saved"
    if is_active:
        return None, "In Progress"
    return None, "Status / Inquiry"

# Approximate per-1M token pricing (USD) for dashboard cost estimation (not a billing statement).
MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "gemini-3.1-flash-lite": {"input": 0.075, "cached": 0.018, "output": 0.30},
    "gemini-3.5-flash-lite": {"input": 0.10, "cached": 0.025, "output": 0.40},
    "gemini-4-hydrogen": {"input": 0.15, "cached": 0.0375, "output": 0.60},
    "gemini-4-neon": {"input": 1.25, "cached": 0.31, "output": 5.00},
    "gpt-6-luna": {"input": 0.10, "cached": 0.01, "output": 0.50},
    "gpt-4.1-mini": {"input": 0.40, "cached": 0.10, "output": 1.60},
    "gpt-4.1": {"input": 2.00, "cached": 0.50, "output": 8.00},
    "claude-sonnet-4-20250514": {"input": 3.00, "cached": 0.30, "output": 15.00},
}


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
) -> float:
    rates = MODEL_PRICING_PER_1M.get(
        model, {"input": 0.10, "cached": 0.025, "output": 0.40}
    )
    uncached = max(0, input_tokens - cached_tokens)
    cost = (
        (uncached * rates["input"])
        + (cached_tokens * rates["cached"])
        + (output_tokens * rates["output"])
    ) / 1_000_000.0
    return round(cost, 6)


def estimate_tokens_from_text(text: str) -> int:
    cleaned = (text or "").strip()
    if not cleaned:
        return 0
    return max(1, len(cleaned) // 4)


class DashboardEventBus:
    """In-memory pub/sub fan-out feeding SSE /api/events/stream in <500ms."""

    def __init__(self, max_queue_size: int = 100) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._max_queue_size = max_queue_size

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        envelope = {
            "type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for q in list(self._subscribers):
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(envelope)
            except Exception:
                stale.append(q)
        for q in stale:
            self._subscribers.discard(q)

    async def subscribe(self) -> AsyncIterator[str]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(q)
        try:
            yield f"event: connected\ndata: {json.dumps({'status': 'connected'})}\n\n"
            while True:
                try:
                    envelope = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield (
                        f"event: {envelope['type']}\n"
                        f"data: {json.dumps(envelope)}\n\n"
                    )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self._subscribers.discard(q)


@dataclass
class CallMetricsTracker:
    """Tracks live per-call latency, interruptions, tools, tokens, and estimated cost (DR-07)."""

    call_sid: str
    caller_phone: str
    provider: str
    model: str
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started_mono: float = field(default_factory=time.perf_counter)
    ttft_samples_ms: list[float] = field(default_factory=list)
    responses_completed: int = 0
    responses_interrupted: int = 0
    tools_succeeded: int = 0
    tools_failed: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    vision_calls: int = 0
    vision_input_tokens: int = 0
    vision_output_tokens: int = 0
    vision_cost_usd: float = 0.0
    claim_created: bool = False
    langsmith_run_url: str | None = None

    def record_turn(
        self,
        *,
        ttft_ms: float,
        input_chars: int,
        output_text: str,
        tool_results: list[dict[str, Any]],
        input_tokens: int | None = None,
        cached_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        self.responses_completed += 1
        if ttft_ms > 0:
            self.ttft_samples_ms.append(ttft_ms)
        if input_tokens is not None and output_tokens is not None:
            self.input_tokens += max(0, int(input_tokens))
            self.cached_tokens += max(0, int(cached_tokens or 0))
            self.output_tokens += max(0, int(output_tokens))
        else:
            self.input_tokens += max(1, input_chars // 4)
            self.output_tokens += estimate_tokens_from_text(output_text)
        for r in tool_results:
            res = r.get("result") or {}
            if res.get("ok") is False:
                self.tools_failed += 1
            else:
                self.tools_succeeded += 1

    def record_vision(
        self,
        *,
        model: str,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        self.vision_calls += 1
        in_tok = max(0, int(input_tokens))
        c_tok = max(0, int(cached_tokens))
        out_tok = max(0, int(output_tokens))
        self.vision_input_tokens += in_tok
        self.vision_output_tokens += out_tok
        self.vision_cost_usd = round(
            self.vision_cost_usd + estimate_cost_usd(model, in_tok, c_tok, out_tok),
            6,
        )

    def record_interruption(self) -> None:
        self.responses_interrupted += 1

    @property
    def duration_sec(self) -> float:
        return round(max(0.0, time.perf_counter() - self.started_mono), 1)

    @property
    def ttft_avg_ms(self) -> float:
        if not self.ttft_samples_ms:
            return 0.0
        return round(sum(self.ttft_samples_ms) / len(self.ttft_samples_ms), 1)

    @property
    def voice_cost_usd(self) -> float:
        return estimate_cost_usd(
            self.model, self.input_tokens, self.cached_tokens, self.output_tokens
        )

    @property
    def estimated_cost_usd(self) -> float:
        return round(self.voice_cost_usd + self.vision_cost_usd, 6)

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.vision_input_tokens
            + self.vision_output_tokens
        )

    @property
    def cached_pct(self) -> float:
        if self.input_tokens <= 0:
            return 0.0
        return round((self.cached_tokens / self.input_tokens) * 100.0, 1)

    def to_dict(self, ended: bool = False) -> dict[str, Any]:
        return {
            "call_sid": self.call_sid,
            "caller_phone_masked": mask_phone(self.caller_phone),
            "provider": self.provider,
            "model": self.model,
            "started_at": _iso_utc(self.started_at),
            "ended_at": _iso_utc(datetime.now(timezone.utc)) if ended else None,
            "duration_sec": self.duration_sec,
            "ttft_avg_ms": self.ttft_avg_ms,
            "last_ttft_ms": round(self.ttft_samples_ms[-1], 1) if self.ttft_samples_ms else 0.0,
            "responses_completed": self.responses_completed,
            "responses_interrupted": self.responses_interrupted,
            "total_responses": self.responses_completed + self.responses_interrupted,
            "tools_succeeded": self.tools_succeeded,
            "tools_failed": self.tools_failed,
            "input_tokens": self.input_tokens,
            "cached_tokens": self.cached_tokens,
            "cached_pct": self.cached_pct,
            "output_tokens": self.output_tokens,
            "vision_calls": self.vision_calls,
            "vision_input_tokens": self.vision_input_tokens,
            "vision_output_tokens": self.vision_output_tokens,
            "vision_total_tokens": self.vision_input_tokens + self.vision_output_tokens,
            "vision_cost_usd": self.vision_cost_usd,
            "total_tokens": self.total_tokens,
            "claim_created": self.claim_created,
            "estimated_cost_usd": self.estimated_cost_usd,
            "langsmith_run_url": self.langsmith_run_url,
        }

    async def persist(self, db: Database, ended: bool = False) -> None:
        now = datetime.now(timezone.utc)
        async with db.session() as sess:
            row = (
                await sess.execute(
                    select(CallTelemetry).where(CallTelemetry.call_sid == self.call_sid)
                )
            ).scalar_one_or_none()
            if row is None:
                row = CallTelemetry(
                    call_sid=self.call_sid,
                    caller_phone_masked=mask_phone(self.caller_phone),
                    provider=self.provider,
                    model=self.model,
                    started_at=self.started_at,
                )
                sess.add(row)
            row.duration_sec = self.duration_sec
            row.ttft_avg_ms = self.ttft_avg_ms
            row.responses_completed = self.responses_completed
            row.responses_interrupted = self.responses_interrupted
            row.tools_succeeded = self.tools_succeeded
            row.tools_failed = self.tools_failed
            row.input_tokens = self.input_tokens
            row.cached_tokens = self.cached_tokens
            row.output_tokens = self.output_tokens
            row.vision_calls = self.vision_calls
            row.vision_input_tokens = self.vision_input_tokens
            row.vision_output_tokens = self.vision_output_tokens
            row.vision_cost_usd = self.vision_cost_usd
            row.estimated_cost_usd = self.estimated_cost_usd
            row.langsmith_run_url = self.langsmith_run_url
            if ended:
                row.ended_at = now
            await sess.flush()


async def list_recent_telemetry(
    db: Database,
    limit: int = 20,
    active_call_sids: set[str] | None = None,
) -> list[dict[str, Any]]:
    async with db.session() as sess:
        rows = (
            await sess.execute(
                select(CallTelemetry).order_by(desc(CallTelemetry.started_at)).limit(limit)
            )
        ).scalars().all()
        call_sids = [r.call_sid for r in rows]
        claim_num_by_sid: dict[str, str] = {}
        draft_sids: set[str] = set()
        callback_reason_by_sid: dict[str, str] = {}
        if call_sids:
            claim_rows = (
                await sess.execute(
                    select(Claim.call_sid, Claim.claim_number, Claim.status)
                    .where(Claim.call_sid.in_(call_sids))
                    .order_by(desc(Claim.updated_at))
                )
            ).all()
            for sid, claim_num, status in claim_rows:
                if claim_num and sid not in claim_num_by_sid:
                    claim_num_by_sid[sid] = claim_num
                elif status == "draft":
                    draft_sids.add(sid)

            cb_rows = (
                await sess.execute(
                    select(CallbackRequest.call_sid, CallbackRequest.reason)
                    .where(CallbackRequest.call_sid.in_(call_sids))
                    .order_by(desc(CallbackRequest.created_at))
                )
            ).all()
            for sid, reason in cb_rows:
                if sid not in callback_reason_by_sid and reason:
                    callback_reason_by_sid[sid] = reason

    result: list[dict[str, Any]] = []
    for r in rows:
        is_active = (
            r.call_sid in active_call_sids
            if active_call_sids is not None
            else (r.ended_at is None)
        )
        claim_num, call_outcome = _resolve_call_outcome(
            r.call_sid,
            is_active,
            claim_num_by_sid,
            draft_sids,
            callback_reason_by_sid,
        )
        completed = r.responses_completed or 0
        interrupted = r.responses_interrupted or 0
        v_calls = r.vision_calls or 0
        v_in = r.vision_input_tokens or 0
        v_out = r.vision_output_tokens or 0
        v_cost = round(float(r.vision_cost_usd or 0.0), 6)
        result.append(
            {
                "call_sid": r.call_sid,
                "caller_phone_masked": r.caller_phone_masked,
                "provider": r.provider,
                "model": r.model,
                "started_at": _iso_utc(r.started_at),
                "ended_at": _iso_utc(r.ended_at),
                "in_progress": is_active,
                "duration_sec": r.duration_sec,
                "ttft_avg_ms": r.ttft_avg_ms,
                "responses_completed": completed,
                "responses_interrupted": interrupted,
                "total_responses": completed + interrupted,
                "tools_succeeded": r.tools_succeeded,
                "tools_failed": r.tools_failed,
                "input_tokens": r.input_tokens,
                "cached_tokens": r.cached_tokens,
                "cached_pct": round((r.cached_tokens / r.input_tokens) * 100.0, 1)
                if (r.input_tokens or 0) > 0
                else 0.0,
                "output_tokens": r.output_tokens,
                "vision_calls": v_calls,
                "vision_input_tokens": v_in,
                "vision_output_tokens": v_out,
                "vision_total_tokens": v_in + v_out,
                "vision_cost_usd": v_cost,
                "total_tokens": (r.input_tokens or 0) + (r.output_tokens or 0) + v_in + v_out,
                "claim_created": claim_num is not None,
                "claim_number": claim_num,
                "call_outcome": call_outcome,
                "estimated_cost_usd": r.estimated_cost_usd,
                "langsmith_run_url": r.langsmith_run_url,
            }
        )
    return result
