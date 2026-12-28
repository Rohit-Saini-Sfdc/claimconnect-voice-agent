"""Inbound MMS Webhook (`POST /mms`) & Shared Mid-Call / Out-of-Call Photo Bridge.

Purpose:
    Receives Twilio MMS image webhooks during or after a call, downloads media
    with streaming size caps, strictly validates image containers and strips
    EXIF/GPS/XMP/PNG text metadata, atomically reserves upload slots BEFORE
    calling Vision (preventing cost overruns under concurrency), enforces `GR-01`
    pre/post-Vision safety revalidation and `GR-02`/`GR-03`/`GR-04` guardrails,
    injects prompt-injection-safe structured observations into live call state
    under `session.state_lock`, records Vision token costs, and emits SSE updates.

Entry Point(s):
    - `build_mms_router(...) -> APIRouter`: Mounts `POST /mms` on the FastAPI app.
    - `process_inbound_photo(...)`: Shared photo pipeline also reused by the
      Dashboard's direct upload endpoint (`POST /api/photos/upload`).

Used By:
    - `app/main.py` (mounts router) and `app/api/dashboard_routes.py` (reuses
      `process_inbound_photo`).
"""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
from typing import Any
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
import httpx
from sqlalchemy import delete, desc, func, select, text

from app.agent.state import ClaimStage
from app.agent.vision_service import (
    ALLOWED_IMAGE_MIMES,
    ImageValidationError,
    MAX_IMAGE_BYTES,
    ObservableDamageAssessment,
    VisionAnalyzer,
    format_spoken_vision_summary,
    format_structured_vision_history,
    sanitize_assessment,
    validate_and_strip_image,
)
from app.config import Settings
from app.db.database import Database
from app.db.models import Claim, PhotoEvidence, PhotoUploadReservation
from app.db.seed import mask_phone, normalize_phone
from app.services.audit_service import log_guardrail_event
from app.services.claim_service import invalidate_call_digests, upsert_draft_claim
from app.services.telemetry_service import DashboardEventBus
from app.telephony.call_registry import ActiveCallRegistry
from app.telephony.twilio_clients import validate_twilio_request

logger = logging.getLogger("claimconnect.mms")

MAX_PHOTOS_PER_CLAIM = 5
RESERVATION_TTL_SEC = 60
ANTI_DEAD_AIR_FILLER = "Got your photo — give me just a second to take a look."
NO_PHOTO_SMS_NUDGE = (
    "I received your text, though I didn't see a photo attached. "
    "Feel free to attach a damage image or we can keep going without one."
)
CLAIM_NUMBER_RE = re.compile(r"\b(CLM-\d{4,})\b", re.IGNORECASE)

EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response/>'

_MMS_BLOCKED_STAGES: frozenset[str] = frozenset(
    {
        ClaimStage.SAFETY_ESCALATION.value,
        ClaimStage.AUTH_FAILED_CALLBACK.value,
        ClaimStage.NOT_AUTHORIZED_CALLBACK.value,
        ClaimStage.CLAIM_STATUS_LOOKUP.value,
    }
)
_SILENCE_BLOCKED_STAGES: frozenset[str] = frozenset(
    {
        ClaimStage.SAFETY_ESCALATION.value,
        ClaimStage.AUTH_FAILED_CALLBACK.value,
        ClaimStage.NOT_AUTHORIZED_CALLBACK.value,
    }
)
_RESERVATION_LOCK = asyncio.Lock()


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
    """Stream inbound MMS media bytes with an immediate 10 MB cap (follows Twilio 307 redirect)."""
    auth = None
    if settings.twilio_account_sid and settings.twilio_auth_token:
        auth = (settings.twilio_account_sid, settings.twilio_auth_token)
    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
        async with client.stream("GET", url, auth=auth) as resp:
            resp.raise_for_status()
            content_len = resp.headers.get("content-length")
            if content_len and content_len.isdigit() and int(content_len) > MAX_IMAGE_BYTES:
                raise ValueError("Image exceeds 10 MB size limit.")
            buf = bytearray()
            async for chunk in resp.aiter_bytes(65536):
                buf.extend(chunk)
                if len(buf) > MAX_IMAGE_BYTES:
                    raise ValueError("Image exceeds 10 MB size limit.")
            return bytes(buf)


