"""Hybrid Caller Identity Verification Service (`FR-04`, `GR-02`).

Purpose:
    Verifies caller identity before unlocking any policy or claim data. Uses Twilio
    Verify v2 SMS OTP when configured (`TWILIO_VERIFY_SERVICE_SID`) and gracefully
    supports deterministic fallback PIN verification (configured via
    `DEMO_FALLBACK_PIN` in env/Railway or caller phone's last 4 digits) when Verify
    is not configured or SMS cannot be delivered.

Entry Point(s):
    - `VerificationService(settings).send_otp(caller_phone) -> SendOtpResult`
    - `VerificationService(settings).check_code(caller_phone, raw_input) -> VerifyCodeResult`

Important Classes & Functions:
    - `extract_digits(raw_text)`: Normalizes spoken number words ("two four six eight")
      and DTMF strings into clean numeric verification codes.
    - `VerificationService.twilio_verify_configured()`: Checks whether Twilio Account
      SID, Auth Token, and Verify Service SID are all present.
    - `VerificationService._valid_fallback_pins()`: Computes accepted demo/last-4 PINs.
    - `SendOtpResult` / `VerifyCodeResult`: Structured outcome dataclasses.

Used By:
    - `app/agent/tool_registry.py` (`_tool_send_verification_otp`,
      `_tool_verify_caller_code`).
"""

import asyncio
from dataclasses import dataclass
import logging
import re

from app.config import Settings
from app.db.seed import normalize_phone

logger = logging.getLogger("claimconnect.verify")

MAX_VERIFY_ATTEMPTS = 3

SPOKEN_DIGITS: dict[str, str] = {
    "zero": "0",
    "oh": "0",
    "o": "0",
    "one": "1",
    "two": "2",
    "to": "2",
    "too": "2",
    "three": "3",
    "four": "4",
    "for": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "ate": "8",
    "nine": "9",
}


AMBIGUOUS_DIGIT_WORDS = frozenset({"oh", "o", "to", "too", "for", "ate"})


def extract_digits(raw: str) -> str:
    """Convert spoken digit words or formatted keypad strings into pure digits.

    Protects numeric codes from English filler homophones like 'oh', 'to', 'for', 'ate'
    (e.g. 'Oh, my code for verification is 2468' -> '2468', not '042468').
    """
    text = (raw or "").strip().lower()
    if not text:
        return ""

    # Fast path: if numeric digits already form a full 4..8 digit code (e.g. "2468" or "2-4-6-8"),
    # extract numeric digits directly so surrounding English words never corrupt the code.
    numeric_only = "".join(re.findall(r"\d+", text))
    if 4 <= len(numeric_only) <= 8:
        return numeric_only

    tokens = re.findall(r"[a-z]+|\d+", text)
    is_digit_tok = [tok.isdigit() or tok in SPOKEN_DIGITS for tok in tokens]
    out: list[str] = []
    for idx, tok in enumerate(tokens):
        if tok.isdigit():
            out.append(tok)
        elif tok in SPOKEN_DIGITS:
            if tok in AMBIGUOUS_DIGIT_WORDS:
                # Only treat 'oh'/'to'/'for'/'ate' as a spoken digit when adjacent to another digit token
                prev_ok = idx > 0 and is_digit_tok[idx - 1]
                next_ok = idx + 1 < len(tokens) and is_digit_tok[idx + 1]
                if not (prev_ok or next_ok):
                    continue
            out.append(SPOKEN_DIGITS[tok])
    return "".join(out)


@dataclass(frozen=True)
class SendOtpResult:
    channel: str  # "sms_otp" | "pin_fallback"
    sent: bool
    note: str


@dataclass(frozen=True)
class VerifyCodeResult:
    verified: bool
    method: str  # "sms_otp" | "pin_fallback" | "none"
    note: str


class VerificationService:
    """Handles Twilio Verify SMS OTP with automatic graceful fallback to demo PIN."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def twilio_verify_configured(self) -> bool:
        return bool(
            self._settings.twilio_account_sid
            and self._settings.twilio_auth_token
            and self._settings.twilio_verify_service_sid
        )

    def _valid_fallback_pins(self, caller_phone: str) -> set[str]:
        pins: set[str] = set()
        configured = extract_digits(self._settings.demo_fallback_pin)
        if configured:
            pins.add(configured)
        phone_digits = re.sub(r"\D", "", caller_phone or "")
        if len(phone_digits) >= 4:
            pins.add(phone_digits[-4:])
        return pins

    async def send_otp(self, caller_phone: str) -> SendOtpResult:
        e164 = normalize_phone(caller_phone)
        if not self.twilio_verify_configured or not e164.startswith("+"):
            return SendOtpResult(
                channel="pin_fallback",
                sent=False,
                note="Twilio Verify unavailable; use fallback demo PIN.",
            )

        def _call_twilio_send() -> str:
            from twilio.rest import Client

            client = Client(
                self._settings.twilio_account_sid,
                self._settings.twilio_auth_token,
            )
            verification = client.verify.v2.services(
                self._settings.twilio_verify_service_sid
            ).verifications.create(to=e164, channel="sms")
            return str(verification.status)

        try:
            status = await asyncio.to_thread(_call_twilio_send)
            logger.info("Twilio Verify OTP dispatched | status=%s", status)
            return SendOtpResult(
                channel="sms_otp",
                sent=True,
                note=f"SMS verification code sent ({status}).",
            )
        except Exception as exc:
            logger.warning("Twilio Verify send failed; falling back to PIN: %s", exc)
            return SendOtpResult(
                channel="pin_fallback",
                sent=False,
                note="SMS code could not be delivered; fallback demo PIN enabled.",
            )

    async def check_code(
        self,
        caller_phone: str,
        raw_code: str,
        otp_was_sent: bool = False,
    ) -> VerifyCodeResult:
        digits = extract_digits(raw_code)
        if not digits:
            return VerifyCodeResult(
                verified=False,
                method="none",
                note="No digits detected in provided code.",
            )

        # Always check demo fallback PIN (4 digits) cleanly if caller provides PIN
        if digits in self._valid_fallback_pins(caller_phone):
            return VerifyCodeResult(
                verified=True,
                method="pin_fallback",
                note="Verified with fallback PIN.",
            )

        e164 = normalize_phone(caller_phone)
        if otp_was_sent and self.twilio_verify_configured and e164.startswith("+"):
            def _call_twilio_check() -> str:
                from twilio.rest import Client

                client = Client(
                    self._settings.twilio_account_sid,
                    self._settings.twilio_auth_token,
                )
                check = client.verify.v2.services(
                    self._settings.twilio_verify_service_sid
                ).verification_checks.create(to=e164, code=digits)
                return str(check.status)

            try:
                status = await asyncio.to_thread(_call_twilio_check)
                if status == "approved":
                    return VerifyCodeResult(
                        verified=True,
                        method="sms_otp",
                        note="Verified via Twilio Verify SMS OTP.",
                    )
            except Exception as exc:
                logger.warning("Twilio Verify check error: %s", exc)

        return VerifyCodeResult(
            verified=False,
            method="none",
            note="Verification code did not match.",
        )
