"""Twilio REST helpers: X-Twilio-Signature validation and best-effort SMS claim receipts (FR-12)."""

import asyncio
from dataclasses import dataclass
import logging

from app.config import Settings
from app.db.seed import normalize_phone

logger = logging.getLogger("claimconnect.twilio")


def validate_twilio_request(
    *,
    auth_token: str,
    url: str,
    params: dict[str, str],
    signature: str,
) -> bool:
    if not auth_token or not signature:
        return False
    from twilio.request_validator import RequestValidator

    return bool(RequestValidator(auth_token).validate(url, params, signature))


@dataclass(frozen=True)
class SmsReceiptResult:
    status: str  # "sent" | "skipped_carrier_restriction" | "failed"
    message_sid: str | None = None
    note: str = ""


async def send_claim_receipt_sms(
    settings: Settings,
    *,
    to_phone: str,
    claim_number: str,
    claim_status: str,
    photo_count: int = 0,
) -> SmsReceiptResult:
    """Attempt best-effort outbound SMS receipt without ever crashing the voice call (FR-12)."""
    e164_to = normalize_phone(to_phone)
    e164_from = normalize_phone(settings.twilio_phone_number)
    if (
        not settings.twilio_account_sid
        or not settings.twilio_auth_token
        or not e164_from
        or not e164_to.startswith("+")
    ):
        return SmsReceiptResult(
            status="skipped_carrier_restriction",
            note="Twilio outbound SMS not configured locally; receipt displayed on Dashboard.",
        )

    status_label = claim_status.replace("_", " ").title()
    body = (
        f"ClaimConnect AI: Your claim {claim_number} is {status_label}. "
        f"Photos attached: {photo_count}. An adjuster will follow up with next steps."
    )

    def _send() -> str:
        from twilio.rest import Client

        client = Client(settings.twilio_account_sid, settings.twilio_auth_token)
        msg = client.messages.create(body=body, from_=e164_from, to=e164_to)
        return str(msg.sid)

    try:
        sid = await asyncio.to_thread(_send)
        logger.info("Outbound SMS receipt sent | claim=%s | sid=%s", claim_number, sid)
        return SmsReceiptResult(status="sent", message_sid=sid, note="SMS receipt delivered.")
    except Exception as exc:
        err_str = str(exc)
        # Error 30034 (US A2P 10DLC unregistered) or 21608 (Trial unverified number)
        if any(code in err_str for code in ("30034", "21608", "21408", "30007")):
            logger.warning(
                "SMS receipt skipped due to carrier/trial restriction | claim=%s | err=%s",
                claim_number,
                err_str[:160],
            )
            return SmsReceiptResult(
                status="skipped_carrier_restriction",
                note="Carrier/A2P or Trial restriction; full receipt available on Dashboard.",
            )
        logger.warning("SMS receipt failed cleanly | claim=%s | err=%s", claim_number, err_str[:160])
        return SmsReceiptResult(status="failed", note=err_str[:200])
