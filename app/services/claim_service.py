"""FNOL Claim Lifecycle, Natural Date Parsing, Drafts, Duplicates & `GR-04` Digests.

Purpose:
    Implements all authoritative claim write/query logic: natural-language date
    normalization, resumable dropped-call drafts (`J6`), duplicate-accident detection
    (`FR-14`), 5-minute single-use SHA-256 confirmation digests (`GR-04`), and
    sequential `CLM-XXXX` claim submission.

Entry Point(s):
    - `upsert_draft_claim()` / `find_open_draft()`: Create, update, and recover drafts.
    - `create_confirmation_digest()` / `submit_verified_claim()`: Enforce `GR-04`
      server-side confirmation matching before creating an official `CLM-XXXX` claim.

Important Functions:
    - `parse_natural_date()`: Parses spoken dates ("yesterday", "last Tuesday",
      "March 5") into ISO dates and rejects future dates.
    - `normalize_incident_type()` / `normalize_location()`: Canonicalizes intake fields
      for reliable duplicate matching.
    - `format_spoken_claim_number()` / `next_claim_number()`: Generates sequential
      `CLM-1001+` IDs and TTS-friendly read-back strings.
    - `compute_summary_digest()` / `build_canonical_summary_payload()` /
      `invalidate_call_digests()`: Server-side `GR-04` digest hashing & invalidation.
    - `find_potential_duplicates()` / `list_policy_claims()`: Duplicate & status lookups.

Used By:
    - `app/agent/tool_registry.py`, `app/agent/graph.py`, and
      `app/telephony/mms_routes.py`.
"""

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Claim, ConfirmationDigest, Policy, Vehicle
from app.db.seed import normalize_phone
from app.services.policy_service import evaluate_policy_in_force

DIGEST_TTL_MINUTES = 5

MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

ORDINAL_WORDS: dict[str, int] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "eleventh": 11,
    "twelfth": 12,
    "thirteenth": 13,
    "fourteenth": 14,
    "fifteenth": 15,
    "sixteenth": 16,
    "seventeenth": 17,
    "eighteenth": 18,
    "nineteenth": 19,
    "twentieth": 20,
    "twenty first": 21,
    "twenty second": 22,
    "twenty third": 23,
    "twenty fourth": 24,
    "twenty fifth": 25,
    "twenty sixth": 26,
    "twenty seventh": 27,
    "twenty eighth": 28,
    "twenty ninth": 29,
    "thirtieth": 30,
    "thirty first": 31,
}

VALID_INCIDENT_TYPES = frozenset(
    {
        "parking_lot_collision",
        "rear_end",
        "side_impact",
        "hit_and_run",
        "weather_hail",
        "glass_windshield",
        "single_vehicle",
        "other",
    }
)


