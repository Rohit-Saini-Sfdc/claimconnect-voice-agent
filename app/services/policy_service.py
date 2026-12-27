"""Authoritative SQL Policy, Coverage, Active-Date, Vehicle & Role Verification Service.

Purpose:
    Performs deterministic SQL lookups against PostgreSQL/SQLite for policy status,
    effective/expiration date coverage checks (`FR-16`), caller role authorization
    (`FR-17`), multi-vehicle matching (`FR-15`), and cold-call sandbox provisioning.
    Guarantees zero-hallucination verification of structured policy facts.

Entry Point(s):
    - `load_or_provision_caller_policy(session, caller_phone)`: Loads an existing
      policy by caller phone or auto-provisions a 2-vehicle judge demo policy (`FR-05`).

Important Functions:
    - `get_policy_by_id()` / `get_active_vehicles()` / `get_policy_coverages()`:
      Structured SQL fetchers for policy metadata, vehicles, and dollar limits/deductibles.
    - `match_active_vehicle(vehicles, query)`: Matches spoken vehicle hints (year,
      make, model, VIN last 4) to an active insured vehicle.
    - `evaluate_policy_in_force(policy, vehicle, incident_date)`: Deterministically
      verifies policy active status and coverage date range against the incident date.
    - `update_participant_name()`: Saves the caller's stated name on demo policies.

Used By:
    - `app/agent/tool_registry.py` and `app/services/claim_service.py`.
"""

from datetime import date
import re
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Claim, Policy, PolicyCoverage, PolicyParticipant, Vehicle
from app.db.seed import normalize_phone, provision_demo_policy_for_caller


async def load_or_provision_caller_policy(
    session: AsyncSession,
    caller_phone: str,
    holder_name: str | None = None,
) -> dict[str, Any]:
    """Load verified caller's policy & role from SQL, or auto-provision demo policy (FR-05)."""
    normalized = normalize_phone(caller_phone)
    participant = (
        await session.execute(
            select(PolicyParticipant).where(PolicyParticipant.caller_phone == normalized)
        )
    ).scalar_one_or_none()

    if participant is None:
        policy, participant, vehicles = await provision_demo_policy_for_caller(
            session, normalized, holder_name=holder_name
        )
    else:
        policy = (
            await session.execute(
                select(Policy).where(Policy.policy_id == participant.policy_id)
            )
        ).scalar_one()
        vehicles = list(
            (
                await session.execute(
                    select(Vehicle).where(Vehicle.policy_id == policy.policy_id)
                )
            ).scalars().all()
        )

    coverages = list(
        (
            await session.execute(
                select(PolicyCoverage).where(PolicyCoverage.policy_id == policy.policy_id)
            )
        ).scalars().all()
    )

    active_vehicles = [v for v in vehicles if v.active]
    today = date.today()
    currently_active = (
        policy.status == "active"
        and policy.effective_date <= today <= policy.expiration_date
    )

    return {
        "policy_id": policy.policy_id,
        "policy_number": policy.policy_number,
        "status": policy.status,
        "currently_active": currently_active,
        "effective_date": policy.effective_date.isoformat(),
        "expiration_date": policy.expiration_date.isoformat(),
        "status_changed_on": (
            policy.status_changed_on.isoformat() if policy.status_changed_on else None
        ),
        "is_demo_provisioned": policy.is_demo_provisioned,
        "holder_name": participant.holder_name,
        "role": participant.role,
        "can_manage_claims": participant.can_manage_claims,
        "vehicles": [
            {
                "vehicle_id": v.vehicle_id,
                "year": v.year,
                "make": v.make,
                "model": v.model,
                "display_name": v.display_name,
                "vin_last4": v.vin_last4,
                "coverage_start_date": v.coverage_start_date.isoformat(),
                "coverage_end_date": (
                    v.coverage_end_date.isoformat() if v.coverage_end_date else None
                ),
                "active": v.active,
            }
            for v in active_vehicles
        ],
        "coverages": [
            {
                "coverage_type": c.coverage_type,
                "included": c.included,
                "limit_amount_usd": c.limit_amount_usd,
                "per_day_limit_usd": c.per_day_limit_usd,
                "max_days": c.max_days,
                "deductible_usd": c.deductible_usd,
            }
            for c in coverages
        ],
    }


async def get_policy_by_id(session: AsyncSession, policy_id: str) -> Policy | None:
    return (
        await session.execute(select(Policy).where(Policy.policy_id == policy_id))
    ).scalar_one_or_none()


async def get_active_vehicles(session: AsyncSession, policy_id: str) -> list[Vehicle]:
    return list(
        (
            await session.execute(
                select(Vehicle).where(
                    Vehicle.policy_id == policy_id, Vehicle.active.is_(True)
                )
            )
        ).scalars().all()
    )


async def get_policy_coverages(
    session: AsyncSession, policy_id: str
) -> list[PolicyCoverage]:
    return list(
        (
            await session.execute(
                select(PolicyCoverage).where(PolicyCoverage.policy_id == policy_id)
            )
        ).scalars().all()
    )


async def update_participant_name(
    session: AsyncSession,
    policy_id: str,
    caller_phone: str,
    holder_name: str,
) -> None:
    cleaned = holder_name.strip()
    if not cleaned:
        return
    normalized = normalize_phone(caller_phone)
    participant = (
        await session.execute(
            select(PolicyParticipant).where(
                PolicyParticipant.policy_id == policy_id,
                PolicyParticipant.caller_phone == normalized,
            )
        )
    ).scalar_one_or_none()
    if participant is not None:
        participant.holder_name = cleaned[:120]
        await session.flush()


