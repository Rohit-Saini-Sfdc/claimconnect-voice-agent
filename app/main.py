"""Step 4.3 — ClaimConnect Voice Agent: Live Streaming Sarah over Twilio Conversation Relay."""

import asyncio
from html import escape
import json
import logging
import re
import time

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from app.agent.llm_factory import VoiceLLMClient, build_voice_llm
from app.agent.prompts import END_CALL_MARKER, SARAH_SYSTEM_PROMPT, WELCOME_GREETING
from app.config import Settings, load_settings
from app.telephony.silence_guard import SilenceGuard

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("claimconnect.voice")

app = FastAPI(title="ClaimConnect Voice Agent", version="0.2.0-step4.3")


def _get_settings() -> Settings:
    override = getattr(app.state, "settings_override", None)
    return override if override is not None else load_settings()


def _get_llm(settings: Settings) -> VoiceLLMClient:
    override = getattr(app.state, "llm_override", None)
    if override is not None:
        return override
    cached = getattr(app.state, "llm_client", None)
    if cached is None:
        cached = build_voice_llm(settings)
        app.state.llm_client = cached
    return cached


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


def _is_checkin_utterance(text: str) -> bool:
    normalized = re.sub(r"[^\w\s]", "", text.lower()).strip()
    return normalized in CHECKIN_PHRASES


def _strip_end_marker(text: str) -> tuple[str, bool]:
    if END_CALL_MARKER in text:
        return text.replace(END_CALL_MARKER, "").strip(), True
    return text, False


