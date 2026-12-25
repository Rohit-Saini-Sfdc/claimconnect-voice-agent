"""Step 4.3 — ClaimConnect Voice Agent: Live Streaming Sarah over Twilio Conversation Relay."""

import asyncio
from collections.abc import AsyncIterator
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

app = FastAPI(title="ClaimConnect Voice Agent", version="0.2.1-step4.3")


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


async def _close_async_iter(stream_iter: AsyncIterator[str]) -> None:
    aclose = getattr(stream_iter, "aclose", None)
    if callable(aclose):
        try:
            await aclose()
        except Exception:
            pass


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
    llm = _get_llm(settings)

    call_sid = "unknown"
    history: list[dict[str, str]] = [
        {"role": "assistant", "content": WELCOME_GREETING}
    ]
    active_task: asyncio.Task | None = None
    debounce_task: asyncio.Task | None = None
    pending_prompts: list[str] = []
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
        history.append({"role": "assistant", "content": text})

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

    def cancel_active_turn() -> None:
        nonlocal active_task
        if active_task and not active_task.done():
            active_task.cancel()
        active_task = None

    async def _start_stream_first_chunk(
        messages_snapshot: list[dict[str, str]],
    ) -> tuple[AsyncIterator[str], str | None]:
        stream_iter = llm.stream_reply(messages_snapshot, SARAH_SYSTEM_PROMPT).__aiter__()
        try:
            first_chunk = await stream_iter.__anext__()
            return stream_iter, first_chunk
        except StopAsyncIteration:
            return stream_iter, None
        except BaseException:
            await _close_async_iter(stream_iter)
            raise

    async def _acquire_first_chunk_hedged(
        messages_snapshot: list[dict[str, str]],
    ) -> tuple[AsyncIterator[str], str | None, bool]:
        """Fetch first token with a silent parallel hedge to mask upstream tail stalls."""
        total_timeout = max(0.05, settings.llm_first_token_timeout_sec)
        hedge_delay = min(settings.llm_hedge_delay_sec, total_timeout)
        deadline = time.perf_counter() + total_timeout

        primary = asyncio.create_task(_start_stream_first_chunk(messages_snapshot))
        hedge: asyncio.Task | None = None

        async def _cleanup_task(task: asyncio.Task | None) -> None:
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
                    loser_iter, _ = task.result()
                    await _close_async_iter(loser_iter)
                except BaseException:
                    pass

        try:
            done, _ = await asyncio.wait({primary}, timeout=hedge_delay)
            if primary in done:
                exc = primary.exception()
                if exc is None:
                    stream_iter, first_chunk = primary.result()
                    return stream_iter, first_chunk, False
                # Primary errored quickly; try a single clean retry if budget remains.
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    raise exc
                logger.warning(
                    "Primary LLM stream failed (%s) | callSid=%s | retrying silently",
                    exc,
                    call_sid,
                )
                hedge = asyncio.create_task(_start_stream_first_chunk(messages_snapshot))
                stream_iter, first_chunk = await asyncio.wait_for(hedge, timeout=remaining)
                return stream_iter, first_chunk, True

            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                await _cleanup_task(primary)
                raise asyncio.TimeoutError()

            logger.warning(
                "LLM TTFT >%.1fs | callSid=%s | launching silent hedged retry",
                hedge_delay,
                call_sid,
            )
            hedge = asyncio.create_task(_start_stream_first_chunk(messages_snapshot))
            pending = {primary, hedge}

            while pending:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    for t in pending:
                        await _cleanup_task(t)
                    raise asyncio.TimeoutError()

                done_set, pending = await asyncio.wait(
                    pending,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done_set:
                    for t in pending:
                        await _cleanup_task(t)
                    raise asyncio.TimeoutError()

                last_exc: BaseException | None = None
                for finished in done_set:
                    exc = finished.exception()
                    if exc is None:
                        stream_iter, first_chunk = finished.result()
                        for loser in pending:
                            await _cleanup_task(loser)
                        for other_done in done_set:
                            if other_done is not finished:
                                await _cleanup_task(other_done)
                        return stream_iter, first_chunk, (finished is hedge)
                    last_exc = exc

                if not pending and last_exc is not None:
                    raise last_exc

            raise asyncio.TimeoutError()
        except asyncio.CancelledError:
            await _cleanup_task(primary)
            await _cleanup_task(hedge)
            raise

    async def _stream_reply(
        messages_snapshot: list[dict[str, str]],
        t0: float,
    ) -> tuple[str, bool, float | None, bool]:
        marker_len = len(END_CALL_MARKER)
        buffer = ""
        spoken_parts: list[str] = []

        stream_iter, first_chunk, won_by_hedge = await _acquire_first_chunk_hedged(
            messages_snapshot
        )
        if first_chunk is None:
            await _close_async_iter(stream_iter)
            await send_json_safe({"type": "text", "token": "", "last": True})
            return "", False, None, won_by_hedge

        first_token_ms = (time.perf_counter() - t0) * 1000
        try:
            buffer += first_chunk
            if len(buffer) > marker_len:
                emit = buffer[:-marker_len]
                buffer = buffer[-marker_len:]
                if emit:
                    spoken_parts.append(emit)
                    await send_json_safe({"type": "text", "token": emit, "last": False})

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
        finally:
            await _close_async_iter(stream_iter)

        tail, should_end = _strip_end_marker(buffer)
        if tail:
            spoken_parts.append(tail)
        await send_json_safe({"type": "text", "token": tail, "last": True})
        return "".join(spoken_parts).strip(), should_end, first_token_ms, won_by_hedge

    async def run_streaming_turn(user_text: str) -> None:
        _append_user_message(history, user_text)
        messages_snapshot = list(history)
        t0 = time.perf_counter()

        try:
            full_reply, should_end, first_token_ms, won_by_hedge = await _stream_reply(
                messages_snapshot, t0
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
                "Sarah replied | callSid=%s | model=%s | ttft=%.0fms | total=%.0fms | hedged=%s | end=%s | text=%r",
                call_sid,
                llm.model,
                first_token_ms or total_ms,
                total_ms,
                won_by_hedge,
                should_end,
                full_reply,
            )

            if should_end:
                silence_guard.cancel()
                await send_end()
            else:
                wrapup = "anything else" in full_reply.lower()
                silence_guard.arm(wrapup=wrapup, spoken_text=full_reply)

        except asyncio.CancelledError:
            logger.info("Streaming turn cancelled (barge-in) | callSid=%s", call_sid)
            raise
        except asyncio.TimeoutError:
            logger.error("LLM turn timed out (primary + hedge) | callSid=%s", call_sid)
            fallback = "Sorry about the delay — could you say that one more time for me?"
            history.append({"role": "assistant", "content": fallback})
            await send_whole_text(fallback)
            silence_guard.arm(wrapup=False, spoken_text=fallback)
        except Exception as exc:
            logger.exception("LLM turn failed | callSid=%s | err=%s", call_sid, exc)
            fallback = "Sorry, I hit a quick snag on my end. Could you say that one more time?"
            history.append({"role": "assistant", "content": fallback})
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
        active_task = asyncio.create_task(run_streaming_turn(combined))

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
                    active_task = asyncio.create_task(run_streaming_turn(combined_preview))
                else:
                    cancel_active_turn()
                    debounce_task = asyncio.create_task(flush_debounced_prompts(delay_sec))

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
                cancel_debounce()
                pending_prompts.clear()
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
        cancel_debounce()
        cancel_active_turn()
