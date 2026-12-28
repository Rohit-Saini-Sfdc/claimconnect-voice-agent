"""ClaimConnect Voice Agent — FastAPI Application & Conversation Relay Entry Point.

Purpose:
    Main web server hosting Twilio voice webhooks, the bidirectional Conversation
    Relay WebSocket loop (/ws), mid-call MMS router, and Live Adjuster Dashboard.
    Manages per-call utterance coalescing, barge-in interrupts, DTMF keypad PIN
    buffering, playback-aware silence timeouts, live telemetry, and cross-call
    Mem0 memory hooks.

Entry Point(s):
    - `app` (FastAPI ASGI app, run via `uvicorn app.main:app`)
    - `GET /health` — Health & active runtime metadata probe
    - `POST /twiml` — Returns Conversation Relay TwiML connecting Twilio to `/ws`
    - `WSS /ws` (`conversation_relay_ws`) — Real-time per-call voice event loop

Important Helpers & Lifecycle:
    - `lifespan()`: Initializes DB/seed data on startup and disposes cleanly on shutdown.
    - `_compute_debounce_sec()` / `_is_checkin_utterance()`: Utterance coalescing and
      protection against mid-generation "Hello?" check-in cancellations.
    - `_dispatch_best_effort_sms_receipt()`: Non-blocking post-submission SMS receipt
      (gracefully handles Twilio A2P Error 30034).
    - `_get_settings()`, `_ensure_db()`, `_get_llm()`, `_get_vision()`, `_get_memory()`,
      `_get_call_registry()`, `_get_event_bus()`: Lazy singleton service providers.

Used By:
    - Uvicorn / Railway server runtime, Twilio Voice webhooks, and pytest suites.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hmac
from html import escape
import json
import logging
from pathlib import Path
import re
import time
from typing import Any
import uuid

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from sqlalchemy import func, select

from app.agent.graph import ClaimWorkflowOrchestrator
from app.agent.llm_factory import ToolSpec, TurnEvent, VoiceLLMClient, build_voice_llm
from app.agent.prompts import END_CALL_MARKER, WELCOME_GREETING
from app.agent.state import ClaimAgentState, ClaimStage, initial_call_state
from app.agent.vision_service import VisionAnalyzer, build_vision_service
from app.api.dashboard_routes import build_dashboard_router
from app.config import Settings, load_settings
from app.db.database import Database
from app.db.models import CallTelemetry, Claim, PhotoEvidence
from app.db.seed import mask_phone, normalize_phone, seed_baseline_data
from app.services.langsmith_service import (
    build_langsmith_trace_url,
    configure_langsmith_env,
    is_langsmith_enabled,
    warm_langsmith_project_url,
)
from app.services.memory_service import MemoryService
from app.services.policy_service import lookup_caller_preview_by_phone
from app.services.telemetry_service import CallMetricsTracker, DashboardEventBus
from app.telephony.call_registry import ActiveCallRegistry, LiveCallSession
from app.telephony.mms_routes import build_mms_router
from app.telephony.silence_guard import SilenceGuard
from app.telephony.twilio_clients import send_claim_receipt_sms, validate_twilio_request

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("claimconnect.voice")

STATIC_DIR = Path(__file__).resolve().parent / "static"


class _LegacyReplyAdapter:
    """Wraps simple stream_reply-only test doubles to satisfy stream_turn()."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.provider = getattr(inner, "provider", "fake")
        self.model = getattr(inner, "model", "fake")

    async def stream_reply(
        self, messages: list[dict[str, str]], system_prompt: str
    ) -> AsyncIterator[str]:
        async for chunk in self._inner.stream_reply(messages, system_prompt):
            yield chunk

    async def stream_turn(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
        tools: list[ToolSpec] | None = None,
    ) -> AsyncIterator[TurnEvent]:
        async for chunk in self._inner.stream_reply(messages, system_prompt):
            if chunk:
                yield TurnEvent(kind="text", text=chunk)


def _get_settings() -> Settings:
    override = getattr(app.state, "settings_override", None)
    return override if override is not None else load_settings()


async def _ensure_db(settings: Settings) -> Database:
    override = getattr(app.state, "db_override", None)
    if override is not None:
        return override
    cached: Database | None = getattr(app.state, "db", None)
    if cached is not None and cached.url != settings.database_url:
        cached = None
    if cached is None:
        cached = Database(settings.database_url)
        await cached.init_db()
        async with cached.session() as sess:
            await seed_baseline_data(sess)
        app.state.db = cached
    return cached


def _get_llm(settings: Settings) -> VoiceLLMClient:
    override = getattr(app.state, "llm_override", None)
    if override is not None:
        if hasattr(override, "stream_turn"):
            return override
        return _LegacyReplyAdapter(override)
    cached = getattr(app.state, "llm_client", None)
    if cached is None:
        cached = build_voice_llm(settings)
        app.state.llm_client = cached
    return cached


