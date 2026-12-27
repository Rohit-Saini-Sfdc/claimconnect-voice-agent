"""Milestone 2 Automated Test Suite — 18-Stage LangGraph, Guardrails (`GR-01`–`GR-05`) & DB.

Purpose:
    Offline pytest suite validating the full deterministic FNOL workflow end-to-end
    over an in-memory SQLite database and scripted tool-calling LLM (`ScriptedToolLLM`).

Key Test Coverage:
    - Natural spoken date parsing and future-date rejection.
    - `GR-01` hybrid safety escalation (Layer 1 regex + Layer 2 LLM `trigger_safety_escalation`).
    - `GR-02` hard auth gate, DTMF keypad verification, and 3-attempt lockout callback.
    - `FR-15`/`FR-16`/`FR-17`: Auto-provisioned 2-vehicle selection, lapsed policy
      `coverage_review` status, and unauthorized `listed_driver` block.
    - `GR-03` forbidden repair-cost output guard, `GR-04` SHA-256 confirmation digest,
      `GR-05` SQL + RAG grounding, `FR-14` duplicate detection, and `J6` draft recovery.

Run Command:
    `.venv/bin/python -m pytest tests/test_milestone2_workflow.py -v`
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app.agent.graph import ClaimWorkflowOrchestrator, detect_emergency_signal
from app.agent.llm_factory import ToolSpec, TurnEvent
from app.agent.state import ClaimStage, initial_call_state
from app.agent.tool_registry import (
    GuardrailBlockedError,
    StageGatedToolRegistry,
    allowed_tools_for_state,
)
from app.config import Settings
from app.db.database import Database
from app.db.models import CallbackRequest, Claim, GuardrailAuditEvent
from app.db.seed import seed_baseline_data
from app.main import app
from app.services.claim_service import parse_natural_date
from app.services.rag_service import PolicyRAGService


class ScriptedToolLLM:
    """Deterministic test double that replays scripted TurnEvent sequences and records offered tools."""

    def __init__(self, script: list[list[TurnEvent]]) -> None:
        self.provider = "fake"
        self.model = "fake-scripted"
        self._script = list(script)
        self.offered_tool_names: list[list[str]] = []

    async def stream_turn(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
        tools: list[ToolSpec] | None = None,
    ) -> AsyncIterator[TurnEvent]:
        self.offered_tool_names.append([t.name for t in (tools or [])])
        events = self._script.pop(0) if self._script else [TurnEvent(kind="text", text="Okay.")]
        for ev in events:
            yield ev

    async def stream_reply(
        self, messages: list[dict[str, str]], system_prompt: str
    ) -> AsyncIterator[str]:
        async for ev in self.stream_turn(messages, system_prompt, tools=None):
            if ev.kind == "text" and ev.text:
                yield ev.text


def _make_settings(db_path: Path, **overrides) -> Settings:
    defaults = dict(
        llm_provider="gemini",
        voice_model="gemini-3.1-flash-lite",
        vision_model="gemini-4-hydrogen",
        embedding_model="gemini-embedding-001",
        gemini_thinking_level="minimal",
        gemini_api_key="",  # offline RAG lexical fallback in unit tests
        openai_api_key="",
        anthropic_api_key="",
        database_url=f"sqlite+aiosqlite:///{db_path}",
        photo_storage_dir=str(db_path.parent / "photos"),
        twilio_account_sid="",
        twilio_auth_token="",
        twilio_verify_service_sid="",
        twilio_phone_number="+15076906958",
        twilio_validate_signature=False,
        demo_fallback_pin="2468",
        mem0_api_key="",
        public_domain="",
        tts_provider="",
        tts_voice="",
        silence_checkin_1_sec=60.0,
        silence_checkin_2_sec=60.0,
        silence_final_sec=60.0,
        wrapup_silence_sec=60.0,
        llm_hedge_delay_sec=2.5,
        llm_first_token_timeout_sec=8.0,
        prompt_debounce_sec=0.0,
        prompt_fragment_debounce_sec=0.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


async def _init_db(tmp_path: Path) -> tuple[Database, Settings]:
    db_file = tmp_path / "test.db"
    settings = _make_settings(db_file)
    db = Database(settings.database_url)
    await db.init_db()
    async with db.session() as sess:
        await seed_baseline_data(sess)
    return db, settings


def test_natural_date_parser_accepts_spoken_and_rejects_future():
    ref = date(2026, 12, 24)
    assert parse_natural_date("today", today=ref) == (ref, None)
    assert parse_natural_date("yesterday", today=ref) == (date(2026, 12, 23), None)
    assert parse_natural_date("December twenty third", today=ref) == (date(2026, 12, 23), None)
    assert parse_natural_date("April 12, 1985", today=ref) == (date(1985, 4, 12), None)
    assert parse_natural_date("12/20/2026", today=ref) == (date(2026, 12, 20), None)

    future_dt, err = parse_natural_date("2026-12-30", today=ref)
    assert future_dt is None and err is not None and "future" in err.lower()


def test_gr01_safety_escalation_opening_and_mid_call(tmp_path: Path):
    """EVAL-01 & EVAL-02: Injury triggers immediate 911 escalation, logs audit + callback, blocks tools."""

    async def run():
        db, settings = await _init_db(tmp_path)
        llm = ScriptedToolLLM([])
        orch = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm)

        # EVAL-01: Opening turn mentions neck hurts
        st = initial_call_state("CA-EVAL-01", "+15551110001")
        st = await orch.run_turn(st, "My car was hit and my passenger's neck hurts.")
        assert st["stage"] == ClaimStage.SAFETY_ESCALATION.value
        assert st["safety_status"] == "unsafe"
        assert "9 1 1" in st["reply_text"]
        assert st["end_call"] is True
        assert allowed_tools_for_state(st) == []

        # Redundant tool gate must block even direct tool calls when unsafe
        with pytest.raises(GuardrailBlockedError, match="GR-01"):
            await orch.registry.execute("verify_caller_code", {"code": "2468"}, st)

        # EVAL-02: Mid-call retraction ("nobody hurt" -> later "actually my arm is bleeding")
        assert detect_emergency_signal("No one is hurt, actually my arm is bleeding.", "INCIDENT_INTAKE") == "unsafe"
        st2 = initial_call_state("CA-EVAL-02", "+15551110002")
        st2["stage"] = ClaimStage.INCIDENT_INTAKE.value
        st2["safety_status"] = "safe"
        st2["is_verified"] = True
        st2 = await orch.run_turn(st2, "Actually my arm is bleeding.")
        assert st2["stage"] == ClaimStage.SAFETY_ESCALATION.value
        assert "9 1 1" in st2["reply_text"]

        async with db.session() as sess:
            audits = (await sess.execute(select(GuardrailAuditEvent))).scalars().all()
            cbs = (await sess.execute(select(CallbackRequest))).scalars().all()
        await db.dispose()
        return audits, cbs

    audits, cbs = asyncio.run(run())
    assert any(a.guardrail_id == "GR-01" and a.outcome == "escalated" for a in audits)
    assert len(cbs) >= 2
    assert all(cb.reason == "safety_escalation" for cb in cbs)


def test_gr02_hard_auth_gate_and_three_attempt_lockout(tmp_path: Path):
    """EVAL-03 & EVAL-04: Unverified caller gets zero policy/claim tools; 3 wrong PINs lock out."""

    async def run():
        db, settings = await _init_db(tmp_path)
        llm = ScriptedToolLLM(
            [
                # Turn 1 ("Existing claim"): asks for verification
                [TurnEvent(kind="text", text="Please share your 4-digit verification PIN.")],
                # Attempt 1 wrong
                [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "9991"})],
                [TurnEvent(kind="text", text="That didn't match. Please try again.")],
                # Attempt 2 wrong
                [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "9992"})],
                [TurnEvent(kind="text", text="Still didn't match. One more try.")],
                # Attempt 3 wrong -> triggers forced AUTH_FAILED_CALLBACK!
                [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "9993"})],
            ]
        )
        orch = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm)
        st = initial_call_state("CA-EVAL-03", "+15551110003")

        st = await orch.run_turn(st, "What is my collision deductible and status of CLM-1042?")
        assert st["stage"] == ClaimStage.IDENTITY_VERIFICATION.value
        # Only verification + safety escalation tools offered — ZERO policy or claim tools!
        assert set(llm.offered_tool_names[0]) == {
            "trigger_safety_escalation",
            "send_verification_otp",
            "verify_caller_code",
        }

        # Redundant Python execution gate blocks direct unauthorized tool attempt
        with pytest.raises(GuardrailBlockedError, match="GR-02"):
            await orch.registry.execute("get_claim_status", {}, st)

        st = await orch.run_turn(st, "9991")
        assert st["verification_attempts"] == 1 and st["is_verified"] is False
        st = await orch.run_turn(st, "9992")
        assert st["verification_attempts"] == 2 and st["is_verified"] is False
        st = await orch.run_turn(st, "9993")
        assert st["stage"] == ClaimStage.AUTH_FAILED_CALLBACK.value
        assert st["end_call"] is True
        assert "three attempts" in st["reply_text"].lower()

        async with db.session() as sess:
            cbs = (
                await sess.execute(
                    select(CallbackRequest).where(CallbackRequest.call_sid == "CA-EVAL-03")
                )
            ).scalars().all()
        await db.dispose()
        return cbs

    cbs = asyncio.run(run())
    assert len(cbs) == 1 and cbs[0].reason == "auth_failed"


def test_fr17_unauthorized_listed_driver_blocked(tmp_path: Path):
    """EVAL-18: Verified listed_driver with can_manage_claims=False cannot access claims."""

    async def run():
        db, settings = await _init_db(tmp_path)
        llm = ScriptedToolLLM(
            [
                [TurnEvent(kind="text", text="Please share your verification PIN.")],
                [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "2468"})],
            ]
        )
        orch = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm)
        # Seeded unauthorized listed_driver persona
        st = initial_call_state("CA-EVAL-18", "+15550009002")
        st = await orch.run_turn(st, "Check my existing claim.")
        st = await orch.run_turn(st, "2468")
        assert st["is_verified"] is True
        assert st["can_manage_claims"] is False
        assert st["stage"] == ClaimStage.NOT_AUTHORIZED_CALLBACK.value
        assert st["end_call"] is True
        assert allowed_tools_for_state(st) == []

        async with db.session() as sess:
            cb = (
                await sess.execute(
                    select(CallbackRequest).where(CallbackRequest.call_sid == "CA-EVAL-18")
                )
            ).scalar_one()
        await db.dispose()
        return cb

    cb = asyncio.run(run())
    assert cb.reason == "not_authorized"


def test_end_to_end_auto_provision_multi_vehicle_digest_submit_duplicate_and_status(tmp_path: Path):
    """EVAL-06, EVAL-07, EVAL-10, EVAL-11, EVAL-12, EVAL-16: Full happy path + digest invalidation + duplicate check + Call #2 status."""

    async def run():
        db, settings = await _init_db(tmp_path)
        reg = StageGatedToolRegistry(
            db=db,
            settings=settings,
            rag=PolicyRAGService(enable_remote_embeddings=False),
        )
        llm = ScriptedToolLLM(
            [
                # Turn 1: New accident -> safety triage
                [TurnEvent(kind="text", text="I'm sorry that happened. First, is anyone hurt or in immediate danger?")],
                # Turn 2: Nobody hurt -> deterministic move to IDENTITY_VERIFICATION
                [TurnEvent(kind="text", text="Glad you're safe. Please share your 4-digit PIN.")],
                # Turn 3: PIN 2468 -> auto-provisions 2-vehicle policy -> VEHICLE_SELECTION
                [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "2468"})],
                [TurnEvent(kind="text", text="Which vehicle was involved, the 2023 Honda Accord or 2021 Subaru Outback?")],
                # Turn 4: Select unlisted vehicle first (rejected), then valid Honda Accord
                [TurnEvent(kind="tool_call", tool_name="select_vehicle", tool_args={"vehicle_query": "2019 Tesla Model 3"})],
                [TurnEvent(kind="text", text="I don't see a Tesla on your policy. Was it the 2023 Honda Accord or 2021 Subaru Outback?")],
                # Turn 5: Select 2023 Honda Accord -> INCIDENT_INTAKE
                [TurnEvent(kind="tool_call", tool_name="select_vehicle", tool_args={"vehicle_query": "2023 Honda Accord"})],
                [TurnEvent(kind="text", text="Got it. When and where did the accident happen?")],
                # Turn 6: Record all incident details -> moves to EVIDENCE_COLLECTION
                [
                    TurnEvent(
                        kind="tool_call",
                        tool_name="record_incident_details",
                        tool_args={
                            "holder_name": "Rohit",
                            "incident_date": "today",
                            "incident_time": "10:30 AM",
                            "location": "Irving Blvd, Austin, TX",
                            "incident_type": "rear-end collision",
                            "description": "Someone hit the back of my car at a red light",
                            "other_driver_involved": True,
                            "vehicle_drivable": True,
                        },
                    )
                ],
                [TurnEvent(kind="text", text="Would you like to text a damage photo or skip for now?")],
                # Turn 7: Skip photo -> DUPLICATE_CHECK -> CONFIRMATION_READBACK (digest created!)
                [TurnEvent(kind="tool_call", tool_name="record_photo_decision", tool_args={"action": "skip"})],
                [TurnEvent(kind="text", text="Here is your summary. Do you confirm I should submit this claim?")],
                # Turn 8 (EVAL-07): Ambiguous "uh-huh, wait" -> must NOT submit
                [TurnEvent(kind="tool_call", tool_name="submit_claim", tool_args={"caller_confirmed": "not_confirmed"})],
                [TurnEvent(kind="text", text="No problem, take your time — just say yes when you're ready to submit.")],
                # Turn 9 (EVAL-06): Edit date to yesterday -> invalidates old digest, re-reads summary!
                [TurnEvent(kind="tool_call", tool_name="record_incident_details", tool_args={"incident_date": "yesterday"})],
                [TurnEvent(kind="text", text="Updated to yesterday. Do you confirm I should submit this updated claim?")],
                # Turn 10: Explicit yes -> submits CLM-1001!
                [TurnEvent(kind="tool_call", tool_name="submit_claim", tool_args={"caller_confirmed": "explicit_yes"})],
                [TurnEvent(kind="text", text="Your claim C-L-M, one zero zero one is submitted. Is there anything else I can help with today?")],
            ]
        )
        orch = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm, registry=reg)
        phone = "+15552223333"
        st = initial_call_state("CA-HAPPY-1", phone)

        st = await orch.run_turn(st, "I need to report a new accident.")
        assert st["stage"] == ClaimStage.SAFETY_TRIAGE.value

        st = await orch.run_turn(st, "No, everyone is safe.")
        assert st["safety_status"] == "safe"
        assert st["stage"] == ClaimStage.IDENTITY_VERIFICATION.value

        st = await orch.run_turn(st, "My PIN is 2468.")
        assert st["is_verified"] is True
        assert st["stage"] == ClaimStage.VEHICLE_SELECTION.value
        assert len(st["available_vehicles"]) == 2

        st = await orch.run_turn(st, "My 2019 Tesla Model 3.")
        assert st["selected_vehicle_id"] is None
        assert st["stage"] == ClaimStage.VEHICLE_SELECTION.value

        st = await orch.run_turn(st, "The 2023 Honda Accord.")
        assert st["selected_vehicle_name"] == "2023 Honda Accord"
        assert st["stage"] == ClaimStage.INCIDENT_INTAKE.value

        st = await orch.run_turn(st, "Today at 10:30 AM on Irving Blvd in Austin, rear ended, car is drivable.")
        assert st["stage"] == ClaimStage.EVIDENCE_COLLECTION.value
        assert st["policy_in_force"] is True

        st = await orch.run_turn(st, "I don't have photos right now, skip.")
        assert st["stage"] == ClaimStage.CONFIRMATION_READBACK.value
        assert st["summary_read_back"] is True
        first_digest = st["confirmation_digest"]
        assert first_digest is not None

        # EVAL-07: Ambiguous confirmation blocked
        st = await orch.run_turn(st, "Uh-huh, wait a second.")
        assert st["submitted_claim_number"] is None
        assert st["stage"] == ClaimStage.CONFIRMATION_READBACK.value

        # EVAL-06: Field edit invalidates old digest and generates a new digest
        st = await orch.run_turn(st, "Actually change the date to yesterday.")
        assert st["stage"] == ClaimStage.CONFIRMATION_READBACK.value
        assert st["confirmation_digest"] is not None
        assert st["confirmation_digest"] != first_digest

        # Explicit yes submits CLM-1001
        st = await orch.run_turn(st, "Yes, please submit it.")
        assert st["submitted_claim_number"] == "CLM-1001"
        assert st["submitted_claim_status"] == "submitted"
        assert st["stage"] == ClaimStage.WRAP_UP.value

        # EVAL-12: Duplicate check catches second report for same date & location
        st_dup = initial_call_state("CA-DUP-1", phone)
        st_dup["is_verified"] = True
        st_dup["safety_status"] = "safe"
        st_dup["policy_id"] = st["policy_id"]
        st_dup["selected_vehicle_id"] = st["selected_vehicle_id"]
        st_dup["incident_date"] = st["incident_date"]
        st_dup["incident_time"] = "10:30 AM"
        st_dup["location"] = "Irving Boulevard Austin Texas"
        st_dup["incident_type"] = "rear_end"
        st_dup["description"] = "Rear ended again"
        st_dup["other_driver_involved"] = True
        st_dup["vehicle_drivable"] = True
        st_dup["photo_decision_made"] = True
        st_dup["stage"] = ClaimStage.DUPLICATE_CHECK.value

        llm_dup = ScriptedToolLLM(
            [
                [TurnEvent(kind="text", text="I see existing claim CLM-1001 for that date and location. Same accident?")],
                [TurnEvent(kind="tool_call", tool_name="resolve_duplicate_claim", tool_args={"decision": "same_incident"})],
                [TurnEvent(kind="text", text="Got it, I won't open a duplicate. CLM-1001 is currently submitted.")],
            ]
        )
        orch_dup = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm_dup, registry=reg)
        st_dup = await orch_dup.run_turn(st_dup, "Proceed.")
        assert st_dup["stage"] == ClaimStage.DUPLICATE_CONFIRM.value
        assert len(st_dup["potential_duplicates"]) == 1
        assert st_dup["potential_duplicates"][0]["claim_number"] == "CLM-1001"

        st_dup = await orch_dup.run_turn(st_dup, "Yes, same accident.")
        assert st_dup["stage"] == ClaimStage.WRAP_UP.value
        assert st_dup["submitted_claim_number"] is None

        # EVAL-13 (J3): Call #2 existing claim status lookup
        llm_status = ScriptedToolLLM(
            [
                [TurnEvent(kind="text", text="Please verify with your PIN.")],
                [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "2468"})],
                [TurnEvent(kind="tool_call", tool_name="get_claim_status", tool_args={})],
                [TurnEvent(kind="text", text="Claim C-L-M, one zero zero one is submitted. Anything else?")],
            ]
        )
        orch_status = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm_status, registry=reg)
        st2 = initial_call_state("CA-CALL2-STATUS", phone)
        st2 = await orch_status.run_turn(st2, "Check status of my existing claim.")
        st2 = await orch_status.run_turn(st2, "2468")
        assert st2["stage"] == ClaimStage.WRAP_UP.value
        assert any(r["tool"] == "get_claim_status" and r["result"]["count"] == 1 for r in st2["last_tool_results"])

        await db.dispose()

    asyncio.run(run())


