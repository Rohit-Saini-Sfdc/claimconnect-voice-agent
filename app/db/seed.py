"""Idempotent Baseline Seeder & Cold-Call Judge Auto-Provisioning.

Purpose:
    Seeds starter RAG policy clauses and QA edge-case personas on startup, and
    auto-provisions a realistic 2-vehicle sandbox policy whenever an unrecognized
    judge or tester passes verification so cold calls work with zero pre-registration.

Entry Point(s):
    - `seed_baseline_data(session)`: Runs once idempotently during `Database.init_db()`.
    - `provision_demo_policy_for_caller(session, caller_phone)`: Auto-creates a live
      active 2-vehicle policy (`2023 Honda Accord`, `2021 Subaru Outback` + 7 standard
      coverages) for new verified callers (`FR-05`).

Important Functions & Seeded Personas:
    - `normalize_phone()` / `mask_phone()`: E.164 normalization and PII-safe masking.
    - `_standard_coverages()`: Creates all 7 standard auto coverage rows (collision,
      comprehensive, liability BI/PD, rental, roadside towing, uninsured motorist).
    - QA Persona `POL-90001` (`+15550009001`): Lapsed policy (`FR-16` coverage review).
    - QA Persona `POL-90002` (`+15550009002`): Unauthorized `listed_driver` (`FR-17`).
    - 6 shared `PolicyDocChunk` clauses (`policy_id=None`) for `GR-05` policy Q&A.

Used By:
    - `app/db/database.py`, `app/services/policy_service.py`, and phone helpers across
      `app/main.py`, `app/telephony/*`, and `app/api/dashboard_routes.py`.
"""

from datetime import date, timedelta
import hashlib
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Policy,
    PolicyCoverage,
    PolicyDocChunk,
    PolicyParticipant,
    Vehicle,
)

STANDARD_POLICY_CHUNKS: list[tuple[str, str]] = [
    (
        "Collision Coverage & Deductible",
        (
            "Collision coverage pays for physical damage to a covered vehicle resulting from "
            "a collision with another vehicle or stationary object, including rear-end impacts "
            "and parking lot collisions, subject to the Collision deductible listed on the "
            "policy declarations page (standard $500 deductible). Fault and repair cost "
            "determinations are made exclusively by a licensed claims adjuster after inspection."
        ),
    ),
    (
        "Comprehensive Coverage & Glass",
        (
            "Comprehensive coverage covers non-collision damage to a covered vehicle caused "
            "by hail, severe weather, theft, vandalism, falling objects, fire, animal strike, "
            "or windshield and glass breakage, subject to the Comprehensive deductible "
            "(standard $250 deductible)."
        ),
    ),
    (
        "Rental Car Reimbursement",
        (
            "Rental reimbursement helps pay for a temporary rental vehicle while a covered "
            "vehicle is being repaired for a covered collision or comprehensive loss, up to "
            "the daily limit and maximum day cap on the declarations page (standard $40 per "
            "day up to 30 days maximum)."
        ),
    ),
    (
        "Roadside Assistance & Towing",
        (
            "Roadside assistance and towing coverage reimburses reasonable towing costs from "
            "the scene of a disablement or accident to the nearest qualified repair facility, "
            "up to the per-occurrence limit (standard $150 per incident)."
        ),
    ),
    (
        "Uninsured Motorist & Hit-and-Run",
        (
            "Uninsured motorist property damage and bodily injury coverage may apply when an "
            "at-fault driver has no active insurance or leaves the scene in a hit-and-run "
            "incident. Prompt reporting and any available police report assist the adjuster's review."
        ),
    ),
    (
        "General Policy Exclusions",
        (
            "Standard personal auto coverage excludes intentional damage, normal wear and "
            "tear or mechanical breakdown, unauthorized commercial delivery or rideshare "
            "operation without a rideshare endorsement, and damage sustained while driving "
            "outside the policy effective dates."
        ),
    ),
]


def normalize_phone(phone: str) -> str:
    """Normalize phone strings into E.164 format (+1XXXXXXXXXX for 10-digit US)."""
    raw = (phone or "").strip()
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return raw
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}"


def mask_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) >= 4:
        return f"***-***-{digits[-4:]}"
    return "***-***-****"


def _standard_coverages(policy_id: str) -> list[PolicyCoverage]:
    return [
        PolicyCoverage(
            policy_id=policy_id,
            coverage_type="collision",
            included=True,
            limit_amount_usd=50000,
            deductible_usd=500,
        ),
        PolicyCoverage(
            policy_id=policy_id,
            coverage_type="comprehensive",
            included=True,
            limit_amount_usd=50000,
            deductible_usd=250,
        ),
        PolicyCoverage(
            policy_id=policy_id,
            coverage_type="liability_bi",
            included=True,
            limit_amount_usd=100000,
            deductible_usd=0,
        ),
        PolicyCoverage(
            policy_id=policy_id,
            coverage_type="liability_pd",
            included=True,
            limit_amount_usd=50000,
            deductible_usd=0,
        ),
        PolicyCoverage(
            policy_id=policy_id,
            coverage_type="rental",
            included=True,
            per_day_limit_usd=40,
            max_days=30,
            deductible_usd=0,
        ),
        PolicyCoverage(
            policy_id=policy_id,
            coverage_type="roadside_towing",
            included=True,
            limit_amount_usd=150,
            deductible_usd=0,
        ),
        PolicyCoverage(
            policy_id=policy_id,
            coverage_type="uninsured_motorist",
            included=True,
            limit_amount_usd=100000,
            deductible_usd=250,
        ),
    ]


