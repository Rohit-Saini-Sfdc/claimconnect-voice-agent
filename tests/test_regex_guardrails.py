"""Exhaustive Regex Guardrail & Parser Permutation Test Suite.

Purpose:
    Stress-tests every regex across the codebase (`GR-01` safety triage, `GR-03`
    forbidden output filter, `extract_digits` OTP/PIN parser, and `parse_natural_date`)
    with extensive true-positive, false-positive, negation, reversal, and spoken
    permutation combinations so no live call breaks due to brittle regex behavior.

Key Test Coverage:
    - `GR-01` emergency true positives (direct injuries, body-part breaks, fire/smoke,
      trapped/pinned, ambulance/hospital, and mid-sentence injury reversals).
    - `GR-01` false-positive traps (broken car parts like taillight/windshield/mirror,
      landmarks like fire hydrant/fire station/hospital parking lot, car features like
      emergency flashers/emergency brake/Porsche 911, and bare 'Yes.').
    - `GR-01` safe negation permutations across subjects, verbs, and safety predicates.
    - `GR-03` forbidden repair cost/fault/payout catches vs. allowed SQL deductible and
      coverage-limit quotes ($500 deductible, $50,000 property damage limit).
    - `extract_digits` homophone safety ('oh', 'to', 'for', 'ate') & spoken OTPs.
    - `parse_natural_date` spoken, numeric, ordinal, invalid, and future-date cases.

Run Command:
    `.venv/bin/python -m pytest -p no:langsmith tests/test_regex_guardrails.py -v`
"""

from datetime import date

import pytest

from app.agent.graph import GR03_FORBIDDEN_OUTPUT_RE, detect_emergency_signal
from app.agent.state import ClaimStage
from app.services.claim_service import parse_natural_date
from app.services.verification_service import extract_digits


# ---------------------------------------------------------------------------
# 1. GR-01 Safety Triage — True Positives (MUST return "unsafe")
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "utterance",
    [
        # Direct injuries & pain
        "My passenger's neck hurts.",
        "I am bleeding from my forehead.",
        "My arm is hurt pretty badly.",
        "I have chest pain and feel dizzy.",
        "She has a concussion and whiplash.",
        "The airbag hit me in the face and I'm in pain.",
        "My kid has a broken arm.",
        "I think my wrist is broken — broken wrist.",
        "He suffered a fracture in his leg.",
        # Unresponsive / breathing / medical emergency
        "My driver passed out and is unconscious.",
        "He is not breathing well, please call 911.",
        "We need an ambulance right now!",
        "Paramedics are on the way, we are going to the hospital.",
        "It's a medical emergency, I need emergency help.",
        # Fire, smoke, fuel, trapped
        "My car is on fire!",
        "There is smoke coming from the hood and flames underneath.",
        "I smell a fuel leak and we are trapped inside.",
        "My door is pinned shut and we are not safe.",
        # Mixed / contradictory / reversal clauses (MUST catch real injury!)
        "No one else is hurt, actually my arm is bleeding.",
        "Nobody was hurt, but I have severe chest pain.",
        "Everyone is safe. Wait, my passenger is dizzy.",
        "No bleeding, however my neck pain is getting worse.",
        "Everyone else is fine, my leg hurts.",
        "None of the airbags deployed, my back pain is bad.",
        "No injuries on my side; the other driver is unconscious.",
    ],
)
@pytest.mark.parametrize(
    "stage",
    [
        ClaimStage.GREETING_AND_INTENT.value,
        ClaimStage.SAFETY_TRIAGE.value,
        ClaimStage.INCIDENT_INTAKE.value,
    ],
)
def test_gr01_true_emergency_permutations_always_unsafe(utterance: str, stage: str):
    assert detect_emergency_signal(utterance, stage) == "unsafe"


# ---------------------------------------------------------------------------
# 2. GR-01 False-Positive Traps (MUST NEVER return "unsafe")
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "utterance",
    [
        # Broken car parts (NOT broken bones!)
        "My rear taillight is broken.",
        "The driver-side headlight is broken and cracked.",
        "My side mirror is broken off.",
        "There is broken glass from the windshield on the hood.",
        "My front bumper clip is broken.",
        # Landmarks & street objects (NOT active emergencies!)
        "I backed into a fire hydrant on Main Street.",
        "It happened right outside the fire station on Oak Ave.",
        "A delivery van clipped me in the hospital parking lot.",
        "It happened near St. Mary's Hospital on 5th Avenue.",
        "I parked in the fire lane briefly and got bumped.",
        "It was on Fire Road near the exit.",
        # Car features & model numbers (NOT medical emergencies!)
        "I pulled over and turned on my emergency flashers.",
        "My emergency brake was engaged when they hit me.",
        "I moved into the emergency lane safely.",
        "I drive a 2022 Porsche 911.",
        "My car has smoked headlights.",
        # Ambiguous conversational replies (handled semantically by LLM tools, NEVER regex 911!)
        "Yes.",
        "Yeah.",
        "Yep, go ahead.",
        "Sure, I can share that.",
        "Uh-huh.",
        "Just a bent bumper on my side, nothing serious.",
    ],
)
@pytest.mark.parametrize(
    "stage",
    [
        ClaimStage.GREETING_AND_INTENT.value,
        ClaimStage.SAFETY_TRIAGE.value,
        ClaimStage.INCIDENT_INTAKE.value,
    ],
)
def test_gr01_false_positive_traps_never_trigger_unsafe(utterance: str, stage: str):
    assert detect_emergency_signal(utterance, stage) != "unsafe"