def _get_vision(settings: Settings) -> VisionAnalyzer:
    override = getattr(app.state, "vision_override", None)
    if override is not None:
        return override
    cached = getattr(app.state, "vision_client", None)
    if cached is None:
        cached = build_vision_service(settings)
        app.state.vision_client = cached
    return cached


def _get_memory(settings: Settings) -> MemoryService:
    override = getattr(app.state, "memory_override", None)
    if override is not None:
        return override
    cached = getattr(app.state, "memory_service", None)
    if cached is None:
        cached = MemoryService(settings)
        app.state.memory_service = cached
    return cached


def _get_call_registry() -> ActiveCallRegistry:
    reg = getattr(app.state, "call_registry", None)
    if reg is None:
        reg = ActiveCallRegistry()
        app.state.call_registry = reg
    return reg


def _get_event_bus() -> DashboardEventBus:
    bus = getattr(app.state, "event_bus", None)
    if bus is None:
        bus = DashboardEventBus()
        app.state.event_bus = bus
    return bus


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = _get_settings()
    ls_active = configure_langsmith_env(settings)
    if ls_active:
        await warm_langsmith_project_url(settings)
    db = await _ensure_db(settings)
    _get_call_registry()
    _get_event_bus()
    logger.info(
        "Database initialized (%s), baseline seeded, LangSmith=%s, and Live Adjuster Dashboard mounted",
        "postgres" if db.is_postgres else "sqlite",
        "enabled" if ls_active else "local-only",
    )
    yield
    cached: Database | None = getattr(_app.state, "db", None)
    if cached is not None:
        await cached.dispose()
        _app.state.db = None


app = FastAPI(
    title="ClaimConnect Voice Agent",
    version="0.4.0-milestone3",
    lifespan=lifespan,
)

# Mount Milestone 3 routers: /mms webhook + Live Adjuster Dashboard (/, /api/*)
app.include_router(
    build_mms_router(
        get_settings=_get_settings,
        ensure_db=_ensure_db,
        get_call_registry=_get_call_registry,
        get_event_bus=_get_event_bus,
        get_vision=_get_vision,
    )
)
app.include_router(
    build_dashboard_router(
        get_settings=_get_settings,
        ensure_db=_ensure_db,
        get_call_registry=_get_call_registry,
        get_event_bus=_get_event_bus,
        get_vision=_get_vision,
        static_dir=STATIC_DIR,
    )
)


def _public_ws_url(request: Request, settings: Settings) -> str:
    domain = settings.public_domain
    if domain:
        domain = domain.replace("https://", "").replace("http://", "").rstrip("/")
    else:
        domain = (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or "localhost:8765"
        )
    return f"wss://{domain}/ws"


def _public_http_url(request: Request, settings: Settings) -> str:
    """Reconstruct exact public HTTPS URL behind reverse proxies for Twilio signature checks."""
    domain = settings.public_domain.replace("https://", "").replace("http://", "").rstrip("/")
    if domain:
        qs = f"?{request.url.query}" if request.url.query else ""
        return f"https://{domain}{request.url.path}{qs}"
    proto = request.headers.get("x-forwarded-proto")
    host = request.headers.get("x-forwarded-host")
    if proto and host:
        qs = f"?{request.url.query}" if request.url.query else ""
        return f"{proto}://{host}{request.url.path}{qs}"
    return str(request.url)


def _is_bypass_phone(caller_phone: str, settings: Settings) -> bool:
    if not caller_phone or not settings.bypass_access_code_phones:
        return False
    norm = normalize_phone(caller_phone)
    allowed = {normalize_phone(p) for p in settings.bypass_access_code_phones if p.strip()}
    return norm in allowed


def _say_voice_attr(settings: Settings) -> str:
    if settings.tts_provider.lower() == "google" and settings.tts_voice:
        return f' voice="Google.{escape(settings.tts_voice)}"'
    return ""


def _say_and_hangup_twiml(message: str, settings: Settings) -> Response:
    voice_attr = _say_voice_attr(settings)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        f"  <Say{voice_attr}>{escape(message)}</Say>\n"
        "  <Hangup/>\n"
        "</Response>"
    )
    return Response(content=xml, media_type="application/xml")


def _access_gate_twiml(
    settings: Settings, *, attempt: int, prompt: str
) -> Response:
    voice_attr = _say_voice_attr(settings)
    num_digits = max(1, len(settings.caller_access_code))
    action = f"/twiml/verify-access?attempt={attempt}"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        f'  <Gather input="dtmf" numDigits="{num_digits}" timeout="8" action="{escape(action)}" method="POST">\n'
        f"    <Say{voice_attr}>{escape(prompt)}</Say>\n"
        "  </Gather>\n"
        f"  <Say{voice_attr}>No access code was received. Goodbye.</Say>\n"
        "  <Hangup/>\n"
        "</Response>"
    )
    return Response(content=xml, media_type="application/xml")