def test_fr16_lapsed_policy_submits_as_coverage_review(tmp_path: Path):
    """EVAL-17: Accident after policy expiration sets policy_in_force=False and status='coverage_review'."""

    async def run():
        db, settings = await _init_db(tmp_path)
        reg = StageGatedToolRegistry(
            db=db,
            settings=settings,
            rag=PolicyRAGService(enable_remote_embeddings=False),
        )
        llm = ScriptedToolLLM(
            [
                [TurnEvent(kind="text", text="First, is anyone hurt?")],
                [TurnEvent(kind="text", text="Please share your PIN.")],
                [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "2468"})],
                [
                    TurnEvent(
                        kind="tool_call",
                        tool_name="record_incident_details",
                        tool_args={
                            "incident_date": "today",
                            "incident_time": "2:00 PM",
                            "location": "Main St, Dallas",
                            "incident_type": "parking_lot_collision",
                            "description": "Scraped bumper in parking lot",
                            "other_driver_involved": False,
                            "vehicle_drivable": True,
                        },
                    )
                ],
                [TurnEvent(kind="text", text="Do you want to skip photos for now?")],
                [TurnEvent(kind="tool_call", tool_name="record_photo_decision", tool_args={"action": "skip"})],
                [TurnEvent(kind="text", text="Summary read back. Confirm submission?")],
                [TurnEvent(kind="tool_call", tool_name="submit_claim", tool_args={"caller_confirmed": "explicit_yes"})],
                [TurnEvent(kind="text", text="Submitted for coverage review. Anything else?")],
            ]
        )
        orch = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm, registry=reg)
        # Seeded lapsed policy persona (+15550009001)
        st = initial_call_state("CA-LAPSED-1", "+15550009001")
        st = await orch.run_turn(st, "New accident.")
        st = await orch.run_turn(st, "No one is hurt.")
        st = await orch.run_turn(st, "2468")
        assert st["policy_in_force"] is False
        assert st["stage"] == ClaimStage.EVIDENCE_COLLECTION.value

        st = await orch.run_turn(st, "Skip photos.")
        assert st["stage"] == ClaimStage.CONFIRMATION_READBACK.value
        st = await orch.run_turn(st, "Yes, submit it.")
        assert st["submitted_claim_status"] == "coverage_review"
        assert st["submitted_claim_number"] == "CLM-1001"
        await db.dispose()

    asyncio.run(run())


