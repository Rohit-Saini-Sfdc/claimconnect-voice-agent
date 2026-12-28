"""Authoritative Relational SQLAlchemy ORM Models (11 Normalized Tables).

Purpose:
    Defines the single source of truth schema for policies, coverages, authorized
    participants, vehicles, policy RAG chunks, claims, single-use confirmation
    digests, MMS photo evidence, guardrail audit logs, callbacks, and call telemetry.
    Fully portable across local SQLite and production Railway PostgreSQL.

Entry Point(s):
    - `Base`: SQLAlchemy `DeclarativeBase` used by `Database.init_db()` to create tables.

Important Model Classes:
    - `Policy`, `PolicyCoverage`, `PolicyParticipant`, `Vehicle` (`display_name()`):
      Authoritative policy status, effective/expiration dates, dollar limits,
      deductibles, driver roles (`can_manage_claims`), and covered vehicles.
    - `PolicyDocChunk`: Grounded policy clause passages + cached JSON/vector embeddings.
    - `Claim`, `ConfirmationDigest`, `PhotoEvidence`: FNOL drafts/claims (`CLM-XXXX`),
      5-minute single-use `GR-04` SHA-256 confirmation digests, and `GR-03` photo metadata.
    - `GuardrailAuditEvent`, `CallbackRequest`, `CallTelemetry`: Compliance logs,
      human escalation callbacks, and per-call latency/token/cost records.

Used By:
    - `app/db/database.py`, `app/db/seed.py`, `app/services/*`,
      `app/telephony/mms_routes.py`, and `app/api/dashboard_routes.py`.
"""

from datetime import date, datetime, timezone
import uuid

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _uuid() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Policy(Base):
    __tablename__ = "policies"

    policy_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    policy_number: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(24), default="active")
    effective_date: Mapped[date] = mapped_column(Date)
    expiration_date: Mapped[date] = mapped_column(Date)
    status_changed_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_demo_provisioned: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    coverages: Mapped[list["PolicyCoverage"]] = relationship(
        back_populates="policy", cascade="all, delete-orphan"
    )
    participants: Mapped[list["PolicyParticipant"]] = relationship(
        back_populates="policy", cascade="all, delete-orphan"
    )
    vehicles: Mapped[list["Vehicle"]] = relationship(
        back_populates="policy", cascade="all, delete-orphan"
    )


class PolicyCoverage(Base):
    __tablename__ = "policy_coverages"

    coverage_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    policy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("policies.policy_id", ondelete="CASCADE"), index=True
    )
    coverage_type: Mapped[str] = mapped_column(String(32))
    included: Mapped[bool] = mapped_column(Boolean, default=True)
    limit_amount_usd: Mapped[int | None] = mapped_column(Integer, nullable=True)
    per_day_limit_usd: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deductible_usd: Mapped[int | None] = mapped_column(Integer, nullable=True)

    policy: Mapped[Policy] = relationship(back_populates="coverages")


class PolicyParticipant(Base):
    __tablename__ = "policy_participants"

    participant_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    policy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("policies.policy_id", ondelete="CASCADE"), index=True
    )
    caller_phone: Mapped[str] = mapped_column(String(32), index=True)
    holder_name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(32), default="named_insured")
    can_manage_claims: Mapped[bool] = mapped_column(Boolean, default=True)

    policy: Mapped[Policy] = relationship(back_populates="participants")


class Vehicle(Base):
    __tablename__ = "vehicles"

    vehicle_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    policy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("policies.policy_id", ondelete="CASCADE"), index=True
    )
    year: Mapped[int] = mapped_column(Integer)
    make: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(64))
    vin_last4: Mapped[str] = mapped_column(String(8))
    coverage_start_date: Mapped[date] = mapped_column(Date)
    coverage_end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    policy: Mapped[Policy] = relationship(back_populates="vehicles")

    @property
    def display_name(self) -> str:
        return f"{self.year} {self.make} {self.model}"