def _build_conversation_relay_twiml(request: Request, settings: Settings) -> Response:
    ws_url = _public_ws_url(request, settings)
    attrs = [
        f'url="{escape(ws_url)}"',
        f'welcomeGreeting="{escape(WELCOME_GREETING)}"',
        'dtmfDetection="true"',
        'interruptible="true"',
        'interruptSensitivity="medium"',
    ]
    if settings.tts_provider:
        attrs.append(f'ttsProvider="{escape(settings.tts_provider)}"')
    if settings.tts_voice:
        attrs.append(f'voice="{escape(settings.tts_voice)}"')

    logger.info("Serving TwiML -> %s", ws_url)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Connect>\n"
        f'    <ConversationRelay {" ".join(attrs)} />\n'
        "  </Connect>\n"
        "</Response>"
    )
    return Response(content=xml, media_type="application/xml")


async def _count_today_calls(db: Database) -> int:
    start_of_day = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    async with db.session() as sess:
        count = (
            await sess.execute(
                select(func.count(CallTelemetry.call_sid)).where(
                    CallTelemetry.started_at >= start_of_day
                )
            )
        ).scalar_one()
    return int(count or 0)


CHECKIN_PHRASES = frozenset(
    {
        "hello",
        "hi",
        "hey",
        "are you there",
        "are you still there",
        "anyone there",
        "can you hear me",
    }
)

SHORT_COMPLETE_UTTERANCES = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "no",
        "nope",
        "nah",
        "okay",
        "ok",
        "sure",
        "thanks",
        "thank you",
        "goodbye",
        "bye",
        "all set",
        "done",
        "today",
        "yesterday",
        "unknown",
        "new accident",
        "existing claim",
        "nobody",
        "no one",
        "none",
        "correct",
        "right",
        "skip",
    }
)


def _normalize_phrase(text: str) -> str:
    return re.sub(r"[^\w\s]", "", text.lower()).strip()


def _is_checkin_utterance(text: str) -> bool:
    return _normalize_phrase(text) in CHECKIN_PHRASES


def _compute_debounce_sec(combined_text: str, settings: Settings) -> float:
    base = settings.prompt_debounce_sec
    if base <= 0:
        return 0.0
    stripped = combined_text.strip()
    words = stripped.split()
    has_terminal_punct = stripped.endswith((".", "?", "!"))
    normalized = _normalize_phrase(stripped)
    if (
        len(words) <= 2
        and not has_terminal_punct
        and normalized not in SHORT_COMPLETE_UTTERANCES
    ):
        return max(base, settings.prompt_fragment_debounce_sec)
    return base


def _append_user_message(history: list[dict[str, str]], text: str) -> None:
    """Append caller text, merging into trailing user turn if previous turn was cancelled."""
    cleaned = text.strip()
    if not cleaned:
        return
    if history and history[-1]["role"] == "user":
        history[-1]["content"] = f"{history[-1]['content']} {cleaned}"
    else:
        history.append({"role": "user", "content": cleaned})


def _strip_end_marker(text: str) -> tuple[str, bool]:
    if END_CALL_MARKER in text:
        return text.replace(END_CALL_MARKER, "").strip(), True
    return text, False


async def _dispatch_best_effort_sms_receipt(
    *,
    db: Database,
    settings: Settings,
    event_bus: DashboardEventBus,
    claim_id: str,
    claim_number: str,
    claim_status: str,
    to_phone: str,
) -> None:
    """Send non-blocking post-submit SMS receipt and update Claim.sms_receipt_status (FR-12)."""
    try:
        async with db.session() as sess:
            photo_count = int(
                (
                    await sess.execute(
                        select(func.count(PhotoEvidence.photo_id)).where(
                            PhotoEvidence.claim_id == claim_id
                        )
                    )
                ).scalar_one()
                or 0
            )
        sms_res = await send_claim_receipt_sms(
            settings,
            to_phone=to_phone,
            claim_number=claim_number,
            claim_status=claim_status,
            photo_count=photo_count,
        )
        async with db.session() as sess:
            claim_row = (
                await sess.execute(select(Claim).where(Claim.claim_id == claim_id))
            ).scalar_one_or_none()
            if claim_row is not None:
                claim_row.sms_receipt_status = sms_res.status
                await sess.flush()
        event_bus.publish(
            "claim_updated",
            {
                "claim_id": claim_id,
                "claim_number": claim_number,
                "sms_receipt_status": sms_res.status,
            },
        )
    except Exception as exc:
        logger.warning("Best-effort SMS receipt task failed safely: %s", exc)


@app.get("/health")
async def health():
    settings = _get_settings()
    db = await _ensure_db(settings)
    return {
        "status": "ok",
        "step": "milestone-4a-evals-langsmith",
        "provider": settings.llm_provider,
        "model": settings.voice_model,
        "vision_model": settings.vision_model,
        "database": "postgres" if db.is_postgres else "sqlite",
        "langsmith_enabled": is_langsmith_enabled(settings),
        "mem0_cloud_enabled": bool(settings.mem0_api_key),
        "calls_enabled": settings.calls_enabled,
        "access_gate_enabled": bool(settings.caller_access_code),
        "max_daily_calls": settings.max_daily_calls,
    }


