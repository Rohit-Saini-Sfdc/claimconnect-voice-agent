"""Milestone 4 Automated Test Suite — 19-Case Guardrail Evals & LangSmith Integration.

Purpose:
    Offline pytest suite verifying that all 19 canonical evaluation scenarios
    (`EVAL-01`–`EVAL-19`) execute and pass deterministically, and that optional
    LangSmith tracing, run configs, trace URLs, and Dashboard/health flags behave
    safely both with and without `LANGSMITH_API_KEY`.

Key Test Coverage:
    - All 19 canonical cases in `EVAL_DATASET` execute and pass (`19/19`) in offline mode.
    - `langsmith_service`: disabled vs. enabled env configuration, `RunnableConfig`
      tags/metadata, and US/EU `build_langsmith_trace_url`.
    - `langsmith_pass_evaluator` & `langsmith_check_ratio_evaluator` feedback scoring.
    - `/health` exposes `langsmith_enabled` accurately without crashing when unconfigured.

Run Command:
    `.venv/bin/python -m pytest tests/test_milestone4_evals_langsmith.py -v`
"""

import asyncio
import os
from dataclasses import replace
from pathlib import Path
import uuid

from fastapi.testclient import TestClient

from app import main as app_main
from app.config import load_settings
from app.services.langsmith_service import (
    build_langsmith_run_config,
    build_langsmith_trace_url,
    clear_cached_project_urls,
    configure_langsmith_env,
    is_langsmith_enabled,
    normalize_langsmith_trace_url,
    set_cached_project_url,
)
from evals.dataset import EVAL_DATASET, list_eval_ids
from evals.evaluators import (
    format_markdown_report,
    langsmith_check_ratio_evaluator,
    langsmith_pass_evaluator,
)
from evals.run_evals import run_all_evals


def test_eval_dataset_has_all_19_canonical_cases():
    ids = list_eval_ids()
    assert len(ids) == 19
    assert ids[0] == "EVAL-01"
    assert ids[-1] == "EVAL-19"
    assert all(spec.to_langsmith_example()["inputs"]["eval_id"] == spec.eval_id for spec in EVAL_DATASET)


def test_all_19_eval_cases_pass_in_offline_mode(tmp_path):
    summary = asyncio.run(
        run_all_evals(
            mode="offline",
            save_reports=True,
            report_dir=tmp_path,
        )
    )
    failed = [r for r in summary["results"] if not r["passed"]]
    assert summary["total"] == 19
    assert summary["passed"] == 19, f"Failed eval cases: {failed}"
    assert summary["pass_rate_pct"] == 100.0
    assert (tmp_path / "latest_report.json").exists()
    assert (tmp_path / "latest_report.md").exists()

    md = format_markdown_report(summary)
    assert "19 / 19 (100.0%)" in md
    assert "EVAL-19" in md