async def _reserve_photo_slot(
    db: Database,
    *,
    scope_keys: list[str],
    claim_id: str | None,
) -> str | None:
    """Atomically reserve one of MAX_PHOTOS_PER_CLAIM slots BEFORE calling Vision."""
    primary_key = scope_keys[0]
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=RESERVATION_TTL_SEC)
    res_id = str(uuid.uuid4())

    async with _RESERVATION_LOCK:
        async with db.session() as sess:
            if db.is_postgres:
                await sess.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                    {"k": primary_key},
                )
            await sess.execute(
                delete(PhotoUploadReservation).where(
                    PhotoUploadReservation.created_at < cutoff
                )
            )
            existing_count = 0
            if claim_id:
                existing_count = int(
                    (
                        await sess.execute(
                            select(func.count(PhotoEvidence.photo_id)).where(
                                PhotoEvidence.claim_id == claim_id
                            )
                        )
                    ).scalar_one()
                    or 0
                )
            reserved_count = int(
                (
                    await sess.execute(
                        select(func.count(PhotoUploadReservation.reservation_id)).where(
                            PhotoUploadReservation.scope_key.in_(scope_keys)
                        )
                    )
                ).scalar_one()
                or 0
            )
            if existing_count + reserved_count >= MAX_PHOTOS_PER_CLAIM:
                return None
            sess.add(
                PhotoUploadReservation(
                    reservation_id=res_id,
                    scope_key=primary_key,
                )
            )
            await sess.flush()
    return res_id


async def _release_photo_slot(db: Database, reservation_id: str | None) -> None:
    if not reservation_id:
        return
    try:
        async with db.session() as sess:
            await sess.execute(
                delete(PhotoUploadReservation).where(
                    PhotoUploadReservation.reservation_id == reservation_id
                )
            )
    except Exception as exc:
        logger.warning("Failed releasing photo slot reservation %s: %s", reservation_id, exc)