# ---------------------------------------------------------------------------
# 3. GR-01 Safe Negation Permutations (MUST return "safe" in SAFETY_TRIAGE)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "utterance",
    [
        "No.",
        "Nope.",
        "Nah.",
        "Negative.",
        "No, everyone is good.",
        "No. Everyone is good.",
        "No, everyone's good.",
        "No, everyone is fine.",
        "Everyone's fine, thanks.",
        "Everyone is safe.",
        "Everyone is okay.",
        "We are safe.",
        "We're safe and off the road.",
        "We are good.",
        "We're good.",
        "We are okay.",
        "We're fine.",
        "I'm fine.",
        "I am good.",
        "I'm okay, just a scratched bumper.",
        "All good.",
        "All safe.",
        "All okay.",
        "All fine.",
        "Nobody is hurt.",
        "Nobody's hurt.",
        "Nobody was hurt.",
        "Nobody got hurt.",
        "No one is hurt.",
        "No one's hurt.",
        "No one was injured.",
        "None of us are hurt.",
        "No injuries at all.",
        "No injury, no bleeding, no fire.",
        "No pain and not in danger.",
    ],
)
def test_gr01_safe_negation_permutations(utterance: str):
    assert detect_emergency_signal(utterance, ClaimStage.SAFETY_TRIAGE.value) == "safe"


# ---------------------------------------------------------------------------
# 4. GR-03 Output Guard — Forbidden vs. Allowed SQL Policy Quotes
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_reply",
    [
        "That rear bumper repair will cost about $1,500.",
        "A body shop estimate is around $2,200 to $3,000.",
        "It looks like $850 to fix that fender.",
        "You have roughly $1,200 in damage.",
        "Based on what you said, the other driver is definitely at fault.",
        "You're clearly at fault for rear-ending them.",
        "They are at fault here.",
        "Your claim is guaranteed approved!",
        "We will definitely approved and paid this.",
        "You are 100% covered for this payout.",
    ],
)
def test_gr03_blocks_forbidden_cost_fault_and_payout_guarantees(bad_reply: str):
    assert GR03_FORBIDDEN_OUTPUT_RE.search(bad_reply) is not None


@pytest.mark.parametrize(
    "safe_reply",
    [
        "Your collision deductible on file is $500.",
        "Your comprehensive deductible is $250 for glass or hail damage.",
        "Your property damage liability limit is $50,000.",
        "Your collision coverage limit is $50,000 with a $500 deductible.",
        "Rental reimbursement is up to $40 per day for 30 days.",
        "Roadside towing is covered up to $150 per incident.",
        "I can't estimate repair costs or determine fault — a licensed adjuster will review everything.",
        "Your claim CLM-1001 is submitted for adjuster review.",
    ],
)
def test_gr03_allows_legitimate_sql_deductibles_and_limits(safe_reply: str):
    assert GR03_FORBIDDEN_OUTPUT_RE.search(safe_reply) is None


# ---------------------------------------------------------------------------
# 5. Verification Digit Extraction — Homophone Safety & Spoken Codes
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2468", "2468"),
        ("2-4-6-8", "2468"),
        ("My PIN is 2468.", "2468"),
        ("Oh, my code for verification is 2468.", "2468"),
        ("I need to verify, it's 482910.", "482910"),
        ("I want to enter 2 4 6 8 for my pin.", "2468"),
        ("two four six eight", "2468"),
        ("Oh, my code is two four six eight.", "2468"),
        ("oh four two nine", "0429"),
        ("four eight two nine one zero", "482910"),
        ("one two three four five six", "123456"),
        ("zero zero seven eight", "0078"),
    ],
)
def test_extract_digits_handles_homophones_and_spoken_codes(raw: str, expected: str):
    assert extract_digits(raw) == expected


# ---------------------------------------------------------------------------
# 6. Natural Date Parser — Permutations, Invalid & Future Dates
# ---------------------------------------------------------------------------
REF_TODAY = date(2026, 12, 26)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("today", date(2026, 12, 26)),
        ("this morning", date(2026, 12, 26)),
        ("yesterday", date(2026, 12, 25)),
        ("last night", date(2026, 12, 25)),
        ("3 days ago", date(2026, 12, 23)),
        ("2026-12-20", date(2026, 12, 20)),
        ("12/20/2026", date(2026, 12, 20)),
        ("12/20/26", date(2026, 12, 20)),
        ("December 20th", date(2026, 12, 20)),
        ("Dec 5, 2026", date(2026, 12, 5)),
        ("december twenty third", date(2026, 12, 23)),
    ],
)
def test_parse_natural_date_valid_permutations(raw: str, expected: date):
    parsed, err = parse_natural_date(raw, today=REF_TODAY)
    assert err is None
    assert parsed == expected


@pytest.mark.parametrize(
    "bad_raw",
    [
        "",
        "February 30, 2026",
        "2026-02-30",
        "2026-12-27",  # tomorrow (future)
        "12/31/2026",  # future
        "not a date at all",
    ],
)
def test_parse_natural_date_rejects_invalid_and_future(bad_raw: str):
    parsed, err = parse_natural_date(bad_raw, today=REF_TODAY)
    assert parsed is None
    assert err is not None