def match_active_vehicle(
    vehicles: list[Vehicle],
    query: str,
) -> Vehicle | None:
    """Match caller's spoken choice strictly against active policy vehicles (FR-15)."""
    q = (query or "").strip().lower()
    if not q or not vehicles:
        return None

    # Exact vehicle_id or VIN last 4 match
    for v in vehicles:
        if q == v.vehicle_id.lower() or (v.vin_last4 and v.vin_last4.lower() in q):
            return v

    # Ordinal match ("first", "second")
    if ("first" in q or q == "1") and len(vehicles) >= 1:
        return vehicles[0]
    if ("second" in q or q == "2") and len(vehicles) >= 2:
        return vehicles[1]

    # Token overlap scoring on year / make / model
    q_tokens = set(re.findall(r"[a-z0-9]+", q))
    best: Vehicle | None = None
    best_score = 0
    tied = False
    for v in vehicles:
        v_tokens = set(re.findall(r"[a-z0-9]+", v.display_name.lower()))
        score = len(q_tokens & v_tokens)
        if score > best_score:
            best = v
            best_score = score
            tied = False
        elif score > 0 and score == best_score:
            tied = True

    return best if (best is not None and best_score >= 1 and not tied) else None


def evaluate_policy_in_force(
    policy: Policy,
    incident_date: date,
    vehicle: Vehicle | None = None,
) -> tuple[bool, str]:
    """Deterministic SQL date & status check on incident_date (FR-16)."""
    if policy.status != "active":
        return (
            False,
            f"Policy {policy.policy_number} status is '{policy.status}' "
            f"(effective {policy.effective_date} to {policy.expiration_date}).",
        )
    if not (policy.effective_date <= incident_date <= policy.expiration_date):
        return (
            False,
            f"Incident date {incident_date} falls outside policy effective dates "
            f"({policy.effective_date} to {policy.expiration_date}).",
        )
    if vehicle is not None:
        if not vehicle.active:
            return False, f"Vehicle {vehicle.display_name} is inactive on policy."
        if incident_date < vehicle.coverage_start_date:
            return (
                False,
                f"Incident date {incident_date} predates vehicle coverage start "
                f"({vehicle.coverage_start_date}).",
            )
        if vehicle.coverage_end_date and incident_date > vehicle.coverage_end_date:
            return (
                False,
                f"Incident date {incident_date} is after vehicle coverage ended "
                f"({vehicle.coverage_end_date}).",
            )
    return True, "Policy and vehicle were active on the incident date."


async def lookup_caller_preview_by_phone(
    session: AsyncSession,
    caller_phone: str,
) -> dict[str, Any]:
    """Read-only ANI screen-pop lookup for the Adjuster Dashboard on Twilio `setup`.

    NEVER creates/provisions any DB rows and NEVER gets injected into Elena's
    `call_state` until `GR-02` verification succeeds.
    """
    normalized = normalize_phone(caller_phone)
    empty_preview: dict[str, Any] = {
        "matched": False,
        "holder_name": None,
        "policy_number": None,
        "policy_status": None,
        "effective_date": None,
        "expiration_date": None,
        "role": None,
        "can_manage_claims": None,
        "vehicles": [],
        "coverages": [],
        "claims": [],
        "drafts": [],
    }
    if not normalized:
        return empty_preview

    participant = (
        await session.execute(
            select(PolicyParticipant).where(PolicyParticipant.caller_phone == normalized)
        )
    ).scalar_one_or_none()
    if participant is None:
        return empty_preview

    policy = (
        await session.execute(
            select(Policy).where(Policy.policy_id == participant.policy_id)
        )
    ).scalar_one_or_none()
    if policy is None:
        return empty_preview

    vehicles = list(
        (
            await session.execute(
                select(Vehicle).where(
                    Vehicle.policy_id == policy.policy_id, Vehicle.active.is_(True)
                )
            )
        ).scalars().all()
    )
    coverages = list(
        (
            await session.execute(
                select(PolicyCoverage).where(PolicyCoverage.policy_id == policy.policy_id)
            )
        ).scalars().all()
    )
    recent_claims = list(
        (
            await session.execute(
                select(Claim)
                .where(Claim.policy_id == policy.policy_id)
                .order_by(desc(Claim.updated_at))
                .limit(10)
            )
        ).scalars().all()
    )

    submitted_items: list[dict[str, Any]] = []
    draft_items: list[dict[str, Any]] = []
    for c in recent_claims:
        entry = {
            "claim_id": c.claim_id,
            "claim_number": c.claim_number,
            "status": c.status,
            "incident_type": c.incident_type,
            "incident_date": c.incident_date.isoformat() if c.incident_date else None,
            "location": c.location,
        }
        if c.status == "draft":
            draft_items.append(entry)
        else:
            submitted_items.append(entry)

    key_cov_types = {"collision", "comprehensive", "rental", "roadside_towing"}
    cov_summary = [
        {
            "coverage_type": cov.coverage_type,
            "deductible_usd": cov.deductible_usd,
            "per_day_limit_usd": cov.per_day_limit_usd,
            "max_days": cov.max_days,
            "limit_amount_usd": cov.limit_amount_usd,
        }
        for cov in coverages
        if cov.included and cov.coverage_type in key_cov_types
    ]

    return {
        "matched": True,
        "holder_name": participant.holder_name,
        "policy_number": policy.policy_number,
        "policy_status": policy.status,
        "effective_date": policy.effective_date.isoformat(),
        "expiration_date": policy.expiration_date.isoformat(),
        "role": participant.role,
        "can_manage_claims": bool(participant.can_manage_claims),
        "vehicles": [v.display_name for v in vehicles],
        "coverages": cov_summary,
        "claims": submitted_items[:5],
        "drafts": draft_items[:3],
    }