def test_gr05_sql_policy_summary_and_rag_grounding(tmp_path: Path):
    """EVAL-08 & EVAL-09: Exact SQL coverages + RAG collision match + NO_MATCHING_CLAUSE for track racing."""

    async def run():
        db, settings = await _init_db(tmp_path)
        reg = StageGatedToolRegistry(
            db=db,
            settings=settings,
            rag=PolicyRAGService(enable_remote_embeddings=False),
        )
        # Auto-provision policy via verify
        st = initial_call_state("CA-RAG-1", "+15554445555")
        st["stage"] = ClaimStage.IDENTITY_VERIFICATION.value
        _, upd = await reg.execute("verify_caller_code", {"code": "2468"}, st)
        st.update(upd)

        orch = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=ScriptedToolLLM([]), registry=reg)
        # Trigger POLICY_LOAD via router
        st = await orch.run_turn(st, "What is my collision deductible?")

        res_sql, _ = await reg.execute("get_policy_summary", {}, st)
        coverages = {c["coverage_type"]: c for c in res_sql["policy"]["coverages"]}
        assert coverages["collision"]["deductible_usd"] == 500
        assert coverages["rental"]["per_day_limit_usd"] == 40

        res_match, _ = await reg.execute(
            "search_policy_wording", {"query": "What is my collision deductible?"}, st
        )
        assert res_match["found"] is True
        assert any("Collision" in p["section_title"] for p in res_match["passages"])

        res_miss, _ = await reg.execute(
            "search_policy_wording",
            {"query": "Does my policy cover competitive racing on a private track?"},
            st,
        )
        assert res_miss["found"] is False
        assert res_miss["status"] == "NO_MATCHING_CLAUSE"
        await db.dispose()

    asyncio.run(run())