def parse_natural_date(raw: str, today: date | None = None) -> tuple[date | None, str | None]:
    """Parse spoken or formatted dates naturally; rejects future dates."""
    ref = today or date.today()
    text = (raw or "").strip().lower()
    if not text:
        return None, "Date was empty."

    cleaned = re.sub(r"[,]", " ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    parsed: date | None = None

    if any(k in cleaned for k in ("today", "this morning", "this afternoon", "tonight", "just now")):
        parsed = ref
    elif "yesterday" in cleaned or "last night" in cleaned:
        parsed = ref - timedelta(days=1)
    elif m := re.search(r"(\d+)\s+days?\s+ago", cleaned):
        parsed = ref - timedelta(days=int(m.group(1)))
    elif m := re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", cleaned):
        try:
            parsed = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None, "That calendar date does not exist."
    elif m := re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", cleaned):
        month, day = int(m.group(1)), int(m.group(2))
        yr_raw = m.group(3)
        year = int(yr_raw) if yr_raw else ref.year
        if year < 100:
            year += 2000
        try:
            parsed = date(year, month, day)
        except ValueError:
            return None, "That calendar date does not exist."
    else:
        # Match spoken/named month: "december 23 2026", "dec 23rd", "december twenty third"
        for m_name, m_num in MONTH_MAP.items():
            if re.search(rf"\b{m_name}\b", cleaned):
                after = re.split(rf"\b{m_name}\b", cleaned, maxsplit=1)[1].strip()
                year_match = re.search(r"\b(19\d{2}|20\d{2})\b", cleaned)
                year = int(year_match.group(1)) if year_match else ref.year

                day: int | None = None
                if d_match := re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\b", after):
                    day = int(d_match.group(1))
                elif d_match := re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\b", cleaned):
                    cand = int(d_match.group(1))
                    if 1 <= cand <= 31:
                        day = cand
                else:
                    for word, num in sorted(
                        ORDINAL_WORDS.items(), key=lambda kv: -len(kv[0])
                    ):
                        if word in cleaned:
                            day = num
                            break

                if day is not None:
                    try:
                        parsed = date(year, m_num, day)
                        # If no explicit year and parsed date is in the future, try previous year
                        if not year_match and parsed > ref:
                            parsed = date(year - 1, m_num, day)
                    except ValueError:
                        return None, "That calendar date does not exist."
                break

    if parsed is None:
        return None, f"Could not understand date '{raw}'."
    if parsed > ref:
        return None, f"Incident date {parsed.isoformat()} cannot be in the future."
    return parsed, None


def normalize_incident_type(raw: str) -> str:
    text = (raw or "").strip().lower()
    if text in VALID_INCIDENT_TYPES:
        return text
    if any(k in text for k in ("rear", "back", "behind", "rear-end")):
        return "rear_end"
    if any(k in text for k in ("parking", "parked", "lot", "garage")):
        return "parking_lot_collision"
    if any(k in text for k in ("hit and run", "hit-and-run", "fled", "drove off", "ran away")):
        return "hit_and_run"
    if any(k in text for k in ("side", "t-bone", "sideswipe", "lane")):
        return "side_impact"
    if any(k in text for k in ("hail", "storm", "flood", "tree", "weather")):
        return "weather_hail"
    if any(k in text for k in ("windshield", "glass", "window")):
        return "glass_windshield"
    if any(k in text for k in ("pole", "curb", "deer", "guardrail", "single")):
        return "single_vehicle"
    return "other"


def normalize_location(raw: str) -> str:
    text = (raw or "").strip().lower()
    replacements = {
        r"\bblvd\b": "boulevard",
        r"\bst\b": "street",
        r"\bave\b": "avenue",
        r"\brd\b": "road",
        r"\bdr\b": "drive",
        r"\bhwy\b": "highway",
        r"\btx\b": "texas",
        r"\bca\b": "california",
    }
    text = re.sub(r"[^\w\s]", " ", text)
    for pat, repl in replacements.items():
        text = re.sub(pat, repl, text)
    return re.sub(r"\s+", " ", text).strip()


def format_spoken_claim_number(claim_number: str) -> str:
    """Format 'CLM-1001' cleanly for TTS ('C-L-M, one zero zero one')."""
    digit_words = {
        "0": "zero",
        "1": "one",
        "2": "two",
        "3": "three",
        "4": "four",
        "5": "five",
        "6": "six",
        "7": "seven",
        "8": "eight",
        "9": "nine",
    }
    m = re.match(r"^([A-Za-z]+)-?(\d+)$", (claim_number or "").strip())
    if not m:
        return claim_number
    prefix = "-".join(m.group(1).upper())
    digits = " ".join(digit_words[d] for d in m.group(2))
    return f"{prefix}, {digits}"


async def next_claim_number(session: AsyncSession) -> str:
    rows = (
        await session.execute(
            select(Claim.claim_number).where(Claim.claim_number.is_not(None))
        )
    ).scalars().all()
    max_num = 1000
    for cn in rows:
        if m := re.match(r"^CLM-(\d+)$", cn or ""):
            max_num = max(max_num, int(m.group(1)))
    return f"CLM-{max_num + 1}"


def compute_summary_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_canonical_summary_payload(
    *,
    policy_id: str,
    vehicle_id: str,
    incident_type: str,
    incident_date: str,
    incident_time: str,
    location: str,
    description: str,
    other_driver_involved: bool,
    vehicle_drivable: bool,
    photo_evidence_status: str,
) -> dict[str, Any]:
    return {
        "policy_id": policy_id,
        "vehicle_id": vehicle_id,
        "incident_type": incident_type,
        "incident_date": incident_date,
        "incident_time": incident_time,
        "location": location.strip(),
        "description": description.strip(),
        "other_driver_involved": bool(other_driver_involved),
        "vehicle_drivable": bool(vehicle_drivable),
        "photo_evidence_status": photo_evidence_status,
    }


async def invalidate_call_digests(session: AsyncSession, call_sid: str) -> None:
    now = datetime.now(timezone.utc)
    digests = (
        await session.execute(
            select(ConfirmationDigest).where(
                ConfirmationDigest.call_sid == call_sid,
                ConfirmationDigest.consumed_at.is_(None),
                ConfirmationDigest.invalidated_at.is_(None),
            )
        )
    ).scalars().all()
    for d in digests:
        d.invalidated_at = now
    await session.flush()


async def create_confirmation_digest(
    session: AsyncSession,
    *,
    call_sid: str,
    policy_id: str,
    payload: dict[str, Any],
) -> tuple[str, datetime]:
    await invalidate_call_digests(session, call_sid)
    digest_hash = compute_summary_digest(payload)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=DIGEST_TTL_MINUTES)

    existing = (
        await session.execute(
            select(ConfirmationDigest).where(
                ConfirmationDigest.digest_hash == digest_hash
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.call_sid = call_sid
        existing.policy_id = policy_id
        existing.payload_json = json.dumps(payload, sort_keys=True)
        existing.expires_at = expires_at
        existing.consumed_at = None
        existing.invalidated_at = None
    else:
        session.add(
            ConfirmationDigest(
                digest_hash=digest_hash,
                call_sid=call_sid,
                policy_id=policy_id,
                payload_json=json.dumps(payload, sort_keys=True),
                expires_at=expires_at,
            )
        )
    await session.flush()
    return digest_hash, expires_at


async def upsert_draft_claim(
    session: AsyncSession,
    *,
    policy_id: str,
    caller_phone: str,
    call_sid: str,
    draft_claim_id: str | None = None,
    vehicle_id: str | None = None,
    incident_type: str | None = None,
    incident_date: date | None = None,
    incident_time: str | None = None,
    location: str | None = None,
    description: str | None = None,
    other_driver_involved: bool | None = None,
    other_driver_info_collected: bool | None = None,
    vehicle_drivable: bool | None = None,
    photo_evidence_status: str | None = None,
    policy_in_force: bool | None = None,
    mark_dropped: bool = False,
) -> Claim:
    claim: Claim | None = None
    if draft_claim_id:
        claim = (
            await session.execute(
                select(Claim).where(
                    Claim.claim_id == draft_claim_id, Claim.status == "draft"
                )
            )
        ).scalar_one_or_none()

    if claim is None:
        claim = Claim(
            policy_id=policy_id,
            caller_phone=normalize_phone(caller_phone),
            call_sid=call_sid,
            status="draft",
            photo_evidence_status=photo_evidence_status or "pending",
        )
        session.add(claim)

    claim.call_sid = call_sid
    if vehicle_id is not None:
        claim.vehicle_id = vehicle_id
    if incident_type is not None:
        claim.incident_type = incident_type
    if incident_date is not None:
        claim.incident_date = incident_date
    if incident_time is not None:
        claim.incident_time = incident_time
    if location is not None:
        claim.location = location
        claim.location_normalized = normalize_location(location)
    if description is not None:
        claim.description = description
    if other_driver_involved is not None:
        claim.other_driver_involved = other_driver_involved
    if other_driver_info_collected is not None:
        claim.other_driver_info_collected = other_driver_info_collected
    if vehicle_drivable is not None:
        claim.vehicle_drivable = vehicle_drivable
    if photo_evidence_status is not None:
        claim.photo_evidence_status = photo_evidence_status
    if policy_in_force is not None:
        claim.policy_in_force = policy_in_force
    if mark_dropped:
        claim.dropped_at = datetime.now(timezone.utc)
    claim.updated_at = datetime.now(timezone.utc)
    await session.flush()
    return claim


async def find_open_draft(session: AsyncSession, policy_id: str) -> Claim | None:
    return (
        await session.execute(
            select(Claim)
            .where(Claim.policy_id == policy_id, Claim.status == "draft")
            .order_by(desc(Claim.updated_at))
        )
    ).scalars().first()


async def find_potential_duplicates(
    session: AsyncSession,
    *,
    policy_id: str,
    incident_date: date,
    location: str,
    incident_type: str,
) -> list[dict[str, Any]]:
    """Detect likely duplicate non-draft claims on the same policy & date (FR-14)."""
    existing = (
        await session.execute(
            select(Claim).where(
                Claim.policy_id == policy_id,
                Claim.status != "draft",
                Claim.incident_date == incident_date,
            )
        )
    ).scalars().all()

    loc_norm = normalize_location(location)
    loc_tokens = set(loc_norm.split())
    matches: list[dict[str, Any]] = []
    for c in existing:
        c_tokens = set((c.location_normalized or "").split())
        overlap = len(loc_tokens & c_tokens) if (loc_tokens and c_tokens) else 0
        same_type = c.incident_type == incident_type
        if overlap >= 1 or same_type:
            matches.append(
                {
                    "claim_id": c.claim_id,
                    "claim_number": c.claim_number,
                    "status": c.status,
                    "incident_date": c.incident_date.isoformat() if c.incident_date else None,
                    "incident_type": c.incident_type,
                    "location": c.location,
                }
            )
    return matches


async def submit_verified_claim(
    session: AsyncSession,
    *,
    call_sid: str,
    caller_phone: str,
    policy: Policy,
    vehicle: Vehicle,
    payload: dict[str, Any],
    digest_hash: str,
    caller_confirmed: str,
    draft_claim_id: str | None = None,
    other_driver_info_collected: bool | None = None,
) -> tuple[Claim | None, str | None]:
    """Enforce GR-04 digest + explicit_yes and FR-16 policy-in-force check, then persist CLM-XXXX."""
    if caller_confirmed != "explicit_yes":
        return None, "Explicit caller confirmation ('explicit_yes') is required before submission."

    expected_hash = compute_summary_digest(payload)
    if not digest_hash or digest_hash != expected_hash:
        return None, "Confirmation digest does not match current claim facts; read summary back again."

    digest_row = (
        await session.execute(
            select(ConfirmationDigest).where(
                ConfirmationDigest.digest_hash == digest_hash,
                ConfirmationDigest.call_sid == call_sid,
            )
        )
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if digest_row is None:
        return None, "No active confirmation summary found for this call."
    if digest_row.consumed_at is not None:
        return None, "Confirmation digest has already been used."
    if digest_row.invalidated_at is not None:
        return None, "Claim details changed after read-back; please confirm the updated summary."
    exp = digest_row.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if now > exp:
        return None, "Confirmation summary expired; please confirm the summary again."

    incident_dt = date.fromisoformat(payload["incident_date"])
    in_force, _reason = evaluate_policy_in_force(policy, incident_dt, vehicle)
    final_status = "submitted" if in_force else "coverage_review"
    claim_number = await next_claim_number(session)

    claim: Claim | None = None
    if draft_claim_id:
        claim = (
            await session.execute(
                select(Claim).where(
                    Claim.claim_id == draft_claim_id, Claim.status == "draft"
                )
            )
        ).scalar_one_or_none()

    if claim is None:
        claim = Claim(
            policy_id=policy.policy_id,
            caller_phone=normalize_phone(caller_phone),
            call_sid=call_sid,
        )
        session.add(claim)

    claim.claim_number = claim_number
    claim.vehicle_id = vehicle.vehicle_id
    claim.status = final_status
    claim.policy_in_force = in_force
    claim.incident_type = payload["incident_type"]
    claim.incident_date = incident_dt
    claim.incident_time = payload["incident_time"]
    claim.location = payload["location"]
    claim.location_normalized = normalize_location(payload["location"])
    claim.description = payload["description"]
    claim.injuries_reported = False
    claim.other_driver_involved = payload["other_driver_involved"]
    claim.other_driver_info_collected = other_driver_info_collected
    claim.vehicle_drivable = payload["vehicle_drivable"]
    claim.photo_evidence_status = payload["photo_evidence_status"]
    claim.confirmation_digest = digest_hash
    claim.confirmed_at = now
    claim.dropped_at = None
    claim.updated_at = now

    digest_row.consumed_at = now
    await session.flush()
    return claim, None


async def list_policy_claims(session: AsyncSession, policy_id: str) -> list[dict[str, Any]]:
    claims = (
        await session.execute(
            select(Claim)
            .where(Claim.policy_id == policy_id, Claim.status != "draft")
            .order_by(desc(Claim.created_at))
        )
    ).scalars().all()
    return [
        {
            "claim_id": c.claim_id,
            "claim_number": c.claim_number,
            "spoken_claim_number": format_spoken_claim_number(c.claim_number or ""),
            "status": c.status,
            "policy_in_force": c.policy_in_force,
            "incident_type": c.incident_type,
            "incident_date": c.incident_date.isoformat() if c.incident_date else None,
            "location": c.location,
            "photo_evidence_status": c.photo_evidence_status,
            "adjuster_notes": c.adjuster_notes,
        }
        for c in claims
    ]