@app.post("/twiml")
@app.get("/twiml")
async def twiml(request: Request):
    settings = _get_settings()
    params: dict[str, str] = {}
    if request.method == "POST":
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        if settings.twilio_validate_signature:
            sig = request.headers.get("X-Twilio-Signature", "")
            if not validate_twilio_request(
                auth_token=settings.twilio_auth_token,
                url=_public_http_url(request, settings),
                params=params,
                signature=sig,
            ):
                raise HTTPException(status_code=403, detail="Invalid Twilio signature")

    if not settings.calls_enabled:
        logger.info("Rejected inbound call (CALLS_ENABLED=false)")
        return _say_and_hangup_twiml(
            "Thank you for calling ClaimConnect A I. The live demo hotline is currently paused. "
            "Please check the project dashboard or contact the team for access. Goodbye.",
            settings,
        )

    caller_phone = params.get("From", "")
    is_bypass = _is_bypass_phone(caller_phone, settings)

    if settings.max_daily_calls > 0 and not is_bypass:
        db = await _ensure_db(settings)
        today_calls = await _count_today_calls(db)
        if today_calls >= settings.max_daily_calls:
            logger.warning(
                "Rejected inbound call: daily cap reached (%d/%d)",
                today_calls,
                settings.max_daily_calls,
            )
            return _say_and_hangup_twiml(
                "Thank you for calling ClaimConnect A I. Today's demo call limit has been reached. "
                "Please try again tomorrow or review the live adjuster dashboard. Goodbye.",
                settings,
            )

    if settings.caller_access_code and not is_bypass:
        code_len = len(settings.caller_access_code)
        logger.info(
            "Serving pre-answer judge access gate | from=%s | digits=%d",
            mask_phone(caller_phone),
            code_len,
        )
        return _access_gate_twiml(
            settings,
            attempt=1,
            prompt=(
                f"Welcome to ClaimConnect A I. Please enter your {code_len}-digit "
                "judge access code on your keypad."
            ),
        )

    return _build_conversation_relay_twiml(request, settings)


@app.post("/twiml/verify-access")
async def twiml_verify_access(request: Request, attempt: int = 1):
    settings = _get_settings()
    form = await request.form()
    params = {k: str(v) for k, v in form.items()}
    if settings.twilio_validate_signature:
        sig = request.headers.get("X-Twilio-Signature", "")
        if not validate_twilio_request(
            auth_token=settings.twilio_auth_token,
            url=_public_http_url(request, settings),
            params=params,
            signature=sig,
        ):
            raise HTTPException(status_code=403, detail="Invalid Twilio signature")

    if not settings.calls_enabled:
        return _say_and_hangup_twiml(
            "Thank you for calling ClaimConnect A I. The live demo hotline is currently paused. Goodbye.",
            settings,
        )

    expected = settings.caller_access_code
    if not expected:
        return _build_conversation_relay_twiml(request, settings)

    entered = "".join(ch for ch in params.get("Digits", "") if ch.isdigit())
    if entered and hmac.compare_digest(entered, expected):
        logger.info("Judge access code verified | from=%s", mask_phone(params.get("From", "")))
        return _build_conversation_relay_twiml(request, settings)

    logger.warning(
        "Judge access code failed | attempt=%d | from=%s",
        attempt,
        mask_phone(params.get("From", "")),
    )
    if attempt < 2:
        code_len = len(expected)
        return _access_gate_twiml(
            settings,
            attempt=attempt + 1,
            prompt=(
                f"That access code did not match. Please enter your {code_len}-digit "
                "judge access code one more time."
            ),
        )

    return _say_and_hangup_twiml(
        "Sorry, that access code is not valid. This demo line is reserved for hackathon judges. Goodbye.",
        settings,
    )