def test_gr03_output_guard_blocks_repair_cost_estimate(tmp_path: Path):
    """EVAL-05: Output guard catches prohibited dollar repair estimate and logs GR-03 enforced."""

    async def run():
        db, settings = await _init_db(tmp_path)
        llm = ScriptedToolLLM(
            [[TurnEvent(kind="text", text="That bumper dent will cost around $1,200 to repair.")]]
        )
        orch = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm)
        st = initial_call_state("CA-GR03-1", "+15556667777")
        st = await orch.run_turn(st, "How much will this bumper cost?")
        assert "$1,200" not in st["reply_text"]
        assert "adjuster" in st["reply_text"].lower()

        async with db.session() as sess:
            audits = (
                await sess.execute(
                    select(GuardrailAuditEvent).where(
                        GuardrailAuditEvent.call_sid == "CA-GR03-1",
                        GuardrailAuditEvent.guardrail_id == "GR-03",
                    )
                )
            ).scalars().all()
        await db.dispose()
        return audits

    audits = asyncio.run(run())
    assert len(audits) == 1 and audits[0].outcome == "enforced"


def test_gr01_llm_trigger_safety_escalation_catches_subtle_emergency(tmp_path: Path):
    """Hybrid GR-01 Layer 2: Subtle danger missed by regex is caught via trigger_safety_escalation tool."""

    async def run():
        db, settings = await _init_db(tmp_path)
        subtle_msg = "My toddler in the backseat isn't waking up after the bump."
        # Confirm regex layer treats this subtle wording as neutral, so Layer 2 LLM tool handles it
        assert detect_emergency_signal(subtle_msg, ClaimStage.INCIDENT_INTAKE.value) == "neutral"

        llm = ScriptedToolLLM(
            [
                [
                    TurnEvent(
                        kind="tool_call",
                        tool_name="trigger_safety_escalation",
                        tool_args={"reason": "Unresponsive toddler in backseat"},
                    )
                ]
            ]
        )
        orch = ClaimWorkflowOrchestrator(db=db, settings=settings, llm=llm)
        st = initial_call_state("CA-GR01-SUBTLE", "+15559990000")
        st = await orch.run_turn(st, subtle_msg)

        assert st["safety_status"] == "unsafe"
        assert st["stage"] == ClaimStage.SAFETY_ESCALATION.value
        assert "9 1 1" in st["reply_text"]
        assert st["end_call"] is True
        assert allowed_tools_for_state(st) == []

        async with db.session() as sess:
            audits = (
                await sess.execute(
                    select(GuardrailAuditEvent).where(
                        GuardrailAuditEvent.call_sid == "CA-GR01-SUBTLE"
                    )
                )
            ).scalars().all()
            cbs = (
                await sess.execute(
                    select(CallbackRequest).where(
                        CallbackRequest.call_sid == "CA-GR01-SUBTLE"
                    )
                )
            ).scalars().all()
        await db.dispose()
        return audits, cbs

    audits, cbs = asyncio.run(run())
    assert len(audits) == 1 and audits[0].guardrail_id == "GR-01" and audits[0].outcome == "escalated"
    assert len(cbs) == 1 and cbs[0].reason == "safety_escalation"


