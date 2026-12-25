"""CLI & Programmatic Runner for the 19-Case Guardrail Eval Suite + LangSmith Upload.

Purpose:
    Executes all 19 canonical eval cases (`EVAL-01`–`EVAL-19`) locally in either
    `offline` (deterministic CI) or `live` (real Gemini / OpenAI / Anthropic) mode,
    writes JSON & Markdown scorecards (`evals/latest_report.json` & `.md`), and
    optionally syncs the dataset and experiment results to LangSmith.

Entry Point(s):
    - CLI:
      `.venv/bin/python -m evals.run_evals --mode offline`
      `.venv/bin/python -m evals.run_evals --mode live [--upload-langsmith]`
      `.venv/bin/python -m evals.run_evals --mode live --case EVAL-05`
    - Python: `await run_all_evals(mode="offline", case_ids=None, upload_langsmith=False)`

Important Functions:
    - `run_all_evals(...)`: Runs selected or all 19 evals, saves local reports, and
      optionally runs `upload_to_langsmith(...)`.
    - `upload_to_langsmith(...)`: Creates/syncs LangSmith dataset
      `claimconnect-guardrail-evals-v1` and runs `langsmith.aevaluate(...)` with
      `langsmith_pass_evaluator` and `langsmith_check_ratio_evaluator`.

Used By:
    - Local developer QA, hackathon scorecard generation, and
      `tests/test_milestone4_evals_langsmith.py`.
"""

import argparse
import asyncio
import json
from pathlib import Path
import sys
from typing import Any

from app.config import Settings, load_settings
from app.services.langsmith_service import configure_langsmith_env
from evals.dataset import EVAL_DATASET, list_eval_ids
from evals.evaluators import (
    EvalResult,
    format_markdown_report,
    langsmith_check_ratio_evaluator,
    langsmith_pass_evaluator,
    summarize_eval_results,
)
from evals.scenarios import run_eval_case

DEFAULT_DATASET_NAME = "claimconnect-guardrail-evals-v1"
DEFAULT_REPORT_DIR = Path(__file__).resolve().parent


async def upload_to_langsmith(
    results: list[EvalResult],
    *,
    mode: str,
    settings: Settings,
    dataset_name: str = DEFAULT_DATASET_NAME,
) -> str | None:
    """Sync canonical dataset and publish scored experiment to LangSmith (requires LANGSMITH_API_KEY)."""
    if not settings.langsmith_api_key:
        print("[LangSmith] LANGSMITH_API_KEY not set — skipping cloud upload (local reports saved).")
        return None

    configure_langsmith_env(settings)
    from langsmith import Client, aevaluate

    client = Client(
        api_key=settings.langsmith_api_key,
        api_url=settings.langsmith_endpoint or "https://api.smith.langchain.com",
    )

    if client.has_dataset(dataset_name=dataset_name):
        dataset = client.read_dataset(dataset_name=dataset_name)
    else:
        dataset = client.create_dataset(
            dataset_name=dataset_name,
            description="ClaimConnect Voice Agent 19 canonical guardrail & workflow evals (EVAL-01..EVAL-19).",
        )

    existing_examples = list(client.list_examples(dataset_id=dataset.id))
    existing_ids = {
        (ex.inputs or {}).get("eval_id")
        for ex in existing_examples
        if isinstance(ex.inputs, dict)
    }
    missing_examples = [
        spec.to_langsmith_example()
        for spec in EVAL_DATASET
        if spec.eval_id not in existing_ids
    ]
    if missing_examples:
        client.create_examples(dataset_id=dataset.id, examples=missing_examples)

    result_map = {r.eval_id: r.to_dict() for r in results}

    async def _target(inputs: dict[str, Any]) -> dict[str, Any]:
        eid = str(inputs.get("eval_id", ""))
        if eid in result_map:
            return result_map[eid]
        fresh = await run_eval_case(eid, mode=mode, base_settings=settings)
        return fresh.to_dict()

    exp_prefix = f"claimconnect-{mode}-{settings.llm_provider}-{settings.voice_model}"
    exp_results = await aevaluate(
        _target,
        data=dataset_name,
        evaluators=[langsmith_pass_evaluator, langsmith_check_ratio_evaluator],
        experiment_prefix=exp_prefix,
        metadata={
            "mode": mode,
            "provider": settings.llm_provider,
            "voice_model": settings.voice_model,
            "vision_model": settings.vision_model,
        },
        client=client,
        max_concurrency=4,
    )
    experiment_name = getattr(exp_results, "experiment_name", exp_prefix)
    print(f"[LangSmith] Published experiment '{experiment_name}' to dataset '{dataset_name}'.")
    return f"https://smith.langchain.com/datasets?search={dataset_name}"


async def run_all_evals(
    *,
    mode: str = "offline",
    case_ids: list[str] | None = None,
    upload_langsmith: bool = False,
    save_reports: bool = True,
    report_dir: Path = DEFAULT_REPORT_DIR,
    base_settings: Settings | None = None,
) -> dict[str, Any]:
    """Run requested eval cases, optionally upload to LangSmith, and persist JSON/Markdown reports."""
    settings = base_settings or load_settings()
    selected = [c.strip().upper() for c in (case_ids or list_eval_ids())]

    results: list[EvalResult] = []
    for eid in selected:
        res = await run_eval_case(eid, mode=mode, base_settings=settings)
        results.append(res)
        status = "PASS" if res.passed else "FAIL"
        print(f"  [{status}] {res.eval_id} ({res.requirement}) - {res.title} ({res.duration_ms:.0f}ms)")
        if not res.passed:
            print(f"         -> {res.error or res.details}")

    ls_url: str | None = None
    if upload_langsmith:
        ls_url = await upload_to_langsmith(results, mode=mode, settings=settings)

    summary = summarize_eval_results(
        results,
        mode=mode,
        provider=settings.llm_provider if mode == "live" else "offline-eval",
        voice_model=settings.voice_model if mode == "live" else "deterministic-eval-v1",
        vision_model=settings.vision_model if mode == "live" else "fake-eval-vision",
        langsmith_experiment_url=ls_url,
    )

    if save_reports:
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "latest_report.json").write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8"
        )
        (report_dir / "latest_report.md").write_text(
            format_markdown_report(summary), encoding="utf-8"
        )

    print(
        f"\nEval Summary ({mode}): {summary['passed']}/{summary['total']} passed "
        f"({summary['pass_rate_pct']}%) in {summary['total_duration_ms']:.0f}ms"
    )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ClaimConnect 19-case guardrail & behavioral evals.")
    parser.add_argument(
        "--mode",
        choices=("offline", "live"),
        default="offline",
        help="offline = deterministic $0 CI mode; live = real Gemini/OpenAI/Anthropic API calls.",
    )
    parser.add_argument(
        "--case",
        action="append",
        dest="cases",
        help="Run specific eval ID(s), e.g. --case EVAL-01 --case EVAL-05 (default: all 19).",
    )
    parser.add_argument(
        "--upload-langsmith",
        action="store_true",
        help="Sync dataset & publish experiment results to LangSmith (requires LANGSMITH_API_KEY).",
    )
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="Do not write latest_report.json / latest_report.md.",
    )
    args = parser.parse_args()

    summary = asyncio.run(
        run_all_evals(
            mode=args.mode,
            case_ids=args.cases,
            upload_langsmith=args.upload_langsmith,
            save_reports=not args.no_save,
        )
    )
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
