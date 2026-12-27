"""Inbound MMS Webhook (`POST /mms`) & Shared Mid-Call / Out-of-Call Photo Bridge.

Purpose:
    Receives Twilio MMS image webhooks during or after a call, downloads media
    securely, enforces `GR-02` auth and size/count limits, runs observable-only
    `GR-03` Vision analysis, persists `PhotoEvidence`, invalidates stale `GR-04`
    digests, injects photo facts into the live call state (without resetting context),
    and emits Dashboard SSE updates.

Entry Point(s):
    - `build_mms_router(...) -> APIRouter`: Mounts `POST /mms` on the FastAPI app.
    - `process_inbound_photo(...)`: Shared photo pipeline also reused by the
      Dashboard's direct upload endpoint (`POST /api/photos/upload`).

Important Functions:
    - `download_twilio_media(url, settings)`: Fetches MMS image bytes using Twilio
      Basic Auth while following Twilio's 307 redirect to S3.
    - `process_inbound_photo(...)`: Sends `< 1s` anti-dead-air TTS filler on active
      verified calls, saves image to `PHOTO_STORAGE_DIR`, runs Vision, updates DB &
      live `session.state["history"]`, speaks summary over `/ws`, and publishes SSE.

Used By:
    - `app/main.py` (mounts router) and `app/api/dashboard_routes.py` (reuses
      `process_inbound_photo`).
"""

from datetime import datetime, timezone
import asyncio
import json
import logging
from pathlib import Path
import re
from typing import Any
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
import httpx
from sqlalchemy import desc, select

from app.agent.vision_service import (
    ObservableDamageAssessment,
    VisionAnalyzer,
    format_spoken_vision_summary,
)
from app.config import Settings
from app.db.database import Database
from app.db.models import Claim, PhotoEvidence
from app.db.seed import mask_phone, normalize_phone
from app.services.audit_service import log_guardrail_event
from app.services.claim_service import invalidate_call_digests, upsert_draft_claim
from app.services.telemetry_service import DashboardEventBus
from app.telephony.call_registry import ActiveCallRegistry
from app.telephony.twilio_clients import validate_twilio_request

logger = logging.getLogger("claimconnect.mms")

ALLOWED_IMAGE_MIMES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_PHOTOS_PER_CLAIM = 5
ANTI_DEAD_AIR_FILLER = "Got your photo — give me just a second to take a look."
NO_PHOTO_SMS_NUDGE = (
    "I received your text, though I didn't see a photo attached. "
    "Feel free to attach a damage image or we can keep going without one."
)
CLAIM_NUMBER_RE = re.compile(r"\b(CLM-\d{4,})\b", re.IGNORECASE)

EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response/>'


def extract_claim_number_hint(body: str | None) -> str | None:
    """Return an explicit CLM-XXXX claim number from an MMS caption, if present."""
    if not body:
        return None
    m = CLAIM_NUMBER_RE.search(body)
    return m.group(1).upper() if m else None


async def download_twilio_media(
    url: str,
    settings: Settings,
) -> bytes:
    """Download inbound MMS media bytes (follows Twilio 307 redirect to S3)."""
    auth = None
    if settings.twilio_account_sid and settings.twilio_auth_token:
        auth = (settings.twilio_account_sid, settings.twilio_auth_token)
    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
        resp = await client.get(url, auth=auth)
        resp.raise_for_status()
        if len(resp.content) > MAX_IMAGE_BYTES:
            raise ValueError("Image exceeds 10 MB size limit.")
        return resp.content