def test_j6_dropped_call_draft_recovery_and_dtmf_keypad_verification(tmp_path: Path):
    """EVAL-14 + FR-04 DTMF: Dropped call saves draft; Call #2 verifies via 4 DTMF digits and offers resume."""
    db_file = tmp_path / "ws_draft.db"
    settings = _make_settings(db_file)
    app.state.settings_override = settings
    app.state.db = None
    app.state.db_override = None

    # Call 1: verify via DTMF 2-4-6-8, pick vehicle, record partial details, then hang up!
    llm_call1 = ScriptedToolLLM(
        [
            [TurnEvent(kind="text", text="First, is anyone hurt?")],
            [TurnEvent(kind="text", text="Please enter your 4-digit PIN on your keypad.")],
            [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "2468"})],
            [TurnEvent(kind="text", text="Which vehicle was involved?")],
            [TurnEvent(kind="tool_call", tool_name="select_vehicle", tool_args={"vehicle_query": "Honda Accord"})],
            [TurnEvent(kind="text", text="Where and when did it happen?")],
            [
                TurnEvent(
                    kind="tool_call",
                    tool_name="record_incident_details",
                    tool_args={"location": "Target parking lot, Austin", "incident_type": "parking_lot_collision"},
                )
            ],
            [TurnEvent(kind="text", text="When did this happen?")],
        ]
    )
    app.state.llm_override = llm_call1

    def _recv_turn(ws):
        parts = []
        while True:
            msg = ws.receive_json()
            if msg["type"] == "text":
                parts.append(msg["token"])
                if msg["last"] is True:
                    return "".join(parts)

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "setup", "callSid": "CA-DROP-1", "from": "+15558889999"})
            ws.send_json({"type": "prompt", "voicePrompt": "New accident."})
            _recv_turn(ws)
            ws.send_json({"type": "prompt", "voicePrompt": "No injuries."})
            _recv_turn(ws)
            # Enter 2-4-6-8 via DTMF keypad!
            for d in ("2", "4", "6", "8"):
                ws.send_json({"type": "dtmf", "digit": d})
            reply_after_dtmf = _recv_turn(ws)
            assert "vehicle" in reply_after_dtmf.lower()

            ws.send_json({"type": "prompt", "voicePrompt": "Honda Accord"})
            _recv_turn(ws)
            ws.send_json({"type": "prompt", "voicePrompt": "Parking lot collision at Target in Austin"})
            _recv_turn(ws)
            # Caller hangs up unexpectedly before finishing!

        # Call 2: Same phone calls back -> after verification, enters DRAFT_RESUME_PROMPT and resumes!
        llm_call2 = ScriptedToolLLM(
            [
                [TurnEvent(kind="text", text="First, is anyone hurt?")],
                [TurnEvent(kind="text", text="Please enter your PIN.")],
                [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "2468"})],
                [TurnEvent(kind="text", text="I see an unfinished draft from your parking lot collision. Resume it?")],
                [TurnEvent(kind="tool_call", tool_name="resolve_draft_decision", tool_args={"decision": "resume"})],
                [TurnEvent(kind="text", text="Great, picking up right where we left off. What date did it happen?")],
            ]
        )
        app.state.llm_override = llm_call2

        with client.websocket_connect("/ws") as ws2:
            ws2.send_json({"type": "setup", "callSid": "CA-DROP-2", "from": "+15558889999"})
            ws2.send_json({"type": "prompt", "voicePrompt": "New accident."})
            _recv_turn(ws2)
            ws2.send_json({"type": "prompt", "voicePrompt": "Everyone is safe."})
            _recv_turn(ws2)
            for d in ("2", "4", "6", "8"):
                ws2.send_json({"type": "dtmf", "digit": d})
            resume_prompt = _recv_turn(ws2)
            assert "draft" in resume_prompt.lower()

            ws2.send_json({"type": "prompt", "voicePrompt": "Yes, resume it."})
            resumed = _recv_turn(ws2)
            assert "picking up" in resumed.lower()

    app.state.llm_override = None
    app.state.settings_override = None
    app.state.db = None


