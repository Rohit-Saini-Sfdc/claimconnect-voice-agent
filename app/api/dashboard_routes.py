"""Live Adjuster Review Dashboard REST & SSE API Routes (`DR-01`–`DR-07`).

Purpose:
    Serves the single-page Adjuster Dashboard UI and all JSON/SSE endpoints powering
    live call monitoring, claim/draft/callback queues, photo & `GR-01`–`GR-05` audit
    inspection, 1-click adjuster status toggles (reflected immediately on Call #2),
    direct photo upload testing, and live call telemetry/cost tables.

Entry Point(s):
    - `build_dashboard_router(...) -> APIRouter`: Mounted on the FastAPI app in `app/main.py`.

Mounted Endpoints:
    - `GET /` — Serves `app/static/dashboard.html`.
    - `GET /api/config` — Public hotline number, fallback demo PIN, and model metadata (`DR-06`).
    - `GET /api/events/stream` — Real-time Server-Sent Events (SSE) stream (`DR-01`).
    - `GET /api/claims` — Live active calls, claims, drafts, and callback queues (`DR-02`).
    - `GET /api/claims/{claim_id}` — Full claim detail, vehicles, coverages, photos,
      and `GR-01`–`GR-05` audit trail (`DR-03`, `DR-04`).
    - `PATCH /api/claims/{claim_id}/status` — 1-click adjuster status update (`DR-05`).
    - `GET /api/photos/{photo_id}` / `POST /api/photos/upload` — Serve & upload evidence photos.
    - `GET /api/telemetry` — Per-call TTFT, token, tool, and cost metrics (`DR-07`).

Used By:
    - `app/main.py` (mounts router) and `app/static/dashboard.html` (browser frontend).
"""

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import desc, func, select

from app.config import Settings
from app.db.models import (
    CallbackRequest,
    Claim,
    GuardrailAuditEvent,
    PhotoEvidence,
    Policy,
    PolicyCoverage,
    PolicyParticipant,
    Vehicle,
)
from app.db.seed import mask_phone
from app.services.langsmith_service import (
    get_cached_project_url,
    is_langsmith_enabled,
    normalize_langsmith_trace_url,
    warm_langsmith_project_url,
)
from app.agent.vision_service import MAX_IMAGE_BYTES
from app.services.telemetry_service import list_recent_telemetry
from app.telephony.mms_routes import process_inbound_photo

VALID_ADJUSTER_STATUSES = Literal[
    "submitted", "coverage_review", "in_review", "approved", "needs_info", "closed"
]


class StatusUpdateBody(BaseModel):
    status: VALID_ADJUSTER_STATUSES
    adjuster_notes: str | None = None


