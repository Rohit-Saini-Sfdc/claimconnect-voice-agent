"""Bounded anti-loop silence guard & post-wrap-up auto-disconnect (FR-13)."""

import asyncio
from collections.abc import Awaitable, Callable

CHECKIN_1_TEXT = "Take your time — I'm still here whenever you're ready."
CHECKIN_2_TEXT = "Just checking — are you still on the line?"
SILENCE_GOODBYE_TEXT = (
    "It sounds like we may have lost our connection. "
    "Feel free to call back anytime. Take care!"
)
WRAPUP_GOODBYE_TEXT = "Thanks for calling ClaimConnect A I. Take care and have a great day!"


class SilenceGuard:
    """Monitors caller inactivity without ever repeating the previous question in a loop."""

    def __init__(
        self,
        send_text: Callable[[str], Awaitable[None]],
        send_end: Callable[[], Awaitable[None]],
        checkin_1_sec: float = 12.0,
        checkin_2_sec: float = 12.0,
        final_sec: float = 8.0,
        wrapup_sec: float = 8.0,
    ) -> None:
        self._send_text = send_text
        self._send_end = send_end
        self._checkin_1_sec = checkin_1_sec
        self._checkin_2_sec = checkin_2_sec
        self._final_sec = final_sec
        self._wrapup_sec = wrapup_sec
        self._task: asyncio.Task | None = None

    def cancel(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    def arm(self, wrapup: bool = False) -> None:
        """Start waiting for caller input after Sarah finishes speaking."""
        self.cancel()
        self._task = asyncio.create_task(
            self._run_wrapup() if wrapup else self._run_normal()
        )

    async def _run_normal(self) -> None:
        try:
            await asyncio.sleep(self._checkin_1_sec)
            await self._send_text(CHECKIN_1_TEXT)

            await asyncio.sleep(self._checkin_2_sec)
            await self._send_text(CHECKIN_2_TEXT)

            await asyncio.sleep(self._final_sec)
            await self._send_text(SILENCE_GOODBYE_TEXT)
            await self._send_end()
        except asyncio.CancelledError:
            return

    async def _run_wrapup(self) -> None:
        try:
            await asyncio.sleep(self._wrapup_sec)
            await self._send_text(WRAPUP_GOODBYE_TEXT)
            await self._send_end()
        except asyncio.CancelledError:
            return