class PolicyDocChunk(Base):
    __tablename__ = "policy_doc_chunks"

    chunk_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    policy_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("policies.policy_id", ondelete="CASCADE"), nullable=True, index=True
    )
    section_title: Mapped[str] = mapped_column(String(128))
    content: Mapped[str] = mapped_column(Text)
    embedding_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class Claim(Base):
    __tablename__ = "claims"

    claim_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    claim_number: Mapped[str | None] = mapped_column(
        String(32), unique=True, nullable=True, index=True
    )
    policy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("policies.policy_id"), index=True
    )
    vehicle_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("vehicles.vehicle_id"), nullable=True
    )
    caller_phone: Mapped[str] = mapped_column(String(32), index=True)
    call_sid: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), default="draft", index=True)
    policy_in_force: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    incident_type: Mapped[str | None] = mapped_column(String(48), nullable=True)
    incident_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    incident_time: Mapped[str | None] = mapped_column(String(32), nullable=True)
    location: Mapped[str | None] = mapped_column(String(256), nullable=True)
    location_normalized: Mapped[str | None] = mapped_column(String(256), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    injuries_reported: Mapped[bool] = mapped_column(Boolean, default=False)
    other_driver_involved: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    other_driver_info_collected: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    vehicle_drivable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    photo_evidence_status: Mapped[str] = mapped_column(String(24), default="pending")

    confirmation_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sms_receipt_status: Mapped[str] = mapped_column(String(40), default="pending")
    adjuster_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    dropped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class ConfirmationDigest(Base):
    __tablename__ = "confirmation_digests"

    digest_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    call_sid: Mapped[str] = mapped_column(String(64), index=True)
    policy_id: Mapped[str] = mapped_column(String(36))
    payload_json: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class PhotoEvidence(Base):
    __tablename__ = "photo_evidence"

    photo_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    claim_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("claims.claim_id", ondelete="CASCADE"), index=True
    )
    call_sid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    twilio_message_sid: Mapped[str] = mapped_column(String(64), default="")
    media_content_type: Mapped[str] = mapped_column(String(64), default="image/jpeg")
    storage_path: Mapped[str] = mapped_column(String(512), default="")
    vision_summary_json: Mapped[str] = mapped_column(Text, default="{}")
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class PhotoUploadReservation(Base):
    """Short-lived atomic upload slot reservation enforced BEFORE Vision API calls."""

    __tablename__ = "photo_upload_reservations"

    reservation_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    scope_key: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class GuardrailAuditEvent(Base):
    __tablename__ = "guardrail_audit_events"

    event_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    call_sid: Mapped[str] = mapped_column(String(64), index=True)
    claim_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("claims.claim_id", ondelete="SET NULL"), nullable=True
    )
    guardrail_id: Mapped[str] = mapped_column(String(16), index=True)
    outcome: Mapped[str] = mapped_column(String(24))
    summary: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class CallbackRequest(Base):
    __tablename__ = "callback_requests"

    callback_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    call_sid: Mapped[str] = mapped_column(String(64), index=True)
    caller_phone: Mapped[str] = mapped_column(String(32), index=True)
    reason: Mapped[str] = mapped_column(String(48))
    notes: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class CallTelemetry(Base):
    __tablename__ = "call_telemetry"

    call_sid: Mapped[str] = mapped_column(String(64), primary_key=True)
    caller_phone_masked: Mapped[str] = mapped_column(String(32), default="***")
    provider: Mapped[str] = mapped_column(String(32), default="gemini")
    model: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_sec: Mapped[float] = mapped_column(Float, default=0.0)
    ttft_avg_ms: Mapped[float] = mapped_column(Float, default=0.0)
    responses_completed: Mapped[int] = mapped_column(Integer, default=0)
    responses_interrupted: Mapped[int] = mapped_column(Integer, default=0)
    tools_succeeded: Mapped[int] = mapped_column(Integer, default=0)
    tools_failed: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    vision_calls: Mapped[int] = mapped_column(Integer, default=0)
    vision_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    vision_output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    vision_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    langsmith_run_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