@app.get("/health")
async def health():
    settings = _get_settings()
    return {
        "status": "ok",
        "step": "4.3-streaming-sarah",
        "provider": settings.llm_provider,
        "model": settings.voice_model,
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
    llm = _get_llm(settings)

    call_sid = "unknown"
    history: list[dict[str, str]] = [
        {"role": "assistant", "content": WELCOME_GREETING}
    ]
    active_task: asyncio.Task | None = None
    send_lock = asyncio.Lock()

    async def send_json_safe(payload: dict) -> None:
        async with send_lock:
            await ws.send_text(json.dumps(payload))

    async def send_whole_text(text: str) -> None:
        await send_json_safe({"type": "text", "token": text, "last": True})

    async def send_end() -> None:
        await send_json_safe({"type": "end"})

    silence_guard = SilenceGuard(
        send_text=send_whole_text,
        send_end=send_end,
        checkin_1_sec=settings.silence_checkin_1_sec,
        checkin_2_sec=settings.silence_checkin_2_sec,
        final_sec=settings.silence_final_sec,
        wrapup_sec=settings.wrapup_silence_sec,
    )

    def cancel_active_turn() -> None:
        nonlocal active_task
        if active_task and not active_task.done():
            active_task.cancel()
        active_task = None

    async def _stream_once(
        messages_snapshot: list[dict[str, str]],
        t0: float,
    ) -> tuple[str, bool, float | None]:
        marker_len = len(END_CALL_MARKER)
        buffer = ""
        spoken_parts: list[str] = []
        first_token_ms: float | None = None
        stream_iter = llm.stream_reply(messages_snapshot, SARAH_SYSTEM_PROMPT).__aiter__()

        try:
            first_chunk = await asyncio.wait_for(
                stream_iter.__anext__(),
                timeout=settings.llm_first_token_timeout_sec,
            )
        except StopAsyncIteration:
            await send_json_safe({"type": "text", "token": "", "last": True})
            return "", False, None

        first_token_ms = (time.perf_counter() - t0) * 1000
        buffer += first_chunk
        if len(buffer) > marker_len:
            emit = buffer[:-marker_len]
            buffer = buffer[-marker_len:]
            if emit:
                spoken_parts.append(emit)
                await send_json_safe({"type": "text", "token": emit, "last": False})

        try:
            async for chunk in stream_iter:
                buffer += chunk
                if len(buffer) > marker_len:
                    emit = buffer[:-marker_len]
                    buffer = buffer[-marker_len:]
                    if emit:
                        spoken_parts.append(emit)
                        await send_json_safe(
                            {"type": "text", "token": emit, "last": False}
                        )
        except asyncio.CancelledError:
            partial = "".join(spoken_parts).strip()
            if partial:
                history.append({"role": "assistant", "content": partial})
            raise

        tail, should_end = _strip_end_marker(buffer)
        if tail:
            spoken_parts.append(tail)
        await send_json_safe({"type": "text", "token": tail, "last": True})
        return "".join(spoken_parts).strip(), should_end, first_token_ms

    async def run_streaming_turn(user_text: str) -> None:
        history.append({"role": "user", "content": user_text})
        messages_snapshot = list(history)
        t0 = time.perf_counter()

        try:
            try:
                full_reply, should_end, first_token_ms = await _stream_once(
                    messages_snapshot, t0
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "LLM TTFT timeout (>%.1fs) | callSid=%s | retrying once",
                    settings.llm_first_token_timeout_sec,
                    call_sid,
                )
                await send_whole_text("One moment, I'm still right here with you.")
                retry_t0 = time.perf_counter()
                full_reply, should_end, first_token_ms = await _stream_once(
                    messages_snapshot, retry_t0
                )

            if full_reply:
                history.append({"role": "assistant", "content": full_reply})

            # Never disconnect in the same turn Sarah asks the caller a question.
            ended_with_question = full_reply.rstrip().endswith("?")
            if should_end and ended_with_question:
                logger.info(
                    "Blocked premature [[END_CALL]] on question turn | callSid=%s",
                    call_sid,
                )
                should_end = False

            total_ms = (time.perf_counter() - t0) * 1000
            logger.info(
                "Sarah replied | callSid=%s | model=%s | ttft=%.0fms | total=%.0fms | end=%s | text=%r",
                call_sid,
                llm.model,
                first_token_ms or total_ms,
                total_ms,
                should_end,
                full_reply,
            )

            if should_end:
                silence_guard.cancel()
                await send_end()
            else:
                wrapup = "anything else" in full_reply.lower()
                silence_guard.arm(wrapup=wrapup)

        except asyncio.CancelledError:
            logger.info("Streaming turn cancelled (barge-in) | callSid=%s", call_sid)
            raise
        except asyncio.TimeoutError:
            logger.error("LLM retry timed out | callSid=%s", call_sid)
            await send_whole_text(
                "Sorry about the delay — could you say that one more time for me?"
            )
            silence_guard.arm(wrapup=False)
        except Exception as exc:
            logger.exception("LLM turn failed | callSid=%s | err=%s", call_sid, exc)
            await send_whole_text(
                "Sorry, I hit a quick snag on my end. Could you say that one more time?"
            )
            silence_guard.arm(wrapup=False)

    logger.info("ConversationRelay WebSocket connected")

    try:
        while True:
            raw = await ws.receive_text()
            event = json.loads(raw)
            event_type = event.get("type")

            if event_type == "setup":
                call_sid = event.get("callSid", "unknown")
                logger.info(
                    "Call setup | callSid=%s | provider=%s | model=%s",
                    call_sid,
                    llm.provider,
                    llm.model,
                )
                silence_guard.arm(wrapup=False)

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
                cancel_active_turn()
                active_task = asyncio.create_task(run_streaming_turn(voice_prompt))

            elif event_type == "interrupt":
                heard = (event.get("utteranceUntilInterrupt") or "").strip()
                logger.info("Caller interrupted | callSid=%s | heard=%r", call_sid, heard)
                silence_guard.cancel()
                cancel_active_turn()
                if heard:
                    if history and history[-1]["role"] == "assistant":
                        history[-1]["content"] = heard
                    else:
                        history.append({"role": "assistant", "content": heard})

            elif event_type == "dtmf":
                digit = str(event.get("digit", "")).strip()
                logger.info("Caller pressed DTMF | callSid=%s | digit=%s", call_sid, digit)
                silence_guard.cancel()
                if digit:
                    cancel_active_turn()
                    active_task = asyncio.create_task(
                        run_streaming_turn(f"[Caller pressed keypad digit {digit}]")
                    )

            else:
                logger.info("Other event | callSid=%s | type=%s", call_sid, event_type)

    except WebSocketDisconnect:
        logger.info("Call disconnected | callSid=%s", call_sid)
    finally:
        silence_guard.cancel()
        cancel_active_turn()