def build_dashboard_router(
    *,
    get_settings,
    ensure_db,
    get_call_registry,
    get_event_bus,
    get_vision,
    static_dir: Path,
) -> APIRouter:
    router = APIRouter()

    @router.get("/", response_class=HTMLResponse)
    async def dashboard_home():
        html_path = static_dir / "dashboard.html"
        if not html_path.exists():
            return HTMLResponse("<h1>ClaimConnect Dashboard missing</h1>", status_code=404)
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @router.get("/api/config")
    async def public_config():
        settings: Settings = get_settings()
        registry = get_call_registry()
        hidden = settings.public_hide_demo_credentials
        return {
            "hotline_number": (
                "Provided in Judge Notes"
                if hidden
                else (settings.twilio_phone_number or "Set TWILIO_PHONE_NUMBER in .env")
            ),
            "fallback_pin": (
                "Provided in Judge Notes"
                if hidden
                else (settings.demo_fallback_pin or "Last 4 digits of your phone")
            ),
            "credentials_hidden": hidden,
            "access_gate_enabled": bool(settings.caller_access_code),
            "calls_enabled": settings.calls_enabled,
            "provider": settings.llm_provider,
            "voice_model": settings.voice_model,
            "vision_model": settings.vision_model,
            "active_calls": [s.to_dashboard_dict() for s in registry.list_active()],
        }

    @router.get("/api/events/stream")
    async def events_stream():
        bus = get_event_bus()
        return StreamingResponse(
            bus.subscribe(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.get("/api/claims")
    async def list_claims_and_queue():
        settings = get_settings()
        db = await ensure_db(settings)
        registry = get_call_registry()

        async with db.session() as sess:
            claims = (
                await sess.execute(select(Claim).order_by(desc(Claim.updated_at)).limit(100))
            ).scalars().all()
            callbacks = (
                await sess.execute(
                    select(CallbackRequest).order_by(desc(CallbackRequest.created_at)).limit(50)
                )
            ).scalars().all()
            policies = {
                p.policy_id: p
                for p in (await sess.execute(select(Policy))).scalars().all()
            }
            participants = {
                p.policy_id: p
                for p in (await sess.execute(select(PolicyParticipant))).scalars().all()
            }
            vehicles = {
                v.vehicle_id: v
                for v in (await sess.execute(select(Vehicle))).scalars().all()
            }
            photo_counts = dict(
                (
                    await sess.execute(
                        select(PhotoEvidence.claim_id, func.count(PhotoEvidence.photo_id)).group_by(
                            PhotoEvidence.claim_id
                        )
                    )
                ).all()
            )
            audit_counts = dict(
                (
                    await sess.execute(
                        select(
                            GuardrailAuditEvent.call_sid,
                            func.count(GuardrailAuditEvent.event_id),
                        ).group_by(GuardrailAuditEvent.call_sid)
                    )
                ).all()
            )

        submitted_claims = []
        drafts = []
        for c in claims:
            pol = policies.get(c.policy_id)
            part = participants.get(c.policy_id)
            veh = vehicles.get(c.vehicle_id) if c.vehicle_id else None
            item = {
                "claim_id": c.claim_id,
                "claim_number": c.claim_number,
                "call_sid": c.call_sid,
                "status": c.status,
                "policy_number": pol.policy_number if pol else None,
                "holder_name": part.holder_name if part else "Policyholder",
                "caller_phone_masked": mask_phone(c.caller_phone),
                "vehicle_name": veh.display_name if veh else "Not selected yet",
                "incident_type": c.incident_type,
                "incident_date": c.incident_date.isoformat() if c.incident_date else None,
                "incident_time": c.incident_time,
                "location": c.location,
                "description": c.description,
                "policy_in_force": c.policy_in_force,
                "photo_count": int(photo_counts.get(c.claim_id, 0)),
                "photo_evidence_status": c.photo_evidence_status,
                "sms_receipt_status": c.sms_receipt_status,
                "guardrail_event_count": int(audit_counts.get(c.call_sid, 0)),
                "adjuster_notes": c.adjuster_notes,
                "dropped_at": c.dropped_at.isoformat() if c.dropped_at else None,
                "created_at": c.created_at.isoformat() if c.created_at else None,
                "updated_at": c.updated_at.isoformat() if c.updated_at else None,
            }
            if c.status == "draft":
                drafts.append(item)
            else:
                submitted_claims.append(item)

        callback_items = [
            {
                "callback_id": cb.callback_id,
                "call_sid": cb.call_sid,
                "caller_phone_masked": mask_phone(cb.caller_phone),
                "reason": cb.reason,
                "notes": cb.notes,
                "created_at": cb.created_at.isoformat() if cb.created_at else None,
            }
            for cb in callbacks
        ]

        return {
            "submitted_claims": submitted_claims,
            "drafts": drafts,
            "callbacks": callback_items,
            "active_calls": [s.to_dashboard_dict() for s in registry.list_active()],
        }

    @router.get("/api/claims/{claim_id}")
    async def get_claim_detail(claim_id: str):
        settings = get_settings()
        db = await ensure_db(settings)

        async with db.session() as sess:
            claim = (
                await sess.execute(select(Claim).where(Claim.claim_id == claim_id))
            ).scalar_one_or_none()
            if claim is None:
                raise HTTPException(status_code=404, detail="Claim not found")

            policy = (
                await sess.execute(select(Policy).where(Policy.policy_id == claim.policy_id))
            ).scalar_one_or_none()
            participant = (
                await sess.execute(
                    select(PolicyParticipant).where(
                        PolicyParticipant.policy_id == claim.policy_id
                    )
                )
            ).scalars().first()
            vehicle = (
                (
                    await sess.execute(
                        select(Vehicle).where(Vehicle.vehicle_id == claim.vehicle_id)
                    )
                ).scalar_one_or_none()
                if claim.vehicle_id
                else None
            )
            coverages = (
                await sess.execute(
                    select(PolicyCoverage).where(PolicyCoverage.policy_id == claim.policy_id)
                )
            ).scalars().all()
            photos = (
                await sess.execute(
                    select(PhotoEvidence)
                    .where(PhotoEvidence.claim_id == claim_id)
                    .order_by(PhotoEvidence.uploaded_at)
                )
            ).scalars().all()
            audits = (
                await sess.execute(
                    select(GuardrailAuditEvent)
                    .where(
                        (GuardrailAuditEvent.claim_id == claim_id)
                        | (GuardrailAuditEvent.call_sid == claim.call_sid)
                    )
                    .order_by(GuardrailAuditEvent.created_at)
                )
            ).scalars().all()

        return {
            "claim": {
                "claim_id": claim.claim_id,
                "claim_number": claim.claim_number,
                "call_sid": claim.call_sid,
                "status": claim.status,
                "policy_in_force": claim.policy_in_force,
                "caller_phone_masked": mask_phone(claim.caller_phone),
                "holder_name": participant.holder_name if participant else "Policyholder",
                "vehicle_name": vehicle.display_name if vehicle else None,
                "incident_type": claim.incident_type,
                "incident_date": claim.incident_date.isoformat() if claim.incident_date else None,
                "incident_time": claim.incident_time,
                "location": claim.location,
                "description": claim.description,
                "injuries_reported": claim.injuries_reported,
                "other_driver_involved": claim.other_driver_involved,
                "vehicle_drivable": claim.vehicle_drivable,
                "photo_evidence_status": claim.photo_evidence_status,
                "confirmation_digest": claim.confirmation_digest,
                "confirmed_at": claim.confirmed_at.isoformat() if claim.confirmed_at else None,
                "sms_receipt_status": claim.sms_receipt_status,
                "adjuster_notes": claim.adjuster_notes,
                "created_at": claim.created_at.isoformat() if claim.created_at else None,
                "updated_at": claim.updated_at.isoformat() if claim.updated_at else None,
            },
            "policy": (
                {
                    "policy_number": policy.policy_number,
                    "status": policy.status,
                    "effective_date": policy.effective_date.isoformat(),
                    "expiration_date": policy.expiration_date.isoformat(),
                    "coverages": [
                        {
                            "coverage_type": cov.coverage_type,
                            "included": cov.included,
                            "limit_amount_usd": cov.limit_amount_usd,
                            "per_day_limit_usd": cov.per_day_limit_usd,
                            "max_days": cov.max_days,
                            "deductible_usd": cov.deductible_usd,
                        }
                        for cov in coverages
                    ],
                }
                if policy
                else None
            ),
            "photos": [
                {
                    "photo_id": p.photo_id,
                    "photo_url": f"/api/photos/{p.photo_id}",
                    "media_content_type": p.media_content_type,
                    "vision_summary": json.loads(p.vision_summary_json or "{}"),
                    "uploaded_at": p.uploaded_at.isoformat() if p.uploaded_at else None,
                }
                for p in photos
            ],
            "guardrail_events": [
                {
                    "event_id": a.event_id,
                    "guardrail_id": a.guardrail_id,
                    "outcome": a.outcome,
                    "summary": a.summary,
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                }
                for a in audits
            ],
        }

    @router.patch("/api/claims/{claim_id}/status")
    async def update_claim_status(claim_id: str, body: StatusUpdateBody):
        """1-Click Adjuster Status Toggle (DR-05) reflected immediately in Call #2."""
        settings = get_settings()
        db = await ensure_db(settings)
        bus = get_event_bus()

        async with db.session() as sess:
            claim = (
                await sess.execute(select(Claim).where(Claim.claim_id == claim_id))
            ).scalar_one_or_none()
            if claim is None:
                raise HTTPException(status_code=404, detail="Claim not found")
            if claim.status == "draft":
                raise HTTPException(
                    status_code=400, detail="Cannot change adjuster status of an unsubmitted draft"
                )
            claim.status = body.status
            if body.adjuster_notes is not None:
                claim.adjuster_notes = body.adjuster_notes.strip()[:500]
            claim.updated_at = datetime.now(timezone.utc)
            await sess.flush()
            payload = {
                "claim_id": claim.claim_id,
                "claim_number": claim.claim_number,
                "status": claim.status,
                "adjuster_notes": claim.adjuster_notes,
                "updated_at": claim.updated_at.isoformat(),
            }

        bus.publish("claim_updated", payload)
        return {"ok": True, "claim": payload}

    @router.get("/api/photos/{photo_id}")
    async def serve_photo(photo_id: str):
        settings = get_settings()
        db = await ensure_db(settings)
        async with db.session() as sess:
            photo = (
                await sess.execute(
                    select(PhotoEvidence).where(PhotoEvidence.photo_id == photo_id)
                )
            ).scalar_one_or_none()
        if photo is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        path = Path(photo.storage_path)
        if not path.exists():
            raise HTTPException(status_code=404, detail="Photo file missing on disk")
        return FileResponse(path, media_type=photo.media_content_type or "image/jpeg")

    @router.delete("/api/photos/{photo_id}")
    async def delete_photo(photo_id: str):
        """Remove a photo from DB, active call memory, and disk/volume storage."""
        settings = get_settings()
        db = await ensure_db(settings)
        bus = get_event_bus()
        registry = get_call_registry()

        async with db.session() as sess:
            photo = (
                await sess.execute(
                    select(PhotoEvidence).where(PhotoEvidence.photo_id == photo_id)
                )
            ).scalar_one_or_none()
            if photo is None:
                raise HTTPException(status_code=404, detail="Photo not found")

            claim_id = photo.claim_id
            storage_path = photo.storage_path
            await sess.delete(photo)
            await sess.flush()

            remaining = (
                await sess.execute(
                    select(PhotoEvidence).where(PhotoEvidence.claim_id == claim_id)
                )
            ).scalars().all()
            remaining_count = len(remaining)

            claim = (
                await sess.execute(select(Claim).where(Claim.claim_id == claim_id))
            ).scalar_one_or_none()
            if claim is not None:
                if remaining_count == 0:
                    claim.photo_evidence_status = "pending"
                claim.updated_at = datetime.now(timezone.utc)
                await sess.flush()

        # Safely unlink the file only if it lives inside configured photo_storage_dir
        if storage_path:
            try:
                storage_root = Path(settings.photo_storage_dir).resolve()
                target_file = Path(storage_path).resolve()
                if storage_root in target_file.parents or target_file == storage_root:
                    target_file.unlink(missing_ok=True)
            except Exception:
                pass

        # Prune from any active in-memory voice call session too
        for active_sess in registry.list_active():
            active_sess.photos = [
                p for p in active_sess.photos if p.get("photo_id") != photo_id
            ]

        bus.publish(
            "claim_updated",
            {"claim_id": claim_id, "deleted_photo_id": photo_id, "remaining_photos": remaining_count},
        )
        return {
            "ok": True,
            "photo_id": photo_id,
            "claim_id": claim_id,
            "remaining_photos": remaining_count,
        }

    @router.post("/api/photos/upload")
    async def upload_photo_direct(
        caller_phone: str = Form(...),
        file: UploadFile = File(...),
    ):
        """Direct photo upload with streaming 10 MB cap + strict container/metadata validation."""
        settings = get_settings()
        db = await ensure_db(settings)
        buf = bytearray()
        while True:
            chunk = await file.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_IMAGE_BYTES:
                raise HTTPException(
                    status_code=413, detail="Image exceeds 10 MB size limit."
                )
        result = await process_inbound_photo(
            from_phone=caller_phone,
            image_bytes=bytes(buf),
            mime_type=file.content_type or "image/jpeg",
            message_sid=f"UI-{datetime.now(timezone.utc).strftime('%H%M%S')}",
            db=db,
            settings=settings,
            call_registry=get_call_registry(),
            event_bus=get_event_bus(),
            vision=get_vision(settings),
        )
        if not result.get("ok"):
            err_code = result.get("error_code")
            status_map = {
                "invalid_image": 415,
                "limit_reached": 429,
                "safety_escalation": 409,
            }
            raise HTTPException(
                status_code=status_map.get(err_code, 400),
                detail=result.get("error", "Upload failed"),
            )
        return result

    @router.get("/api/telemetry")
    async def get_telemetry():
        settings = get_settings()
        if is_langsmith_enabled(settings) and not get_cached_project_url(settings):
            await warm_langsmith_project_url(settings)
        db = await ensure_db(settings)
        active_sids = {s.call_sid for s in get_call_registry().list_active()}
        rows = await list_recent_telemetry(db, limit=25, active_call_sids=active_sids)
        for row in rows:
            row["langsmith_run_url"] = normalize_langsmith_trace_url(
                settings, row.get("langsmith_run_url")
            )
        return {"telemetry": rows}

    return router
