"""Milestone 1 Automated Test Suite — Streaming Voice, Barge-In, Hedged Retry & SilenceGuard.

Purpose:
    Offline pytest suite verifying Twilio `/health`, `/twiml`, and `/ws` Conversation
    Relay mechanics using a deterministic `FakeStreamingLLM` (no external network calls).

Key Test Coverage:
    - Token streaming, `[[END_CALL]]` clean hang-up, and blocking premature disconnect
      when Sarah's reply ends with a question.
    - Mid-speech barge-in (`interrupt`) history truncation to only what the caller heard.
    - Playback-aware `SilenceGuard` check-ins, history syncing, and cancellation on speech.
    - 2.5s silent hedged retry beating stalled primary streams without filler words.
    - Utterance coalescing, fragment debounce, user-turn merging, and ignoring `"Hello?"`
      check-ins while a response is already generating.

Run Command:
    `.venv/bin/python -m pytest tests/test_voice_streaming.py -v`
"""

import asyncio
from collections.abc import AsyncIterator
import time
import pytest
from fastapi.testclient import TestClient

from app.agent.llm_factory import build_voice_llm
from app.agent.prompts import END_CALL_MARKER
from app.config import Settings
from app.main import _append_user_message, _compute_debounce_sec, app
from app.telephony.silence_guard import (
    CHECKIN_1_TEXT,
    CHECKIN_2_TEXT,
    SILENCE_GOODBYE_TEXT,
    SilenceGuard,
    estimate_tts_playback_sec,
)


class FakeStreamingLLM:
    def __init__(self, replies: list[list[str]], delay_sec: float = 0.0) -> None:
        self.provider = "fake"
        self.model = "fake-flash"
        self._replies = list(replies)
        self._delay_sec = delay_sec
        self.seen_histories: list[list[dict[str, str]]] = []

    async def stream_reply(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[str]:
        self.seen_histories.append([dict(m) for m in messages])
        chunks = self._replies.pop(0) if self._replies else ["Okay."]
        for chunk in chunks:
            if self._delay_sec:
                await asyncio.sleep(self._delay_sec)
            yield chunk


def _test_settings(**overrides) -> Settings:
    defaults = dict(
        llm_provider="gemini",
        voice_model="gemini-3.1-flash-lite",
        vision_model="gemini-4-hydrogen",
        embedding_model="gemini-embedding-001",
        gemini_thinking_level="minimal",
        gemini_api_key="fake-key",
        openai_api_key="",
        anthropic_api_key="",
        database_url="sqlite+aiosqlite:///:memory:",
        photo_storage_dir="./data/test_photos",
        twilio_account_sid="",
        twilio_auth_token="",
        twilio_verify_service_sid="",
        twilio_phone_number="+15076906958",
        twilio_validate_signature=False,
        demo_fallback_pin="2468",
        mem0_api_key="",
        public_domain="",
        tts_provider="",
        tts_voice="",
        silence_checkin_1_sec=60.0,
        silence_checkin_2_sec=60.0,
        silence_final_sec=60.0,
        wrapup_silence_sec=60.0,
        llm_hedge_delay_sec=2.5,
        llm_first_token_timeout_sec=8.0,
        prompt_debounce_sec=0.0,
        prompt_fragment_debounce_sec=0.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.fixture(autouse=True)
def reset_app_state():
    app.state.llm_override = None
    app.state.db_override = None
    app.state.db = None
    app.state.settings_override = _test_settings()
    yield
    app.state.llm_override = None
    app.state.db_override = None
    app.state.db = None
    app.state.settings_override = None


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_health_and_twiml(client):
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["model"] == "gemini-3.1-flash-lite"

    twiml = client.post("/twiml", headers={"x-forwarded-host": "demo.trycloudflare.com"})
    assert twiml.status_code == 200
    assert "application/xml" in twiml.headers["content-type"]
    assert 'url="wss://demo.trycloudflare.com/ws"' in twiml.text
    assert 'interruptible="true"' in twiml.text
    assert 'interruptSensitivity="medium"' in twiml.text


def test_streaming_tokens_and_clean_end_call_marker(client):
    fake = FakeStreamingLLM(
        [
            ["I'm sorry to hear that. ", "First, is anyone hurt?"],
            ["Thanks for calling ClaimConnect. Take care! ", END_CALL_MARKER],
        ]
    )
    app.state.llm_override = fake

    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "setup", "callSid": "CA-STREAM-1"})
        ws.send_json({"type": "prompt", "voicePrompt": "Someone hit my parked car."})

        received = []
        while True:
            msg = ws.receive_json()
            received.append(msg)
            if msg["type"] == "text" and msg["last"] is True:
                break

        full_text = "".join(m["token"] for m in received)
        assert "is anyone hurt?" in full_text
        assert END_CALL_MARKER not in full_text

        ws.send_json({"type": "prompt", "voicePrompt": "No, goodbye."})
        second = []
        while True:
            msg = ws.receive_json()
            second.append(msg)
            if msg["type"] == "end":
                break

        spoken = "".join(m["token"] for m in second if m["type"] == "text")
        assert "Take care!" in spoken
        assert END_CALL_MARKER not in spoken
        assert second[-1] == {"type": "end"}