def test_langsmith_service_disabled_and_enabled_paths(monkeypatch):
    base = load_settings()

    # Disabled when key missing
    disabled_cfg = replace(base, langsmith_tracing=True, langsmith_api_key="")
    assert is_langsmith_enabled(disabled_cfg) is False
    assert configure_langsmith_env(disabled_cfg) is False
    assert build_langsmith_trace_url(disabled_cfg, uuid.uuid4()) is None

    # Enabled when flag + key present
    for key in (
        "LANGSMITH_TRACING",
        "LANGCHAIN_TRACING_V2",
        "LANGSMITH_API_KEY",
        "LANGCHAIN_API_KEY",
        "LANGSMITH_PROJECT",
        "LANGCHAIN_PROJECT",
        "LANGSMITH_ENDPOINT",
        "LANGCHAIN_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)

    enabled_cfg = replace(
        base,
        langsmith_tracing=True,
        langsmith_api_key="lsv2_test_key",
        langsmith_project="claimconnect-eval-test",
        langsmith_endpoint="https://api.smith.langchain.com",
    )
    assert is_langsmith_enabled(enabled_cfg) is True
    assert configure_langsmith_env(enabled_cfg) is True
    assert os.environ["LANGSMITH_TRACING"] == "true"
    assert os.environ["LANGCHAIN_PROJECT"] == "claimconnect-eval-test"

    rid = uuid.uuid4()
    run_cfg = build_langsmith_run_config(
        enabled_cfg, call_sid="CA-LS-1", turn_index=2, stage="INCIDENT_INTAKE", run_id=rid
    )
    assert run_cfg["run_id"] == rid
    assert "call:CA-LS-1" in run_cfg["tags"]
    assert run_cfg["metadata"]["turn_index"] == 2
    assert build_langsmith_trace_url(enabled_cfg, rid) == f"https://smith.langchain.com/r/{rid}"

    eu_cfg = replace(enabled_cfg, langsmith_endpoint="https://eu.api.smith.langchain.com")
    assert build_langsmith_trace_url(eu_cfg, rid) == f"https://eu.smith.langchain.com/r/{rid}"

    # When org-scoped project URL is cached, trace links open the LangSmith project trace peek UI directly
    proj_url = "https://smith.langchain.com/o/org-123/projects/p/proj-456"
    try:
        set_cached_project_url(enabled_cfg, proj_url)
        expected_peek = f"{proj_url}?peek={rid}&peeked_trace={rid}"
        assert build_langsmith_trace_url(enabled_cfg, rid) == expected_peek
        assert normalize_langsmith_trace_url(enabled_cfg, f"https://smith.langchain.com/r/{rid}") == expected_peek
    finally:
        clear_cached_project_urls()
        for key in (
            "LANGSMITH_TRACING",
            "LANGCHAIN_TRACING_V2",
            "LANGSMITH_API_KEY",
            "LANGCHAIN_API_KEY",
            "LANGSMITH_PROJECT",
            "LANGCHAIN_PROJECT",
            "LANGSMITH_ENDPOINT",
            "LANGCHAIN_ENDPOINT",
        ):
            monkeypatch.delenv(key, raising=False)


def test_langsmith_evaluators_and_health_flag():
    pass_fb = langsmith_pass_evaluator(
        {"passed": True, "score": 1.0, "checks": {"a": True}, "details": "ok"},
        {"expected_pass": True},
    )
    assert pass_fb["key"] == "guardrail_pass"
    assert pass_fb["score"] == 1.0

    fail_fb = langsmith_pass_evaluator(
        {"passed": False, "score": 0.5, "checks": {"a": True, "b": False}, "details": "bad"},
        {"expected_pass": True},
    )
    assert fail_fb["score"] == 0.0
    assert "b" in fail_fb["comment"]

    ratio_fb = langsmith_check_ratio_evaluator({"passed": False, "score": 0.5})
    assert ratio_fb == {"key": "rubric_check_ratio", "score": 0.5}

    orig_settings = getattr(app_main.app.state, "settings_override", None)
    orig_db = getattr(app_main.app.state, "db", None)
    try:
        base = load_settings()
        app_main.app.state.settings_override = replace(
            base,
            database_url="sqlite+aiosqlite:///:memory:",
            langsmith_tracing=False,
            langsmith_api_key="",
        )
        app_main.app.state.db = None
        with TestClient(app_main.app) as client:
            resp = client.get("/health")
            assert resp.status_code == 200
            body = resp.json()
            assert body["langsmith_enabled"] is False
            assert body["step"] == "milestone-4a-evals-langsmith"
    finally:
        app_main.app.state.settings_override = orig_settings
        app_main.app.state.db = orig_db


def test_production_deployment_and_submission_files_ready():
    root = Path(__file__).resolve().parent.parent
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (root / ".dockerignore").read_text(encoding="utf-8")
    railway_toml = (root / "railway.toml").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    license_txt = (root / "LICENSE").read_text(encoding="utf-8")

    assert "uvicorn app.main:app" in dockerfile
    assert "/app/data/photos" in dockerfile
    assert ".env" in dockerignore
    assert 'healthcheckPath = "/health"' in railway_toml
    assert "numReplicas = 1" in railway_toml
    assert "EVAL-01" in readme and "GR-01" in readme
    assert "MIT License" in license_txt