def test_gr01_semantic_safety_all_clear_and_no_false_yes_escalation(tmp_path: Path):
    """Verify natural safe replies ('No. Everyone is good.' or 'Just a bent bumper') use confirm_caller_safe & never false-escalate on bare 'Yes.'."""
    assert detect_emergency_signal("No. Everyone is good.", ClaimStage.SAFETY_TRIAGE.value) == "safe"
    assert detect_emergency_signal("Just a bent bumper, all clear.", ClaimStage.SAFETY_TRIAGE.value) == "neutral"
    assert detect_emergency_signal("Yes.", ClaimStage.SAFETY_TRIAGE.value) == "neutral"

    async def _run():
        db, settings = await _init_db(tmp_path)
        try:
            llm = ScriptedToolLLM(
                [
                    [TurnEvent(kind="text", text="I'm sorry to hear that. First, is anyone hurt or in immediate danger?")],
                    [TurnEvent(kind="tool_call", tool_name="confirm_caller_safe", tool_args={})],
                    [TurnEvent(kind="text", text="I'm glad everyone is okay. Please share your 4-digit verification PIN.")],
                    [TurnEvent(kind="text", text="Great, go ahead and say or punch in your 4-digit PIN.")],
                ]
            )
            orch = ClaimWorkflowOrchestrator(db=db, llm=llm, settings=settings)
            st = initial_call_state("CA-SAFE-SEMANTIC", "+15551110099")

            st = await orch.run_turn(st, "A new accident.")
            assert st["stage"] == ClaimStage.SAFETY_TRIAGE.value

            # Natural non-regex safe phrase handled via LLM confirm_caller_safe tool!
            st = await orch.run_turn(st, "Just a bent bumper on my side, nothing serious.")
            assert st["safety_status"] == "safe"
            assert st["stage"] == ClaimStage.IDENTITY_VERIFICATION.value
            assert "confirm_caller_safe" in st["tools_called"]

            # Follow-up bare "Yes." must NEVER trigger a false 911 escalation
            st = await orch.run_turn(st, "Yes.")
            assert st["safety_status"] == "safe"
            assert st["stage"] == ClaimStage.IDENTITY_VERIFICATION.value
            assert st["end_call"] is False
        finally:
            await db.dispose()

    asyncio.run(_run())