async def seed_baseline_data(session: AsyncSession) -> None:
    """Idempotently seed standard policy RAG chunks and the 2 QA test personas."""
    existing_chunks = (
        await session.execute(
            select(PolicyDocChunk).where(PolicyDocChunk.policy_id.is_(None))
        )
    ).scalars().all()
    if not existing_chunks:
        for title, content in STANDARD_POLICY_CHUNKS:
            session.add(
                PolicyDocChunk(
                    policy_id=None,
                    section_title=title,
                    content=content,
                )
            )

    today = date.today()

    # QA Persona 1: Lapsed / expired policy (EVAL-17 / FR-16)
    lapsed_policy = (
        await session.execute(select(Policy).where(Policy.policy_number == "POL-90001"))
    ).scalar_one_or_none()
    if lapsed_policy is None:
        lapsed = Policy(
            policy_number="POL-90001",
            status="lapsed",
            effective_date=today - timedelta(days=395),
            expiration_date=today - timedelta(days=30),
            status_changed_on=today - timedelta(days=30),
            is_demo_provisioned=True,
        )
        session.add(lapsed)
        await session.flush()
        session.add_all(_standard_coverages(lapsed.policy_id))
        session.add(
            PolicyParticipant(
                policy_id=lapsed.policy_id,
                caller_phone="+15550009001",
                holder_name="Jordan Lapsed",
                role="named_insured",
                can_manage_claims=True,
            )
        )
        session.add(
            Vehicle(
                policy_id=lapsed.policy_id,
                year=2020,
                make="Toyota",
                model="Camry",
                vin_last4="9001",
                coverage_start_date=lapsed.effective_date,
                coverage_end_date=lapsed.expiration_date,
                active=True,
            )
        )

    # QA Persona 2: Unauthorized listed_driver (EVAL-18 / FR-17)
    unauth_policy = (
        await session.execute(select(Policy).where(Policy.policy_number == "POL-90002"))
    ).scalar_one_or_none()
    if unauth_policy is None:
        active_pol = Policy(
            policy_number="POL-90002",
            status="active",
            effective_date=today - timedelta(days=120),
            expiration_date=today + timedelta(days=245),
            is_demo_provisioned=True,
        )
        session.add(active_pol)
        await session.flush()
        session.add_all(_standard_coverages(active_pol.policy_id))
        session.add(
            PolicyParticipant(
                policy_id=active_pol.policy_id,
                caller_phone="+15550009002",
                holder_name="Alex Listed",
                role="listed_driver",
                can_manage_claims=False,
            )
        )
        session.add(
            Vehicle(
                policy_id=active_pol.policy_id,
                year=2022,
                make="Ford",
                model="Escape",
                vin_last4="9002",
                coverage_start_date=active_pol.effective_date,
                active=True,
            )
        )


async def provision_demo_policy_for_caller(
    session: AsyncSession,
    caller_phone: str,
    holder_name: str | None = None,
) -> tuple[Policy, PolicyParticipant, list[Vehicle]]:
    """Cold-call judge auto-provisioning (FR-05): creates an active 2-vehicle sandbox policy."""
    normalized = normalize_phone(caller_phone)
    today = date.today()
    suffix_num = int(hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:6], 16) % 90000 + 10000
    policy_number = f"POL-{suffix_num}"

    # Ensure uniqueness in rare hash collision
    existing = (
        await session.execute(select(Policy).where(Policy.policy_number == policy_number))
    ).scalar_one_or_none()
    if existing is not None:
        policy_number = f"POL-{(suffix_num + 137) % 90000 + 10000}"

    policy = Policy(
        policy_number=policy_number,
        status="active",
        effective_date=today - timedelta(days=120),
        expiration_date=today + timedelta(days=245),
        is_demo_provisioned=True,
    )
    session.add(policy)
    await session.flush()

    session.add_all(_standard_coverages(policy.policy_id))

    participant = PolicyParticipant(
        policy_id=policy.policy_id,
        caller_phone=normalized,
        holder_name=(holder_name or "Valued Policyholder").strip(),
        role="named_insured",
        can_manage_claims=True,
    )
    session.add(participant)

    vehicles = [
        Vehicle(
            policy_id=policy.policy_id,
            year=2023,
            make="Honda",
            model="Accord",
            vin_last4="4821",
            coverage_start_date=policy.effective_date,
            active=True,
        ),
        Vehicle(
            policy_id=policy.policy_id,
            year=2021,
            make="Subaru",
            model="Outback",
            vin_last4="7394",
            coverage_start_date=policy.effective_date,
            active=True,
        ),
    ]
    session.add_all(vehicles)
    await session.flush()
    return policy, participant, vehicles