def test_interrupt_truncates_history_to_what_caller_heard(client):
    fake = FakeStreamingLLM(
        [
            ["I'm sorry to hear that. ", "First, is anyone hurt or in immediate danger?"],
            ["Glad nobody is hurt!"],
        ]
    )
    app.state.llm_override = fake

    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "setup", "callSid": "CA-INT-1"})
        ws.send_json({"type": "prompt", "voicePrompt": "Someone hit my car."})
        while True:
            msg = ws.receive_json()
            if msg["type"] == "text" and msg["last"] is True:
                break

        ws.send_json(
            {"type": "interrupt", "utteranceUntilInterrupt": "I'm sorry to hear that."}
        )
        ws.send_json({"type": "prompt", "voicePrompt": "Nobody is hurt."})
        while True:
            msg = ws.receive_json()
            if msg["type"] == "text" and msg["last"] is True:
                break

    second_history = fake.seen_histories[1]
    assert second_history[-2] == {"role": "assistant", "content": "I'm sorry to hear that."}
    assert second_history[-1] == {"role": "user", "content": "Nobody is hurt."}


def test_silence_guard_waits_for_tts_playback_and_records_checkins():
    assert estimate_tts_playback_sec("") == 0.0
    assert estimate_tts_playback_sec("x" * 130, chars_per_sec=13.0, buffer_sec=1.5) == pytest.approx(11.5)

    async def run():
        events: list[str] = []
        recorded: list[str] = []

        async def send_text(text: str) -> None:
            events.append(f"text:{text}")

        async def send_end() -> None:
            events.append("end")

        guard = SilenceGuard(
            send_text=send_text,
            send_end=send_end,
            checkin_1_sec=0.02,
            checkin_2_sec=0.02,
            final_sec=0.02,
            playback_chars_per_sec=1000.0,
            playback_buffer_sec=0.04,
            on_checkin=recorded.append,
        )
        t0 = time.perf_counter()
        guard.arm(wrapup=False, spoken_text="A" * 50)
        # Before playback buffer (0.09s) + checkin_1 (0.02s), nothing should have fired.
        await asyncio.sleep(0.05)
        early_count = len(events)
        await asyncio.sleep(0.30)
        elapsed = time.perf_counter() - t0
        return early_count, events, recorded, elapsed

    early_count, events, recorded, elapsed = asyncio.run(run())
    assert early_count == 0
    assert elapsed >= 0.20
    assert events == [
        f"text:{CHECKIN_1_TEXT}",
        f"text:{CHECKIN_2_TEXT}",
        f"text:{SILENCE_GOODBYE_TEXT}",
        "end",
    ]
    assert recorded == [CHECKIN_1_TEXT, CHECKIN_2_TEXT, SILENCE_GOODBYE_TEXT]


def test_silence_checkin_is_added_to_llm_history(client):
    """When caller replies 'Yeah, I'm here.' after a check-in, LLM sees the check-in in history."""
    fake = FakeStreamingLLM([["Great, go ahead whenever you're ready."]])
    app.state.settings_override = _test_settings(
        silence_checkin_1_sec=0.03,
        silence_checkin_2_sec=5.0,
        silence_final_sec=5.0,
    )
    app.state.llm_override = fake

    # Patch SilenceGuard playback delay to 0 in this test via short welcome + tiny wait
    from app.telephony import silence_guard as sg_mod

    orig_fn = sg_mod.estimate_tts_playback_sec
    sg_mod.estimate_tts_playback_sec = lambda *a, **kw: 0.0
    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "setup", "callSid": "CA-CHK-HIST"})
            checkin = ws.receive_json()
            assert checkin["token"] == CHECKIN_1_TEXT

            ws.send_json({"type": "prompt", "voicePrompt": "Yeah. I'm here."})
            while True:
                msg = ws.receive_json()
                if msg["type"] == "text" and msg["last"] is True:
                    break
    finally:
        sg_mod.estimate_tts_playback_sec = orig_fn

    seen = fake.seen_histories[0]
    assert seen[-2] == {"role": "assistant", "content": CHECKIN_1_TEXT}
    assert seen[-1] == {"role": "user", "content": "Yeah. I'm here."}


def test_silence_guard_cancels_when_caller_speaks():
    async def run():
        events: list[str] = []

        async def send_text(text: str) -> None:
            events.append(text)

        async def send_end() -> None:
            events.append("end")

        guard = SilenceGuard(
            send_text=send_text,
            send_end=send_end,
            checkin_1_sec=0.05,
            checkin_2_sec=0.05,
            final_sec=0.05,
            playback_chars_per_sec=0.0,
        )
        guard.arm(wrapup=False)
        await asyncio.sleep(0.01)
        guard.cancel()
        await asyncio.sleep(0.08)
        return events

    assert asyncio.run(run()) == []


