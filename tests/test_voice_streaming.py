"""Tests for Step 4.3: streaming Sarah, barge-in cancellation, silence guard, and LLM factory."""

import asyncio
from collections.abc import AsyncIterator
import pytest
from fastapi.testclient import TestClient

from app.agent.llm_factory import build_voice_llm
from app.agent.prompts import END_CALL_MARKER
from app.config import Settings
from app.main import app
from app.telephony.silence_guard import (
    CHECKIN_1_TEXT,
    CHECKIN_2_TEXT,
    SILENCE_GOODBYE_TEXT,
    SilenceGuard,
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
        self.seen_histories.append(list(messages))
        chunks = self._replies.pop(0) if self._replies else ["Okay."]
        for chunk in chunks:
            if self._delay_sec:
                await asyncio.sleep(self._delay_sec)
            yield chunk


def _test_settings(**overrides) -> Settings:
    defaults = dict(
        llm_provider="gemini",
        voice_model="gemini-3.1-flash-lite",
        gemini_thinking_level="minimal",
        gemini_api_key="fake-key",
        openai_api_key="",
        anthropic_api_key="",
        public_domain="",
        tts_provider="",
        tts_voice="",
        silence_checkin_1_sec=60.0,
        silence_checkin_2_sec=60.0,
        silence_final_sec=60.0,
        wrapup_silence_sec=60.0,
        llm_first_token_timeout_sec=3.5,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.fixture(autouse=True)
def reset_app_state():
    app.state.llm_override = None
    app.state.settings_override = _test_settings()
    yield
    app.state.llm_override = None
    app.state.settings_override = None


def test_health_and_twiml():
    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["model"] == "gemini-3.1-flash-lite"

    twiml = client.post("/twiml", headers={"x-forwarded-host": "demo.trycloudflare.com"})
    assert twiml.status_code == 200
    assert "application/xml" in twiml.headers["content-type"]
    assert 'url="wss://demo.trycloudflare.com/ws"' in twiml.text
    assert 'interruptible="true"' in twiml.text


def test_streaming_tokens_and_clean_end_call_marker():
    fake = FakeStreamingLLM(
        [
            ["I'm sorry to hear that. ", "First, is anyone hurt?"],
            ["Thanks for calling ClaimConnect. Take care! ", END_CALL_MARKER],
        ]
    )
    app.state.llm_override = fake
    client = TestClient(app)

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

        # Second turn triggers [[END_CALL]] -> stripped from TTS + sends {"type": "end"}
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


def test_interrupt_truncates_history_to_what_caller_heard():
    fake = FakeStreamingLLM(
        [
            ["I'm sorry to hear that. ", "First, is anyone hurt or in immediate danger?"],
            ["Glad nobody is hurt!"],
        ]
    )
    app.state.llm_override = fake
    client = TestClient(app)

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


def test_silence_guard_anti_loop_and_disconnect():
    async def run():
        events: list[str] = []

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
        )
        guard.arm(wrapup=False)
        await asyncio.sleep(0.12)
        return events

    events = asyncio.run(run())
    assert events == [
        f"text:{CHECKIN_1_TEXT}",
        f"text:{CHECKIN_2_TEXT}",
        f"text:{SILENCE_GOODBYE_TEXT}",
        "end",
    ]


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


def test_end_call_blocked_when_reply_ends_with_question():
    fake = FakeStreamingLLM(
        [
            ["That is a relief to hear. Is there anything else I can help with today? ", END_CALL_MARKER],
            ["Thanks for calling ClaimConnect. Goodbye! ", END_CALL_MARKER],
        ]
    )
    app.state.llm_override = fake
    client = TestClient(app)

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


def test_ttft_timeout_speaks_filler_and_retries_once():
    class StallOnceLLM:
        provider = "fake"
        model = "fake-stall"
        calls = 0

        async def stream_reply(self, messages, system_prompt):
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(0.2)
                yield "too late"
            else:
                yield "First, is anyone hurt?"

    llm = StallOnceLLM()
    app.state.settings_override = _test_settings(llm_first_token_timeout_sec=0.04)
    app.state.llm_override = llm
    client = TestClient(app)

    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "setup", "callSid": "CA-STALL-1"})
        ws.send_json({"type": "prompt", "voicePrompt": "A new accident."})
        filler = ws.receive_json()
        assert filler["type"] == "text"
        assert "One moment" in filler["token"]

        parts = []
        while True:
            msg = ws.receive_json()
            parts.append(msg["token"])
            if msg["last"] is True:
                break
        assert "is anyone hurt?" in "".join(parts)
        assert llm.calls == 2


def test_checkin_hello_does_not_cancel_inflight_generation():
    fake = FakeStreamingLLM([["I'm here. First, is anyone hurt?"]], delay_sec=0.05)
    app.state.llm_override = fake
    client = TestClient(app)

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