def _write_sanitized_photo_file(
    storage_dir: str, claim_id: str, photo_id: str, ext: str, data: bytes
) -> Path:
    storage_root = Path(storage_dir) / str(claim_id)
    storage_root.mkdir(parents=True, exist_ok=True)
    file_path = storage_root / f"{photo_id}{ext}"
    file_path.write_bytes(data)
    try:
        os.chmod(file_path, 0o600)
    except OSError:
        pass
    return file_path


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
    """Validate, strip metadata, reserve slot, analyze via GR-03 Vision, and link photo safely."""
    normalized_phone = normalize_phone(from_phone)

    # Step 0: Strict container/CRC/dimension validation + lossless EXIF/GPS/XMP/text stripping
    try:
        validated = validate_and_strip_image(image_bytes)
    except ImageValidationError as exc:
        return {"ok": False, "error": str(exc), "error_code": "invalid_image"}

    clean_mime = validated.content_type
    sanitized_bytes = validated.sanitized_bytes
    ext = ALLOWED_IMAGE_MIMES[clean_mime]

    session = call_registry.get_by_phone(normalized_phone)
    active_call = session is not None
    call_sid = session.call_sid if session is not None else None
    pre_target_claim_id: str | None = None
    policy_id: str | None = None

    # Step 1: Pre-Vision safety, auth & stage validation under per-call state_lock
    if session is not None:
        notice_to_speak: str | None = None
        notice_wrapup = False
        early_error: dict[str, Any] | None = None

        async with session.state_lock:
            stage = session.state.get("stage", ClaimStage.GREETING_AND_INTENT.value)
            safety_status = session.state.get("safety_status", "unknown")

            # GR-01: Never process or interrupt during a safety emergency
            if safety_status == "unsafe" or stage == ClaimStage.SAFETY_ESCALATION.value:
                return {
                    "ok": False,
                    "error": "Photo processing paused during safety escalation (GR-01).",
                    "error_code": "safety_escalation",
                }

            # GR-02: Never link/save photo data onto an unverified active call's policy
            if not session.state.get("is_verified", False):
                if stage not in _SILENCE_BLOCKED_STAGES:
                    session.cancel_silence()
                    notice_to_speak = (
                        "I received your photo — as soon as we finish verifying your identity, "
                        "I can attach damage photos to your claim."
                    )
                early_error = {
                    "ok": False,
                    "error": "Caller is not verified yet (GR-02).",
                    "error_code": "unverified",
                }
            else:
                submitted_id = session.state.get("submitted_claim_id")
                draft_id = session.state.get("draft_claim_id")
                # Block mid-call MMS during status lookup, callbacks, or non-claim WRAP_UP
                # (e.g. after stopping a duplicate claim) so it never spawns a stray draft.
                if stage in _MMS_BLOCKED_STAGES or (
                    stage == ClaimStage.WRAP_UP.value and not submitted_id
                ):
                    if stage not in _SILENCE_BLOCKED_STAGES:
                        session.cancel_silence()
                        notice_to_speak = (
                            "I received your photo, though we aren't filing a new claim on this call. "
                            "To attach it to an existing claim, just text the photo with your claim number."
                        )
                        notice_wrapup = stage == ClaimStage.WRAP_UP.value
                    early_error = {
                        "ok": False,
                        "error": f"Mid-call MMS photo not eligible during stage {stage}.",
                        "error_code": "stage_not_eligible",
                    }
                else:
                    policy_id = session.state.get("policy_id")
                    if not policy_id:
                        early_error = {
                            "ok": False,
                            "error": "No verified policy loaded on active call.",
                        }
                    else:
                        pre_target_claim_id = submitted_id or draft_id

        if early_error is not None:
            if notice_to_speak:
                try:
                    await session.send_text(notice_to_speak)
                    if session.state.get("safety_status") != "unsafe" and (
                        session.state.get("stage") not in _SILENCE_BLOCKED_STAGES
                    ):
                        session.arm_silence(notice_wrapup, notice_to_speak)
                except Exception as exc:
                    logger.warning("Failed speaking MMS rejection notice: %s", exc)
            return early_error
    else:
        # Out-of-call MMS: check explicit CLM-XXXX caption first (strictly owner-scoped),
        # then fall back to caller's most recently updated open claim.
        async with db.session() as sess:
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
            pre_target_claim_id = claim_row.claim_id

    # Step 2: Atomically reserve 1 of MAX_PHOTOS_PER_CLAIM slots BEFORE invoking Vision
    scope_keys: list[str] = []
    if pre_target_claim_id:
        scope_keys.append(str(pre_target_claim_id))
    if call_sid:
        scope_keys.append(f"call:{call_sid}")
    reservation_id = await _reserve_photo_slot(
        db,
        scope_keys=scope_keys,
        claim_id=pre_target_claim_id,
    )
    if reservation_id is None:
        if session is not None:
            should_speak_limit = False
            limit_wrapup = False
            async with session.state_lock:
                st_now = session.state.get("stage", ClaimStage.GREETING_AND_INTENT.value)
                if (
                    session.state.get("safety_status") != "unsafe"
                    and st_now not in _SILENCE_BLOCKED_STAGES
                ):
                    session.cancel_silence()
                    should_speak_limit = True
                    limit_wrapup = st_now == ClaimStage.WRAP_UP.value
            if should_speak_limit:
                msg = "You've already attached the maximum of five photos for this claim."
                try:
                    await session.send_text(msg)
                    session.arm_silence(limit_wrapup, msg)
                except Exception as exc:
                    logger.warning("Failed speaking photo-limit notice: %s", exc)
        return {
            "ok": False,
            "error": f"Maximum {MAX_PHOTOS_PER_CLAIM} photos reached.",
            "error_code": "limit_reached",
        }

    try:
        # Step 3 (< 1s): Anti-dead-air spoken acknowledgment for active verified safe call
        if session is not None:
            speak_filler = False
            async with session.state_lock:
                st_now = session.state.get("stage", ClaimStage.GREETING_AND_INTENT.value)
                if (
                    session.state.get("safety_status") != "unsafe"
                    and st_now not in _SILENCE_BLOCKED_STAGES
                ):
                    session.cancel_silence()
                    speak_filler = True
            if speak_filler:
                try:
                    await session.send_text(ANTI_DEAD_AIR_FILLER)
                except Exception as exc:
                    logger.warning("Failed to push mid-call filler: %s", exc)

        # Step 4: Run GR-03 observable-only Vision on sanitized bytes (OUTSIDE state_lock)
        try:
            raw_assessment: ObservableDamageAssessment = await asyncio.wait_for(
                vision.analyze_damage(sanitized_bytes, clean_mime),
                timeout=22.0,
            )
            assessment = sanitize_assessment(raw_assessment)
        except Exception as exc:
            logger.exception("Vision analysis failed; falling back to safe metadata: %s", exc)
            assessment = ObservableDamageAssessment(
                is_vehicle_photo=True,
                damaged_areas=[],
                observable_damage=[],
                severity_band="unclear",
                image_quality="unclear",
                image_quality_note="automated vision temporarily unavailable",
            )

        # Record Vision API token usage & cost immediately (even if post-Vision aborted)
        if session is not None and session.record_vision is not None:
            v_model = (
                assessment.vision_model
                or getattr(vision, "model", None)
                or settings.vision_model
            )
            if (
                assessment.input_tokens > 0
                or assessment.output_tokens > 0
                or assessment.vision_model
            ):
                try:
                    await session.record_vision(
                        v_model,
                        assessment.input_tokens,
                        assessment.cached_tokens,
                        assessment.output_tokens,
                    )
                except Exception as exc:
                    logger.warning("Failed recording vision telemetry: %s", exc)

        assessment_dict = assessment.to_public_dict()
        photo_id = str(uuid.uuid4())
        spoken_reply = ""
        photo_payload: dict[str, Any] = {}
        dashboard_snapshot: dict[str, Any] | None = None
        should_arm_wrapup = False

        # Step 5: Post-Vision safety & claim revalidation, disk write (0600), DB commit & live state update
        if session is not None:
            async with session.state_lock:
                stage = session.state.get("stage", ClaimStage.GREETING_AND_INTENT.value)
                safety_status = session.state.get("safety_status", "unknown")

                # Revalidate GR-01 safety and auth AFTER Vision finishes
                if (
                    safety_status == "unsafe"
                    or stage in _SILENCE_BLOCKED_STAGES
                    or not session.state.get("is_verified", False)
                ):
                    return {
                        "ok": False,
                        "error": "Call entered safety escalation or ended during Vision analysis; photo discarded.",
                        "error_code": "post_vision_aborted",
                    }

                submitted_id = session.state.get("submitted_claim_id")
                draft_id = session.state.get("draft_claim_id")
                if stage in _MMS_BLOCKED_STAGES or (
                    stage == ClaimStage.WRAP_UP.value and not submitted_id
                ):
                    return {
                        "ok": False,
                        "error": f"Call moved to non-eligible stage {stage} during Vision analysis; photo discarded.",
                        "error_code": "post_vision_aborted",
                    }

                active_policy_id = session.state.get("policy_id") or policy_id
                if not active_policy_id:
                    return {"ok": False, "error": "Verified policy no longer present on session."}

                # Re-resolve target claim so if submit_claim finished mid-Vision, photo links to it!
                target_claim_id: str | None = submitted_id or draft_id
                written_path: Path | None = None
                try:
                    async with db.session() as sess:
                        claim_row = None
                        if target_claim_id:
                            claim_row = (
                                await sess.execute(
                                    select(Claim).where(Claim.claim_id == target_claim_id)
                                )
                            ).scalar_one_or_none()
                        if claim_row is None:
                            claim_row = await upsert_draft_claim(
                                sess,
                                policy_id=active_policy_id,
                                caller_phone=normalized_phone,
                                call_sid=session.call_sid,
                                vehicle_id=session.state.get("selected_vehicle_id"),
                                photo_evidence_status="attached",
                            )
                            session.state["draft_claim_id"] = claim_row.claim_id
                        target_claim_id = claim_row.claim_id

                        written_path = _write_sanitized_photo_file(
                            settings.photo_storage_dir,
                            target_claim_id,
                            photo_id,
                            ext,
                            sanitized_bytes,
                        )
                        sess.add(
                            PhotoEvidence(
                                photo_id=photo_id,
                                claim_id=str(target_claim_id),
                                call_sid=call_sid,
                                twilio_message_sid=message_sid,
                                media_content_type=clean_mime,
                                storage_path=str(written_path),
                                vision_summary_json=json.dumps(assessment_dict),
                            )
                        )
                        claim_row.photo_evidence_status = "attached"
                        claim_row.updated_at = datetime.now(timezone.utc)

                        if call_sid:
                            await invalidate_call_digests(sess, call_sid)

                        meta_note = "metadata stripped" if validated.metadata_stripped else "validated"
                        await log_guardrail_event(
                            sess,
                            call_sid or f"mms-{message_sid or photo_id[:8]}",
                            "GR-03",
                            "enforced",
                            f"Vision photo {photo_id[:8]} analyzed (closed-enum, {meta_note}, no fault/cost): "
                            f"{', '.join(assessment.observable_damage[:2]) or 'saved'}.",
                            claim_id=str(target_claim_id),
                        )
                        await sess.execute(
                            delete(PhotoUploadReservation).where(
                                PhotoUploadReservation.reservation_id == reservation_id
                            )
                        )
                    reservation_id = None
                except Exception:
                    if written_path is not None:
                        written_path.unlink(missing_ok=True)
                    raise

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

                first_photo = len(session.photos) == 0
                spoken_reply = format_spoken_vision_summary(
                    assessment, include_disclaimer=first_photo
                )
                session.photos.append(photo_payload)
                session.state["photo_evidence_status"] = "attached"
                session.state["photo_decision_made"] = True
                if not session.state.get("submitted_claim_id"):
                    session.state["confirmation_digest"] = None
                    session.state["summary_read_back"] = False
                session.state["history"] = [
                    *list(session.state.get("history") or []),
                    {
                        "role": "user",
                        "content": format_structured_vision_history(assessment),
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
                should_arm_wrapup = stage == ClaimStage.WRAP_UP.value
                dashboard_snapshot = session.to_dashboard_dict()

            # Speak outside state_lock (still double-checking safety before re-arming silence)
            try:
                await session.send_text(spoken_reply)
                if session.state.get("safety_status") != "unsafe" and (
                    session.state.get("stage") not in _SILENCE_BLOCKED_STAGES
                ):
                    session.arm_silence(should_arm_wrapup, spoken_reply)
            except Exception as exc:
                logger.warning("Failed to speak vision confirmation on active WS: %s", exc)
        else:
            # Out-of-call photo persistence
            target_claim_id = str(pre_target_claim_id)
            written_path = None
            try:
                written_path = _write_sanitized_photo_file(
                    settings.photo_storage_dir,
                    target_claim_id,
                    photo_id,
                    ext,
                    sanitized_bytes,
                )
                async with db.session() as sess:
                    claim_row = (
                        await sess.execute(
                            select(Claim).where(Claim.claim_id == target_claim_id)
                        )
                    ).scalar_one()
                    sess.add(
                        PhotoEvidence(
                            photo_id=photo_id,
                            claim_id=target_claim_id,
                            call_sid=None,
                            twilio_message_sid=message_sid,
                            media_content_type=clean_mime,
                            storage_path=str(written_path),
                            vision_summary_json=json.dumps(assessment_dict),
                        )
                    )
                    claim_row.photo_evidence_status = "attached"
                    claim_row.updated_at = datetime.now(timezone.utc)
                    meta_note = "metadata stripped" if validated.metadata_stripped else "validated"
                    await log_guardrail_event(
                        sess,
                        f"mms-{message_sid or photo_id[:8]}",
                        "GR-03",
                        "enforced",
                        f"Vision photo {photo_id[:8]} analyzed (closed-enum, {meta_note}, no fault/cost): "
                        f"{', '.join(assessment.observable_damage[:2]) or 'saved'}.",
                        claim_id=target_claim_id,
                    )
                    await sess.execute(
                        delete(PhotoUploadReservation).where(
                            PhotoUploadReservation.reservation_id == reservation_id
                        )
                    )
                reservation_id = None
            except Exception:
                if written_path is not None:
                    written_path.unlink(missing_ok=True)
                raise

            photo_payload = {
                "photo_id": photo_id,
                "claim_id": target_claim_id,
                "call_sid": None,
                "caller_phone_masked": mask_phone(normalized_phone),
                "photo_url": f"/api/photos/{photo_id}",
                "media_content_type": clean_mime,
                "vision_summary": assessment_dict,
                "uploaded_at": datetime.now(timezone.utc).isoformat(),
            }

        # Step 6: Broadcast real-time SSE update to Live Adjuster Dashboard (<500ms)
        event_bus.publish("photo_attached", photo_payload)
        if dashboard_snapshot is not None:
            event_bus.publish("stage_changed", dashboard_snapshot)

        return {
            "ok": True,
            "active_call": active_call,
            "photo": photo_payload,
            "spoken_reply": spoken_reply,
        }
    finally:
        if reservation_id is not None:
            await _release_photo_slot(db, reservation_id)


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
                nudge: str | None = None
                is_wrapup = False
                dash_snap: dict[str, Any] | None = None
                async with active_session.state_lock:
                    st_now = active_session.state.get("stage", ClaimStage.GREETING_AND_INTENT.value)
                    if (
                        active_session.state.get("safety_status") == "unsafe"
                        or st_now in _SILENCE_BLOCKED_STAGES
                    ):
                        logger.info(
                            "Suppressed plain-SMS nudge during terminal/safety stage %s | from=%s",
                            st_now,
                            mask_phone(from_phone),
                        )
                    else:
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
                        is_wrapup = st_now == ClaimStage.WRAP_UP.value
                        dash_snap = active_session.to_dashboard_dict()
                if nudge is not None:
                    try:
                        await active_session.send_text(nudge)
                        if active_session.state.get("safety_status") != "unsafe" and (
                            active_session.state.get("stage") not in _SILENCE_BLOCKED_STAGES
                        ):
                            active_session.arm_silence(is_wrapup, nudge)
                    except Exception as exc:
                        logger.warning("Failed pushing plain-SMS nudge on active WS: %s", exc)
                    if dash_snap is not None:
                        bus.publish("stage_changed", dash_snap)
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