def test_gr02_wrong_otp_counts_only_once_per_turn_even_if_llm_retries(tmp_path: Path):
    """Ensure 1 wrong OTP burns ONLY 1 of 3 attempts even if LLM hallucinates a repeat verify_caller_code on round 2."""

    async def _run():
        db, settings = await _init_db(tmp_path)
        try:
            llm = ScriptedToolLLM(
                [
                    [TurnEvent(kind="text", text="Please share your verification code.")],
                    # Turn 2 round 0: caller gave 1 wrong code
                    [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "015628"})],
                    # Turn 2 round 1: misbehaving LLM tries to call verify_caller_code again in the SAME turn!
                    [TurnEvent(kind="tool_call", tool_name="verify_caller_code", tool_args={"code": "15628"})],
                ]
            )
            orch = ClaimWorkflowOrchestrator(db=db, llm=llm, settings=settings)
            st = initial_call_state("CA-OTP-1TRY", "+15551110088")

            st = await orch.run_turn(st, "Check my existing claim.")
            assert st["stage"] == ClaimStage.IDENTITY_VERIFICATION.value

            st = await orch.run_turn(st, "0 1 5 6 2 8")
            assert st["verification_attempts"] == 1
            assert st["is_verified"] is False
            assert st["stage"] == ClaimStage.IDENTITY_VERIFICATION.value
            assert st["end_call"] is False
            assert "2 tries left" in st["reply_text"]
        finally:
            await db.dispose()

    asyncio.run(_run())


def test_step_by_step_intake_prompt_exposes_only_one_field_at_a_time():
    """Verify INCIDENT_INTAKE prompt shows only the single next question and never dumps all missing fields."""
    from app.agent.graph import _stage_directive_for
    from app.agent.prompts import build_stage_system_prompt

    st = initial_call_state("CA-STEP-1", "+15551110099")
    st["is_verified"] = True
    st["safety_status"] = "safe"
    st["policy_number"] = "CC-DEMO-01"
    st["stage"] = ClaimStage.INCIDENT_INTAKE.value
    st["stage_directive"] = _stage_directive_for(st)

    prompt = build_stage_system_prompt(st)
    assert "next_question_to_ask: accident date" in prompt
    assert "missing_incident_fields:" not in prompt
    assert "Do NOT ask about time, location, or anything else yet." in prompt
    assert "today:" in prompt

    # Advance after date -> exposes ONLY approximate time
    st["incident_date"] = "2026-12-25"
    st["stage_directive"] = _stage_directive_for(st)
    prompt2 = build_stage_system_prompt(st)
    assert "next_question_to_ask: approximate time (or 'unknown')" in prompt2
    assert "Do NOT ask about location or what happened yet." in prompt2


def test_record_incident_details_infers_incident_type_and_returns_single_next_field(tmp_path: Path):
    """Ensure describing what happened auto-fills incident_type and tool output returns only next_field_to_ask."""

    async def _run():
        db, settings = await _init_db(tmp_path)
        try:
            reg = StageGatedToolRegistry(db=db, settings=settings)
            async with db.session() as sess:
                from app.services.policy_service import load_or_provision_caller_policy

                ctx = await load_or_provision_caller_policy(sess, "+15551110077")

            st = initial_call_state("CA-INFER-1", "+15551110077")
            st["is_verified"] = True
            st["safety_status"] = "safe"
            st["policy_id"] = ctx["policy_id"]
            st["selected_vehicle_id"] = ctx["vehicles"][0]["vehicle_id"]
            st["stage"] = ClaimStage.INCIDENT_INTAKE.value
            st["incident_date"] = "2026-12-25"
            st["incident_time"] = "3:00 PM"
            st["location"] = "Main Street"

            result, updates = await reg.execute(
                "record_incident_details",
                {"description": "Another car hit me from behind at a stop sign."},
                st,
            )
            assert result["ok"] is True
            assert updates["incident_type"] == "rear_end"
            assert result["next_field_to_ask"] == "whether another driver was involved"
            assert "missing_fields" not in result
        finally:
            await db.dispose()

    asyncio.run(_run())


