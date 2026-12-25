"""Milestone 2 — ClaimConnect Voice Agent: LangGraph + Guardrails + DB + Live Streaming Sarah."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from html import escape
import json
import logging
import re
import time

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from app.agent.graph import ClaimWorkflowOrchestrator
from app.agent.llm_factory import ToolSpec, TurnEvent, VoiceLLMClient, build_voice_llm
from app.agent.prompts import END_CALL_MARKER, WELCOME_GREETING
from app.agent.state import ClaimAgentState, ClaimStage, initial_call_state
from app.config import Settings, load_settings
from app.db.database import Database
from app.db.seed import mask_phone, normalize_phone, seed_baseline_data
from app.telephony.silence_guard import SilenceGuard

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("claimconnect.voice")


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
        # Handle test settings_override switching DATABASE_URL cleanly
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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = _get_settings()
    db = await _ensure_db(settings)
    logger.info(
        "Database initialized (%s) and baseline policy data seeded",
        "postgres" if db.is_postgres else "sqlite",
    )
    yield
    cached: Database | None = getattr(_app.state, "db", None)
    if cached is not None:
        await cached.dispose()
        _app.state.db = None


app = FastAPI(
    title="ClaimConnect Voice Agent",
    version="0.3.0-milestone2",
    lifespan=lifespan,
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


@app.get("/health")
async def health():
    settings = _get_settings()
    db = await _ensure_db(settings)
    return {
        "status": "ok",
        "step": "milestone-2-langgraph-guardrails",
        "provider": settings.llm_provider,
        "model": settings.voice_model,
        "database": "postgres" if db.is_postgres else "sqlite",
    }


@app.post("/twiml")
@app.get("/twiml")
async def twiml(request: Request):
    settings = _get_settings()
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


@app.websocket("/ws")
async def conversation_relay_ws(ws: WebSocket):
    await ws.accept()
    settings = _get_settings()
    db = await _ensure_db(settings)
    llm = _get_llm(settings)
    orchestrator = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm)

    call_sid = "unknown"
    caller_phone = ""
    call_state: ClaimAgentState = initial_call_state(call_sid, caller_phone)
    call_state["history"] = [{"role": "assistant", "content": WELCOME_GREETING}]

    active_task: asyncio.Task | None = None
    debounce_task: asyncio.Task | None = None
    dtmf_task: asyncio.Task | None = None
    pending_prompts: list[str] = []
    dtmf_buffer: list[str] = []
    send_lock = asyncio.Lock()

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
        nonlocal call_state
        t0 = time.perf_counter()
        marker_len = len(END_CALL_MARKER)
        stream_buf = ""
        streamed_parts: list[str] = []
        first_token_ms: float | None = None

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

        try:
            updated_state = await orchestrator.run_turn(
                call_state, user_text, on_token=on_token
            )
            call_state = updated_state

            full_reply = (call_state.get("reply_text") or "").strip()
            should_end = bool(call_state.get("end_call", False))

            if streamed_parts or stream_buf:
                tail, _ = _strip_end_marker(stream_buf)
                await send_json_safe({"type": "text", "token": tail, "last": True})
            else:
                await send_whole_text(full_reply)

            total_ms = (time.perf_counter() - t0) * 1000
            logger.info(
                "Sarah replied | callSid=%s | stage=%s | verified=%s | tools=%s | ttft=%.0fms | total=%.0fms | end=%s | text=%r",
                call_sid,
                call_state.get("stage"),
                call_state.get("is_verified"),
                call_state.get("tools_called")[-3:] if call_state.get("tools_called") else [],
                first_token_ms or total_ms,
                total_ms,
                should_end,
                full_reply,
            )

            if should_end:
                silence_guard.cancel()
                await send_end()
            else:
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
                logger.info(
                    "Call setup | callSid=%s | from=%s | provider=%s | model=%s",
                    call_sid,
                    mask_phone(caller_phone),
                    llm.provider,
                    llm.model,
                )
                silence_guard.arm(wrapup=False, spoken_text=WELCOME_GREETING)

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
        try:
            draft_id = await orchestrator.persist_dropped_draft_if_needed(call_state)
            if draft_id:
                logger.info(
                    "Saved dropped-call draft (J6) | callSid=%s | draft_id=%s",
                    call_sid,
                    draft_id,
                )
        except Exception as exc:
            logger.warning("Failed to persist dropped draft: %s", exc)