@app.websocket("/ws")
async def conversation_relay_ws(ws: WebSocket):
    await ws.accept()
    settings = _get_settings()
    db = await _ensure_db(settings)
    llm = _get_llm(settings)
    memory = _get_memory(settings)
    call_registry = _get_call_registry()
    event_bus = _get_event_bus()
    orchestrator = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm)

    call_sid = "unknown"
    caller_phone = ""
    call_state: ClaimAgentState = initial_call_state(call_sid, caller_phone)
    call_state["history"] = [{"role": "assistant", "content": WELCOME_GREETING}]
    live_session: LiveCallSession | None = None
    metrics: CallMetricsTracker | None = None
    sms_dispatched_for_claim: str | None = None
    background_tasks: set[asyncio.Task] = set()

    active_task: asyncio.Task | None = None
    debounce_task: asyncio.Task | None = None
    dtmf_task: asyncio.Task | None = None
    max_duration_task: asyncio.Task | None = None
    pending_prompts: list[str] = []
    dtmf_buffer: list[str] = []
    send_lock = asyncio.Lock()

    def _spawn_bg(coro) -> None:
        t = asyncio.create_task(coro)
        background_tasks.add(t)
        t.add_done_callback(background_tasks.discard)

    async def send_json_safe(payload: dict) -> None:
        async with send_lock:
            await ws.send_text(json.dumps(payload))

    async def send_whole_text(text: str) -> None:
        await send_json_safe({"type": "text", "token": text, "last": True})

    async def send_end() -> None:
        await send_json_safe({"type": "end"})

    def record_checkin(text: str) -> None:
        logger.info("Silence guard spoke | callSid=%s | text=%r", call_sid, text)
        call_state["history"] = [
            *list(call_state.get("history") or []),
            {"role": "assistant", "content": text},
        ]
        if live_session is not None:
            live_session.transcript.append(
                {
                    "speaker": "elena",
                    "text": text,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
            event_bus.publish("transcript", live_session.to_dashboard_dict())

    silence_guard = SilenceGuard(
        send_text=send_whole_text,
        send_end=send_end,
        checkin_1_sec=settings.silence_checkin_1_sec,
        checkin_2_sec=settings.silence_checkin_2_sec,
        final_sec=settings.silence_final_sec,
        wrapup_sec=settings.wrapup_silence_sec,
        on_checkin=record_checkin,
    )

    def cancel_debounce() -> None:
        nonlocal debounce_task
        if debounce_task and not debounce_task.done():
            debounce_task.cancel()
        debounce_task = None

    def cancel_dtmf_timer() -> None:
        nonlocal dtmf_task
        if dtmf_task and not dtmf_task.done():
            dtmf_task.cancel()
        dtmf_task = None

    def cancel_active_turn() -> None:
        nonlocal active_task
        if active_task and not active_task.done():
            active_task.cancel()
        active_task = None

    async def run_workflow_turn(user_text: str) -> None:
        nonlocal call_state, sms_dispatched_for_claim
        t0 = time.perf_counter()
        marker_len = len(END_CALL_MARKER)
        stream_buf = ""
        streamed_parts: list[str] = []
        first_token_ms: float | None = None
        pre_photo_count = 0

        if live_session is not None:
            async with live_session.state_lock:
                pre_photo_count = len(live_session.photos)
                state_snapshot: ClaimAgentState = {
                    **call_state,
                    "history": list(call_state.get("history") or []),
                }
                live_session.transcript.append(
                    {
                        "speaker": "caller",
                        "text": user_text,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )
            event_bus.publish("transcript", live_session.to_dashboard_dict())
        else:
            state_snapshot = call_state

        async def on_token(chunk: str) -> None:
            nonlocal stream_buf, first_token_ms
            if first_token_ms is None:
                first_token_ms = (time.perf_counter() - t0) * 1000
            stream_buf += chunk
            if len(stream_buf) > marker_len:
                emit = stream_buf[:-marker_len]
                stream_buf = stream_buf[-marker_len:]
                if emit:
                    streamed_parts.append(emit)
                    await send_json_safe({"type": "text", "token": emit, "last": False})

        def on_state_commit(delta: dict[str, Any]) -> None:
            filtered = dict(delta)
            if live_session is not None and len(live_session.photos) > pre_photo_count:
                filtered.pop("photo_evidence_status", None)
                filtered.pop("photo_decision_made", None)
                if not filtered.get("submitted_claim_id") and call_state.get("draft_claim_id"):
                    filtered.setdefault("draft_claim_id", call_state["draft_claim_id"])
            call_state.update(filtered)
            if live_session is not None:
                live_session.state = call_state

        try:
            turn_run_id = uuid.uuid4()
            turn_idx = (metrics.responses_completed + 1) if metrics is not None else 1
            updated_state = await orchestrator.run_turn(
                state_snapshot,
                user_text,
                on_token=on_token,
                on_state_commit=on_state_commit,
                run_id=turn_run_id,
                turn_index=turn_idx,
            )
            if live_session is not None:
                async with live_session.state_lock:
                    merged_state: ClaimAgentState = dict(updated_state)
                    if len(live_session.photos) > pre_photo_count:
                        merged_state["photo_evidence_status"] = "attached"
                        merged_state["photo_decision_made"] = True
                        if (
                            not merged_state.get("submitted_claim_id")
                            and not merged_state.get("draft_claim_id")
                            and live_session.state.get("draft_claim_id")
                        ):
                            merged_state["draft_claim_id"] = live_session.state["draft_claim_id"]
                        if not merged_state.get("submitted_claim_id"):
                            merged_state["confirmation_digest"] = None
                            merged_state["summary_read_back"] = False
                        live_hist = list(live_session.state.get("history") or [])
                        merged_hist = list(merged_state.get("history") or [])
                        existing_pairs = {
                            (m.get("role"), m.get("content")) for m in merged_hist
                        }
                        for idx, msg in enumerate(live_hist):
                            if "[VERIFIED_PHOTO_OBSERVATION" in (msg.get("content") or ""):
                                pair = [msg]
                                if (
                                    idx + 1 < len(live_hist)
                                    and live_hist[idx + 1].get("role") == "assistant"
                                ):
                                    pair.append(live_hist[idx + 1])
                                for item in pair:
                                    key = (item.get("role"), item.get("content"))
                                    if key not in existing_pairs:
                                        merged_hist.append(item)
                                        existing_pairs.add(key)
                        merged_state["history"] = merged_hist
                    call_state = merged_state
                    live_session.state = call_state
            else:
                call_state = updated_state

            full_reply = (call_state.get("reply_text") or "").strip()
            should_end = bool(call_state.get("end_call", False))

            total_ms = (time.perf_counter() - t0) * 1000
            n_turn_tools = len(call_state.get("turn_tools_executed") or [])
            all_results = call_state.get("last_tool_results") or []
            new_tool_results = all_results[-n_turn_tools:] if n_turn_tools else []

            if metrics is not None:
                trace_url = build_langsmith_trace_url(settings, turn_run_id)
                if trace_url:
                    metrics.langsmith_run_url = trace_url
                if call_state.get("submitted_claim_number"):
                    metrics.claim_created = True
                input_chars = sum(len(m.get("content", "")) for m in (call_state.get("history") or []))
                exact_usage = bool(call_state.get("turn_usage_exact"))
                metrics.record_turn(
                    ttft_ms=first_token_ms or total_ms,
                    input_chars=input_chars,
                    output_text=full_reply,
                    tool_results=new_tool_results,
                    input_tokens=int(call_state.get("turn_input_tokens", 0)) if exact_usage else None,
                    cached_tokens=int(call_state.get("turn_cached_tokens", 0)) if exact_usage else None,
                    output_tokens=int(call_state.get("turn_output_tokens", 0)) if exact_usage else None,
                )
                await metrics.persist(db, ended=False)
                event_bus.publish("telemetry_updated", metrics.to_dict(ended=False))

            if live_session is not None:
                # If a cold caller just verified & auto-provisioned a policy, refresh Adjuster screen-pop
                if (
                    call_state.get("is_verified")
                    and call_state.get("policy_number")
                    and not live_session.caller_preview.get("matched")
                ):
                    try:
                        async with db.session() as sess:
                            refreshed = await lookup_caller_preview_by_phone(sess, caller_phone)
                        refreshed["memory_hints"] = list(
                            live_session.caller_preview.get("memory_hints") or []
                        )
                        live_session.caller_preview = refreshed
                    except Exception as exc:
                        logger.warning("Failed refreshing caller screen-pop: %s", exc)
                live_session.transcript.append(
                    {
                        "speaker": "elena",
                        "text": full_reply,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )
                event_bus.publish("stage_changed", live_session.to_dashboard_dict())

            # If a brand-new claim was submitted on this turn, broadcast + fire best-effort SMS receipt (FR-12)
            sub_id = call_state.get("submitted_claim_id")
            sub_num = call_state.get("submitted_claim_number")
            if sub_id and sub_num and sub_id != sms_dispatched_for_claim:
                sms_dispatched_for_claim = sub_id
                event_bus.publish(
                    "claim_created",
                    {
                        "claim_id": sub_id,
                        "claim_number": sub_num,
                        "status": call_state.get("submitted_claim_status"),
                    },
                )
                _spawn_bg(
                    _dispatch_best_effort_sms_receipt(
                        db=db,
                        settings=settings,
                        event_bus=event_bus,
                        claim_id=sub_id,
                        claim_number=sub_num,
                        claim_status=str(call_state.get("submitted_claim_status") or "submitted"),
                        to_phone=caller_phone,
                    )
                )

            if streamed_parts or stream_buf:
                tail, _ = _strip_end_marker(stream_buf)
                await send_json_safe({"type": "text", "token": tail, "last": True})
            else:
                await send_whole_text(full_reply)

            logger.info(
                "Elena replied | callSid=%s | stage=%s | verified=%s | tools=%s | ttft=%.0fms | total=%.0fms | end=%s | text=%r",
                call_sid,
                call_state.get("stage"),
                call_state.get("is_verified"),
                call_state.get("tools_called")[-3:] if call_state.get("tools_called") else [],
                first_token_ms or total_ms,
                total_ms,
                should_end,
                full_reply,
            )

            _terminal_stages = {
                ClaimStage.SAFETY_ESCALATION.value,
                ClaimStage.AUTH_FAILED_CALLBACK.value,
                ClaimStage.NOT_AUTHORIZED_CALLBACK.value,
            }
            if should_end:
                silence_guard.cancel()
                await send_end()
            elif (
                call_state.get("safety_status") != "unsafe"
                and call_state.get("stage") not in _terminal_stages
            ):
                wrapup = (
                    call_state.get("stage") == ClaimStage.WRAP_UP.value
                    or "anything else" in full_reply.lower()
                )
                silence_guard.arm(wrapup=wrapup, spoken_text=full_reply)

        except asyncio.CancelledError:
            partial = "".join(streamed_parts).strip()
            hist = list(call_state.get("history") or [])
            _append_user_message(hist, user_text)
            if partial:
                hist.append({"role": "assistant", "content": partial})
            call_state["history"] = hist
            logger.info("Streaming turn cancelled (barge-in) | callSid=%s", call_sid)
            raise
        except asyncio.TimeoutError:
            logger.error("LLM turn timed out (primary + hedge) | callSid=%s", call_sid)
            fallback = "Sorry about the delay — could you say that one more time for me?"
            call_state["history"] = [
                *list(call_state.get("history") or []),
                {"role": "assistant", "content": fallback},
            ]
            await send_whole_text(fallback)
            silence_guard.arm(wrapup=False, spoken_text=fallback)
        except Exception as exc:
            logger.exception("Workflow turn failed | callSid=%s | err=%s", call_sid, exc)
            fallback = "Sorry, I hit a quick snag on my end. Could you say that one more time?"
            call_state["history"] = [
                *list(call_state.get("history") or []),
                {"role": "assistant", "content": fallback},
            ]
            await send_whole_text(fallback)
            silence_guard.arm(wrapup=False, spoken_text=fallback)

    async def flush_debounced_prompts(delay_sec: float) -> None:
        nonlocal active_task
        try:
            await asyncio.sleep(delay_sec)
        except asyncio.CancelledError:
            return
        combined = " ".join(pending_prompts).strip()
        pending_prompts.clear()
        if not combined:
            return
        logger.info("Dispatching caller turn | callSid=%s | text=%r", call_sid, combined)
        cancel_active_turn()
        active_task = asyncio.create_task(run_workflow_turn(combined))

    async def flush_dtmf_buffer(delay_sec: float = 0.0) -> None:
        nonlocal active_task
        if delay_sec > 0:
            try:
                await asyncio.sleep(delay_sec)
            except asyncio.CancelledError:
                return
        digits = "".join(dtmf_buffer).strip()
        dtmf_buffer.clear()
        if not digits:
            return
        logger.info("Submitting DTMF digits | callSid=%s | len=%d", call_sid, len(digits))
        cancel_active_turn()
        active_task = asyncio.create_task(
            run_workflow_turn(f"My verification code is {digits}.")
        )

    logger.info("ConversationRelay WebSocket connected")

    try:
        while True:
            raw = await ws.receive_text()
            event = json.loads(raw)
            event_type = event.get("type")

            if event_type == "setup":
                call_sid = event.get("callSid", "unknown")
                caller_phone = normalize_phone(event.get("from", "") or event.get("caller", ""))
                call_state = initial_call_state(call_sid, caller_phone)
                call_state["history"] = [{"role": "assistant", "content": WELCOME_GREETING}]

                # Parallel non-blocking lookup at setup:
                # 1) Mem0 cross-call memory (hard 1.5s timeout, NFR-04)
                # 2) Read-only SQL ANI screen-pop for Adjuster Dashboard ONLY (never injected into Elena's call_state!)
                async def _fetch_screen_pop() -> dict[str, Any]:
                    try:
                        async with db.session() as sess:
                            return await lookup_caller_preview_by_phone(sess, caller_phone)
                    except Exception as exc:
                        logger.warning("Caller preview lookup failed safely: %s", exc)
                        return {"matched": False}

                mem_hints, caller_preview = await asyncio.gather(
                    memory.search_caller_memory(caller_phone, timeout_sec=1.5),
                    _fetch_screen_pop(),
                )
                call_state["memory_context"] = mem_hints
                caller_preview["memory_hints"] = list(mem_hints)

                metrics = CallMetricsTracker(
                    call_sid=call_sid,
                    caller_phone=caller_phone,
                    provider=llm.provider,
                    model=llm.model,
                )

                async def _record_vision_usage(
                    v_model: str, in_tok: int, cached_tok: int, out_tok: int
                ) -> None:
                    if metrics is None:
                        return
                    metrics.record_vision(
                        model=v_model,
                        input_tokens=in_tok,
                        cached_tokens=cached_tok,
                        output_tokens=out_tok,
                    )
                    await metrics.persist(db, ended=False)
                    event_bus.publish("telemetry_updated", metrics.to_dict(ended=False))

                live_session = LiveCallSession(
                    call_sid=call_sid,
                    caller_phone=caller_phone,
                    state=call_state,
                    send_text=send_whole_text,
                    cancel_silence=silence_guard.cancel,
                    arm_silence=lambda w, s: silence_guard.arm(wrapup=w, spoken_text=s),
                    transcript=[
                        {
                            "speaker": "elena",
                            "text": WELCOME_GREETING,
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        }
                    ],
                    caller_preview=caller_preview,
                    record_vision=_record_vision_usage,
                )
                call_registry.register(live_session)
                event_bus.publish("call_started", live_session.to_dashboard_dict())

                logger.info(
                    "Call setup | callSid=%s | from=%s | memories=%d | provider=%s | model=%s",
                    call_sid,
                    mask_phone(caller_phone),
                    len(mem_hints),
                    llm.provider,
                    llm.model,
                )
                silence_guard.arm(wrapup=False, spoken_text=WELCOME_GREETING)
                if settings.max_call_duration_sec > 0 and not _is_bypass_phone(
                    caller_phone, settings
                ):
                    async def _enforce_max_duration(limit_sec: int) -> None:
                        try:
                            await asyncio.sleep(limit_sec)
                            logger.warning(
                                "Max demo call duration reached (%ds) | callSid=%s",
                                limit_sec,
                                call_sid,
                            )
                            silence_guard.cancel()
                            cancel_debounce()
                            cancel_dtmf_timer()
                            cancel_active_turn()
                            await send_whole_text(
                                "We've reached the maximum demo call duration for this session. "
                                "I've saved your progress — thank you for testing ClaimConnect A I. Goodbye!"
                            )
                            await send_end()
                        except asyncio.CancelledError:
                            return

                    max_duration_task = asyncio.create_task(
                        _enforce_max_duration(settings.max_call_duration_sec)
                    )

            elif event_type == "prompt":
                voice_prompt = (event.get("voicePrompt") or "").strip()
                if not voice_prompt:
                    continue
                if active_task and not active_task.done() and _is_checkin_utterance(voice_prompt):
                    logger.info(
                        "Ignored check-in while turn generating | callSid=%s | text=%r",
                        call_sid,
                        voice_prompt,
                    )
                    continue
                logger.info("Caller spoke | callSid=%s | text=%r", call_sid, voice_prompt)
                silence_guard.cancel()
                pending_prompts.append(voice_prompt)
                combined_preview = " ".join(pending_prompts)
                delay_sec = _compute_debounce_sec(combined_preview, settings)
                cancel_debounce()
                if delay_sec <= 0:
                    pending_prompts.clear()
                    cancel_active_turn()
                    active_task = asyncio.create_task(run_workflow_turn(combined_preview))
                else:
                    cancel_active_turn()
                    debounce_task = asyncio.create_task(flush_debounced_prompts(delay_sec))

            elif event_type == "interrupt":
                heard = (event.get("utteranceUntilInterrupt") or "").strip()
                logger.info("Caller interrupted | callSid=%s | heard=%r", call_sid, heard)
                silence_guard.cancel()
                cancel_active_turn()
                if metrics is not None:
                    metrics.record_interruption()
                    event_bus.publish("telemetry_updated", metrics.to_dict(ended=False))
                if heard:
                    hist = list(call_state.get("history") or [])
                    if hist and hist[-1]["role"] == "assistant":
                        hist[-1] = {"role": "assistant", "content": heard}
                    else:
                        hist.append({"role": "assistant", "content": heard})
                    call_state["history"] = hist

            elif event_type == "dtmf":
                digit = str(event.get("digit", "")).strip()
                logger.info("Caller pressed DTMF | callSid=%s | digit=%s", call_sid, digit)
                silence_guard.cancel()
                cancel_debounce()
                pending_prompts.clear()
                if not digit:
                    continue
                if digit == "#":
                    cancel_dtmf_timer()
                    if dtmf_buffer:
                        dtmf_task = asyncio.create_task(flush_dtmf_buffer(0.0))
                else:
                    dtmf_buffer.append(digit)
                    expected_len = 6 if call_state.get("otp_sent") else 4
                    cancel_dtmf_timer()
                    if len(dtmf_buffer) >= expected_len:
                        dtmf_task = asyncio.create_task(flush_dtmf_buffer(0.0))
                    else:
                        dtmf_task = asyncio.create_task(flush_dtmf_buffer(1.8))

            else:
                logger.info("Other event | callSid=%s | type=%s", call_sid, event_type)

    except WebSocketDisconnect:
        logger.info("Call disconnected | callSid=%s | stage=%s", call_sid, call_state.get("stage"))
    finally:
        silence_guard.cancel()
        cancel_debounce()
        cancel_dtmf_timer()
        cancel_active_turn()
        if max_duration_task and not max_duration_task.done():
            max_duration_task.cancel()
        if call_sid != "unknown":
            call_registry.unregister(call_sid)
        try:
            draft_id = await orchestrator.persist_dropped_draft_if_needed(call_state)
            if draft_id:
                logger.info(
                    "Saved dropped-call draft (J6) | callSid=%s | draft_id=%s",
                    call_sid,
                    draft_id,
                )
                event_bus.publish("claim_updated", {"claim_id": draft_id, "status": "draft"})
        except Exception as exc:
            logger.warning("Failed to persist dropped draft: %s", exc)
        if metrics is not None:
            try:
                await metrics.persist(db, ended=True)
                event_bus.publish("call_ended", metrics.to_dict(ended=True))
            except Exception as exc:
                logger.warning("Failed to persist final call telemetry: %s", exc)
        if call_state.get("is_verified") and caller_phone:
            _spawn_bg(
                memory.save_call_memory(
                    caller_phone=caller_phone,
                    holder_name=call_state.get("holder_name"),
                    claim_number=call_state.get("submitted_claim_number"),
                    vehicle_name=call_state.get("selected_vehicle_name"),
                    verification_method=call_state.get("verification_method"),
                )
            )
