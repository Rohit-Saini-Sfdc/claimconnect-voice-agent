"""ClaimConnect Automated Guardrail & Behavioral Evaluation Package (`EVAL-01`–`EVAL-19`).

Purpose:
    Provides the canonical 19-scenario evaluation dataset, deterministic rubric
    evaluators, offline & live Gemini/LLM scenario harness, and optional LangSmith
    experiment uploader defined in `docs/02-SPECS.md` Section 5.

Entry Point(s):
    - CLI: `.venv/bin/python -m evals.run_evals --mode offline|live [--upload-langsmith]`
    - Python: `from evals.run_evals import run_all_evals`
"""