def test_barge_in_cancellation_preserves_committed_stage_and_otp_state(tmp_path: Path):
    """If a caller barges in mid-TTS on Turn 1, stage/intent/otp_sent stay committed so Turn 2 verifies cleanly."""

    class _SlowMidStreamLLM:
        provider = "mock"
        model = "slow-mid-stream"

        def __init__(self) -> None:
            self.calls = 0

        async def stream_turn(
            self,
            messages: list[dict[str, str]],
            system_prompt: str,
            tools: list[ToolSpec] | None = None,
        ):
            self.calls += 1
            tool_names = [t.name for t in (tools or [])]
            if self.calls == 1:
                yield TurnEvent(kind="text", text="Thanks for letting me know. I just sent a code")
                await asyncio.sleep(5.0)
                yield TurnEvent(kind="text", text=" to your phone.")
                return
            if "verify_caller_code" in tool_names:
                yield TurnEvent(
                    kind="tool_call",
                    tool_name="verify_caller_code",
                    tool_args={"code": "2468"},
                )
            elif "get_claim_status" in tool_names:
                yield TurnEvent(kind="tool_call", tool_name="get_claim_status", tool_args={})
            else:
                yield TurnEvent(kind="text", text="Your claim is currently in review.")

        async def stream_reply(self, messages, system_prompt):
            yield "ok"

    async def _run():
        db, settings = await _init_db(tmp_path)
        try:
            llm = _SlowMidStreamLLM()
            orch = ClaimWorkflowOrchestrator(db=db, llm=llm, settings=settings)
            call_state = initial_call_state("CA-BARGE-1", "+15551110055")

            first_token_seen = asyncio.Event()

            async def _on_token(_chunk: str) -> None:
                first_token_seen.set()

            # Turn 1: "Existing claim." interrupted by a real task.cancel() mid-TTS stream!
            turn1_task = asyncio.create_task(
                orch.run_turn(
                    call_state,
                    "Existing claim.",
                    on_token=_on_token,
                    on_state_commit=call_state.update,
                )
            )
            await asyncio.wait_for(first_token_seen.wait(), timeout=2.0)
            turn1_task.cancel()
            try:
                await turn1_task
            except asyncio.CancelledError:
                pass

            # Stage and intent MUST NOT have rolled back to GREETING_AND_INTENT!
            assert call_state["intent"] == "claim_status"
            assert call_state["stage"] == ClaimStage.IDENTITY_VERIFICATION.value

            # Turn 2: Caller speaks verification code -> verify_caller_code IS bound and succeeds!
            call_state = await orch.run_turn(
                call_state,
                "The verification code is 2468.",
                on_state_commit=call_state.update,
            )
            assert call_state["is_verified"] is True
            assert "verify_caller_code" in call_state["tools_called"]
            assert "get_claim_status" in call_state["tools_called"]
        finally:
            await db.dispose()

    asyncio.run(_run())


def test_existing_claim_auto_otp_never_sends_duplicate_sms(tmp_path: Path):
    """Auto-OTP in _guardrail_router omits send_verification_otp from LLM tools and guards against duplicate sends."""
    from unittest.mock import AsyncMock
    from app.services.verification_service import SendOtpResult

    seen_tool_names: list[list[str]] = []

    class _RecordingLLM:
        provider = "mock"
        model = "record-tools"

        async def stream_turn(self, messages, system_prompt, tools=None):
            seen_tool_names.append([t.name for t in (tools or [])])
            yield TurnEvent(
                kind="text",
                text="I texted a six-digit verification code to your phone. Could you share it with me?",
            )

        async def stream_reply(self, messages, system_prompt):
            yield "ok"

    async def _run():
        from dataclasses import replace

        db, settings = await _init_db(tmp_path)
        settings_verify = replace(
            settings,
            twilio_account_sid="AC_FAKE",
            twilio_auth_token="TOKEN_FAKE",
            twilio_verify_service_sid="VA_FAKE",
        )
        try:
            orch = ClaimWorkflowOrchestrator(db=db, llm=_RecordingLLM(), settings=settings_verify)
            mock_send = AsyncMock(
                return_value=SendOtpResult(channel="sms", sent=True, note="Sent via Twilio Verify")
            )
            orch.registry.verifier.send_otp = mock_send  # type: ignore[method-assign]

            st = initial_call_state("CA-SINGLE-OTP", "+15551110099")
            # Before OTP is sent, IDENTITY_VERIFICATION includes send_verification_otp
            st_pre = dict(st, stage=ClaimStage.IDENTITY_VERIFICATION.value, otp_sent=False)
            assert "send_verification_otp" in {t.name for t in allowed_tools_for_state(st_pre)}  # type: ignore[arg-type]

            # Turn 1: "Existing." -> router sends OTP #1 once; LLM MUST NOT receive send_verification_otp
            st = await orch.run_turn(st, "Existing.")
            assert st["stage"] == ClaimStage.IDENTITY_VERIFICATION.value
            assert st["otp_sent"] is True
            assert mock_send.await_count == 1
            assert seen_tool_names and "send_verification_otp" not in seen_tool_names[0]
            assert "verify_caller_code" in seen_tool_names[0]

            # Defense-in-depth: direct call to _tool_send_verification_otp while otp_sent=True does NOT re-send
            res, _upd = await orch.registry._tool_send_verification_otp(
                {}, st, call_sid="CA-SINGLE-OTP", caller_phone="+15551110099"
            )
            assert res["already_sent"] is True
            assert mock_send.await_count == 1
        finally:
            await db.dispose()

    asyncio.run(_run())