def test_llm_factory_rejects_unknown_provider_and_missing_keys():
    with pytest.raises(ValueError, match="Unsupported LLM_PROVIDER"):
        build_voice_llm(_test_settings(llm_provider="unknown"))

    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        build_voice_llm(_test_settings(llm_provider="gemini", gemini_api_key=""))


def test_end_call_blocked_when_reply_ends_with_question(client):
    fake = FakeStreamingLLM(
        [
            ["That is a relief to hear. Is there anything else I can help with today? ", END_CALL_MARKER],
            ["Thanks for calling ClaimConnect. Goodbye! ", END_CALL_MARKER],
        ]
    )
    app.state.llm_override = fake

    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "setup", "callSid": "CA-Q-1"})
        ws.send_json({"type": "prompt", "voicePrompt": "Just kidding."})
        msgs = []
        while True:
            msg = ws.receive_json()
            msgs.append(msg)
            if msg["type"] == "text" and msg["last"] is True:
                break
        assert not any(m["type"] == "end" for m in msgs)

        # Follow-up "No" actually ends the call cleanly.
        ws.send_json({"type": "prompt", "voicePrompt": "No, thanks."})
        final = []
        while True:
            msg = ws.receive_json()
            final.append(msg)
            if msg["type"] == "end":
                break
        assert final[-1] == {"type": "end"}


def test_silent_hedged_retry_beats_stalled_primary_without_filler():
    class StallPrimaryFastHedgeLLM:
        provider = "fake"
        model = "fake-hedge"
        calls = 0

        async def stream_reply(self, messages, system_prompt):
            self.calls += 1
            call_num = self.calls
            if call_num == 1:
                await asyncio.sleep(0.5)
                yield "too slow"
            else:
                await asyncio.sleep(0.01)
                yield "First, is anyone hurt?"

    llm = StallPrimaryFastHedgeLLM()
    app.state.settings_override = _test_settings(
        llm_hedge_delay_sec=0.04,
        llm_first_token_timeout_sec=0.4,
    )
    app.state.llm_override = llm

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "setup", "callSid": "CA-HEDGE-1"})
            ws.send_json({"type": "prompt", "voicePrompt": "A new accident."})
            parts = []
            while True:
                msg = ws.receive_json()
                parts.append(msg["token"])
                if msg["last"] is True:
                    break
            combined = "".join(parts)
            assert "is anyone hurt?" in combined
            assert "One moment" not in combined
            assert llm.calls == 2


def test_prompt_coalescing_merges_split_utterances_into_one_llm_call():
    fake = FakeStreamingLLM([["I'm sorry someone rear-ended your car. Is anyone hurt?"]])
    app.state.settings_override = _test_settings(
        prompt_debounce_sec=0.06,
        prompt_fragment_debounce_sec=0.10,
    )
    app.state.llm_override = fake

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "setup", "callSid": "CA-COAL-1"})
            ws.send_json({"type": "prompt", "voicePrompt": "A person hit my car."})
            ws.send_json({"type": "prompt", "voicePrompt": "From the back."})

            parts = []
            while True:
                msg = ws.receive_json()
                parts.append(msg["token"])
                if msg["last"] is True:
                    break

    assert len(fake.seen_histories) == 1
    assert fake.seen_histories[0][-1] == {
        "role": "user",
        "content": "A person hit my car. From the back.",
    }


def test_fragment_debounce_and_consecutive_user_turn_merging():
    settings = _test_settings(prompt_debounce_sec=0.6, prompt_fragment_debounce_sec=1.0)
    assert _compute_debounce_sec("If I", settings) == 1.0
    assert _compute_debounce_sec("A person", settings) == 1.0
    assert _compute_debounce_sec("No.", settings) == 0.6
    assert _compute_debounce_sec("Yes", settings) == 0.6

    hist = [{"role": "assistant", "content": "Hi"}]
    _append_user_message(hist, "A person")
    _append_user_message(hist, "hit my car.")
    assert hist == [
        {"role": "assistant", "content": "Hi"},
        {"role": "user", "content": "A person hit my car."},
    ]


def test_checkin_hello_does_not_cancel_inflight_generation(client):
    fake = FakeStreamingLLM([["I'm here. First, is anyone hurt?"]], delay_sec=0.05)
    app.state.llm_override = fake

    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "setup", "callSid": "CA-HELLO-1"})
        ws.send_json({"type": "prompt", "voicePrompt": "A new accident."})
        ws.send_json({"type": "prompt", "voicePrompt": "Hello?"})

        parts = []
        while True:
            msg = ws.receive_json()
            parts.append(msg["token"])
            if msg["last"] is True:
                break

    assert "is anyone hurt?" in "".join(parts)
    assert len(fake.seen_histories) == 1
