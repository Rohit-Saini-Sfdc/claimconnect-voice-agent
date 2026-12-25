"""Playback-Aware Anti-Loop Silence Guard & Auto-Disconnect Timer (`FR-13`).

Purpose:
    Prevents awkward infinite re-prompting loops or dead phone lines during silence.
    Delays timers by Sarah's estimated TTS playback duration so she never interrupts
    herself, sends at most two warm check-ins (+15s, +15s), and gracefully ends the
    call after continued silence or 10s of post-wrap-up silence.

Entry Point(s):
    - `SilenceGuard(...)`: Instantiated per call inside `app/main.py` (`/ws`).

Important Functions & Methods:
    - `estimate_tts_playback_sec(text)`: Estimates Twilio TTS speaking duration
      (`len(text)/13.0 + 1.5s`) before starting the silence countdown.
    - `SilenceGuard.arm(wrapup=False, spoken_text="")`: Starts normal check-in timer
      or short post-wrap-up disconnect timer.
    - `SilenceGuard.cancel()`: Cancels any active timer when caller speaks, presses
      DTMF, or texts an MMS photo.
    - `SilenceGuard._emit_checkin()`: Speaks check-in text and logs it into LLM
      history so replies like "Yeah, I'm here" are understood in context.

Used By:
    - `app/main.py` (`/ws`), `app/telephony/call_registry.py` (via callbacks), and
      `tests/test_voice_streaming.py`.
"""

import asyncio
from collections.abc import Awaitable, Callable

CHECKIN_1_TEXT = "Take your time — I'm still here whenever you're ready."
CHECKIN_2_TEXT = "Just checking — are you still on the line?"
SILENCE_GOODBYE_TEXT = (
    "It sounds like we may have lost our connection. "
    "Feel free to call back anytime. Take care!"
)
WRAPUP_GOODBYE_TEXT = "Thanks for calling ClaimConnect A I. Take care and have a great day!"


def estimate_tts_playback_sec(
    text: str,
    chars_per_sec: float = 13.0,
    buffer_sec: float = 1.5,
) -> float:
    """Estimate how long Twilio TTS takes to speak `text` before caller silence starts."""
    cleaned = text.strip()
    if not cleaned or chars_per_sec <= 0:
        return 0.0
    return (len(cleaned) / chars_per_sec) + buffer_sec


class SilenceGuard:
    """Monitors caller inactivity after TTS finishes without ever repeating questions."""

    def __init__(
        self,
        send_text: Callable[[str], Awaitable[None]],
        send_end: Callable[[], Awaitable[None]],
        checkin_1_sec: float = 15.0,
        checkin_2_sec: float = 15.0,
        final_sec: float = 10.0,
        wrapup_sec: float = 10.0,
        playback_chars_per_sec: float = 13.0,
        playback_buffer_sec: float = 1.5,
        on_checkin: Callable[[str], None] | None = None,
    ) -> None:
        self._send_text = send_text
        self._send_end = send_end
        self._checkin_1_sec = checkin_1_sec
        self._checkin_2_sec = checkin_2_sec
        self._final_sec = final_sec
        self._wrapup_sec = wrapup_sec
        self._playback_chars_per_sec = playback_chars_per_sec
        self._playback_buffer_sec = playback_buffer_sec
        self._on_checkin = on_checkin
        self._task: asyncio.Task | None = None

    def _tts_delay(self, spoken_text: str) -> float:
        return estimate_tts_playback_sec(
            spoken_text,
            chars_per_sec=self._playback_chars_per_sec,
            buffer_sec=self._playback_buffer_sec,
        )

    def cancel(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    def arm(self, wrapup: bool = False, spoken_text: str = "") -> None:
        """Start waiting for caller input after estimated TTS playback completes."""
        self.cancel()
        initial_playback_delay = self._tts_delay(spoken_text)
        self._task = asyncio.create_task(
            self._run_wrapup(initial_playback_delay)
            if wrapup
            else self._run_normal(initial_playback_delay)
        )

    async def _emit_checkin(self, text: str) -> None:
        if self._on_checkin:
            self._on_checkin(text)
        await self._send_text(text)

    async def _run_normal(self, initial_playback_delay: float) -> None:
        try:
            await asyncio.sleep(initial_playback_delay + self._checkin_1_sec)
            await self._emit_checkin(CHECKIN_1_TEXT)

            await asyncio.sleep(self._tts_delay(CHECKIN_1_TEXT) + self._checkin_2_sec)
            await self._emit_checkin(CHECKIN_2_TEXT)

            await asyncio.sleep(self._tts_delay(CHECKIN_2_TEXT) + self._final_sec)
            await self._emit_checkin(SILENCE_GOODBYE_TEXT)
            await self._send_end()
        except asyncio.CancelledError:
            return

    async def _run_wrapup(self, initial_playback_delay: float) -> None:
        try:
            await asyncio.sleep(initial_playback_delay + self._wrapup_sec)
            await self._emit_checkin(WRAPUP_GOODBYE_TEXT)
            await self._send_end()
        except asyncio.CancelledError:
            return