async def process_inbound_photo(
    *,
    from_phone: str,
    image_bytes: bytes,
    mime_type: str,
    message_sid: str,
    db: Database,
    settings: Settings,
    call_registry: ActiveCallRegistry,
    event_bus: DashboardEventBus,
    vision: VisionAnalyzer,
    caption_text: str | None = None,
) -> dict[str, Any]:
    """Attach an image to an active verified call (mid-call bridge) or caller's latest open claim."""
    normalized_phone = normalize_phone(from_phone)
    clean_mime = (mime_type or "").split(";")[0].strip().lower()
    if clean_mime not in ALLOWED_IMAGE_MIMES:
        return {"ok": False, "error": f"Unsupported media type: {clean_mime}"}
    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
        return {"ok": False, "error": "Image is empty or exceeds 10 MB limit."}

    session = call_registry.get_by_phone(normalized_phone)
    active_call = session is not None

    # GR-02: Never link/save photo data onto an unverified active call's policy
    if session is not None and not session.state.get("is_verified", False):
        session.cancel_silence()
        notice = (
            "I received your photo — as soon as we finish verifying your identity, "
            "I can attach damage photos to your claim."
        )
        await session.send_text(notice)
        session.arm_silence(False, notice)
        return {"ok": False, "error": "Caller is not verified yet (GR-02)."}

    # Step 1 (< 1s): Anti-dead-air spoken acknowledgment for active verified call
    if session is not None:
        session.cancel_silence()
        try:
            await session.send_text(ANTI_DEAD_AIR_FILLER)
        except Exception as exc:
            logger.warning("Failed to push mid-call filler: %s", exc)

    # Step 2: Resolve target claim/draft in DB
    target_claim_id: str | None = None
    call_sid = session.call_sid if session is not None else None

    async with db.session() as sess:
        if session is not None:
            policy_id = session.state.get("policy_id")
            if not policy_id:
                return {"ok": False, "error": "No verified policy loaded on active call."}
            existing_id = (
                session.state.get("submitted_claim_id")
                or session.state.get("draft_claim_id")
            )
            if existing_id:
                claim_row = (
                    await sess.execute(select(Claim).where(Claim.claim_id == existing_id))
                ).scalar_one_or_none()
            else:
                claim_row = None

            if claim_row is None:
                claim_row = await upsert_draft_claim(
                    sess,
                    policy_id=policy_id,
                    caller_phone=normalized_phone,
                    call_sid=session.call_sid,
                    vehicle_id=session.state.get("selected_vehicle_id"),
                    photo_evidence_status="attached",
                )
                session.state["draft_claim_id"] = claim_row.claim_id
            target_claim_id = claim_row.claim_id
        else:
            # Out-of-call MMS: check explicit CLM-XXXX caption first (scoped strictly
            # to this caller's phone), then fall back to most recently updated open claim.
            claim_row = None
            requested_claim_num = extract_claim_number_hint(caption_text)
            if requested_claim_num:
                claim_row = (
                    await sess.execute(
                        select(Claim).where(
                            Claim.caller_phone == normalized_phone,
                            Claim.claim_number == requested_claim_num,
                            Claim.status != "closed",
                        )
                    )
                ).scalar_one_or_none()
            if claim_row is None:
                claim_row = (
                    await sess.execute(
                        select(Claim)
                        .where(
                            Claim.caller_phone == normalized_phone,
                            Claim.status != "closed",
                        )
                        .order_by(desc(Claim.updated_at))
                    )
                ).scalars().first()
            if claim_row is None:
                return {
                    "ok": False,
                    "error": "No active call or open claim/draft found for this phone number.",
                }
            target_claim_id = claim_row.claim_id

        # Enforce max 5 photos per claim
        existing_photos = (
            await sess.execute(
                select(PhotoEvidence).where(PhotoEvidence.claim_id == target_claim_id)
            )
        ).scalars().all()
        if len(existing_photos) >= MAX_PHOTOS_PER_CLAIM:
            if session is not None:
                msg = "You've already attached the maximum of five photos for this claim."
                await session.send_text(msg)
                session.arm_silence(False, msg)
            return {"ok": False, "error": f"Maximum {MAX_PHOTOS_PER_CLAIM} photos reached."}

    # Step 3: Persist raw photo file on disk/volume
    photo_id = str(uuid.uuid4())
    ext = ALLOWED_IMAGE_MIMES[clean_mime]
    storage_root = Path(settings.photo_storage_dir) / str(target_claim_id)
    storage_root.mkdir(parents=True, exist_ok=True)
    file_path = storage_root / f"{photo_id}{ext}"
    file_path.write_bytes(image_bytes)

    # Step 4: Run GR-03 observable-only Vision analysis (strict 22s outer ceiling so caller never hangs)
    try:
        assessment: ObservableDamageAssessment = await asyncio.wait_for(
            vision.analyze_damage(image_bytes, clean_mime),
            timeout=22.0,
        )
    except Exception as exc:
        logger.exception("Vision analysis failed; falling back to safe metadata: %s", exc)
        assessment = ObservableDamageAssessment(
            is_vehicle_photo=True,
            damaged_areas=["vehicle exterior"],
            observable_damage=["photo received and saved for adjuster inspection"],
            severity_band="unclear",
            image_quality_note="automated vision temporarily unavailable",
        )

    assessment_dict = assessment.model_dump()

    # Step 5: Persist PhotoEvidence, update Claim, invalidate old GR-04 digests, log GR-03 audit
    async with db.session() as sess:
        photo_row = PhotoEvidence(
            photo_id=photo_id,
            claim_id=str(target_claim_id),
            call_sid=call_sid,
            twilio_message_sid=message_sid,
            media_content_type=clean_mime,
            storage_path=str(file_path),
            vision_summary_json=json.dumps(assessment_dict),
        )
        sess.add(photo_row)

        claim_row = (
            await sess.execute(select(Claim).where(Claim.claim_id == target_claim_id))
        ).scalar_one()
        claim_row.photo_evidence_status = "attached"
        claim_row.updated_at = datetime.now(timezone.utc)

        if call_sid:
            await invalidate_call_digests(sess, call_sid)

        await log_guardrail_event(
            sess,
            call_sid or f"mms-{message_sid or photo_id[:8]}",
            "GR-03",
            "enforced",
            f"Vision photo {photo_id[:8]} analyzed (observable-only, no fault/cost): "
            f"{', '.join(assessment.observable_damage[:2]) or 'saved'}.",
            claim_id=str(target_claim_id),
        )

    photo_payload = {
        "photo_id": photo_id,
        "claim_id": str(target_claim_id),
        "call_sid": call_sid,
        "caller_phone_masked": mask_phone(normalized_phone),
        "photo_url": f"/api/photos/{photo_id}",
        "media_content_type": clean_mime,
        "vision_summary": assessment_dict,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    }

    # Step 6: Update live call session & speak observable damage confirmation
    spoken_reply = ""
    if session is not None:
        first_photo = len(session.photos) == 0
        spoken_reply = format_spoken_vision_summary(
            assessment, include_disclaimer=first_photo
        )
        session.photos.append(photo_payload)
        session.state["photo_evidence_status"] = "attached"
        session.state["photo_decision_made"] = True
        session.state["confirmation_digest"] = None
        session.state["summary_read_back"] = False
        session.state["history"] = [
            *list(session.state.get("history") or []),
            {
                "role": "user",
                "content": f"[Caller texted a damage photo via MMS. Observable facts: {json.dumps(assessment_dict)}]",
            },
            {"role": "assistant", "content": spoken_reply},
        ]
        session.transcript.append(
            {
                "speaker": "caller",
                "text": "[Sent MMS damage photo]",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        session.transcript.append(
            {
                "speaker": "elena",
                "text": spoken_reply,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        try:
            await session.send_text(spoken_reply)
            session.arm_silence(False, spoken_reply)
        except Exception as exc:
            logger.warning("Failed to speak vision confirmation on active WS: %s", exc)

    # Step 7: Broadcast real-time SSE update to Live Adjuster Dashboard (<500ms)
    event_bus.publish("photo_attached", photo_payload)
    if session is not None:
        event_bus.publish("stage_changed", session.to_dashboard_dict())

    return {
        "ok": True,
        "active_call": active_call,
        "photo": photo_payload,
        "spoken_reply": spoken_reply,
    }


def build_mms_router(
    *,
    get_settings,
    ensure_db,
    get_call_registry,
    get_event_bus,
    get_vision,
) -> APIRouter:
    router = APIRouter()

    @router.post("/mms")
    async def inbound_mms(request: Request):
        settings: Settings = get_settings()
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}

        if settings.twilio_validate_signature:
            sig = request.headers.get("X-Twilio-Signature", "")
            if not validate_twilio_request(
                auth_token=settings.twilio_auth_token,
                url=str(request.url),
                params=params,
                signature=sig,
            ):
                raise HTTPException(status_code=403, detail="Invalid Twilio signature")

        if not settings.calls_enabled:
            logger.info("Ignored inbound /mms while CALLS_ENABLED=false")
            return Response(content=EMPTY_TWIML, media_type="application/xml")

        from_phone = params.get("From", "")
        message_sid = params.get("MessageSid", "")
        body_text = params.get("Body", "").strip()
        try:
            num_media = int(params.get("NumMedia", "0"))
        except ValueError:
            num_media = 0

        registry = get_call_registry()
        bus = get_event_bus()

        if num_media <= 0:
            normalized = normalize_phone(from_phone)
            active_session = registry.get_by_phone(normalized)
            if active_session is not None:
                active_session.cancel_silence()
                if active_session.state.get("is_verified", False):
                    nudge = NO_PHOTO_SMS_NUDGE
                else:
                    nudge = (
                        "I received your text — once we finish verifying your identity, "
                        "feel free to attach a damage photo or we can keep going."
                    )
                active_session.transcript.append(
                    {
                        "speaker": "caller",
                        "text": "[Sent SMS without photo attachment]",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )
                active_session.transcript.append(
                    {
                        "speaker": "elena",
                        "text": nudge,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )
                try:
                    await active_session.send_text(nudge)
                    active_session.arm_silence(False, nudge)
                except Exception as exc:
                    logger.warning("Failed pushing plain-SMS nudge on active WS: %s", exc)
                bus.publish("stage_changed", active_session.to_dashboard_dict())
                logger.info(
                    "Inbound plain SMS nudged active caller on /mms | from=%s",
                    mask_phone(from_phone),
                )
            else:
                logger.info(
                    "Inbound SMS with no media ignored on /mms | from=%s",
                    mask_phone(from_phone),
                )
            return Response(content=EMPTY_TWIML, media_type="application/xml")

        db = await ensure_db(settings)
        vision = get_vision(settings)

        for idx in range(min(num_media, MAX_PHOTOS_PER_CLAIM)):
            media_url = params.get(f"MediaUrl{idx}", "").strip()
            media_type = params.get(f"MediaContentType{idx}", "").strip()
            if not media_url:
                continue
            try:
                image_bytes = await download_twilio_media(media_url, settings)
            except Exception as exc:
                logger.warning("Failed downloading MMS media %s: %s", media_url, exc)
                continue

            await process_inbound_photo(
                from_phone=from_phone,
                image_bytes=image_bytes,
                mime_type=media_type,
                message_sid=message_sid,
                db=db,
                settings=settings,
                call_registry=registry,
                event_bus=bus,
                vision=vision,
                caption_text=body_text,
            )

        return Response(content=EMPTY_TWIML, media_type="application/xml")

    return router
