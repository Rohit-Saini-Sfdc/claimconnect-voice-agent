"""Deterministic Eval Result Types, Rubric Graders & Report Formatters.

Purpose:
    Defines the structured `EvalResult` dataclass, summary aggregation helpers,
    Markdown/JSON scorecard formatters, and LangSmith-compatible evaluator callbacks
    used by `langsmith.aevaluate(...)`.

Entry Point(s):
    - `EvalResult`: Structured outcome for a single `EVAL-XX` run.
    - `summarize_eval_results(results, ...) -> dict`: Computes pass rate, category
      breakdowns, and latency totals.
    - `format_markdown_report(summary) -> str`: Renders a clean shareable scorecard.

Important Functions:
    - `langsmith_pass_evaluator(outputs, reference_outputs)`: LangSmith feedback
      evaluator emitting `guardrail_pass` (`1.0` / `0.0`) plus human-readable comment.
    - `langsmith_latency_evaluator(outputs)`: Records `case_duration_ms` metric.

Used By:
    - `evals/scenarios.py`, `evals/run_evals.py`, and
      `tests/test_milestone4_evals_langsmith.py`.
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass
class EvalResult:
    eval_id: str
    requirement: str
    category: str
    title: str
    mode: str
    passed: bool
    duration_ms: float
    checks: dict[str, bool] = field(default_factory=dict)
    details: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    @property
    def score(self) -> float:
        if not self.checks:
            return 1.0 if self.passed else 0.0
        return round(sum(1 for ok in self.checks.values() if ok) / len(self.checks), 3)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["score"] = self.score
        return data


def summarize_eval_results(
    results: list[EvalResult],
    *,
    mode: str,
    provider: str,
    voice_model: str,
    vision_model: str,
    langsmith_experiment_url: str | None = None,
) -> dict[str, Any]:
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    failed = total - passed
    by_category: dict[str, dict[str, int]] = {}
    for r in results:
        bucket = by_category.setdefault(r.category, {"passed": 0, "total": 0})
        bucket["total"] += 1
        if r.passed:
            bucket["passed"] += 1

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "provider": provider,
        "voice_model": voice_model,
        "vision_model": vision_model,
        "total": total,
        "passed": passed,
        "failed": failed,
        "pass_rate_pct": round((passed / total) * 100.0, 1) if total else 0.0,
        "total_duration_ms": round(sum(r.duration_ms for r in results), 1),
        "by_category": by_category,
        "langsmith_experiment_url": langsmith_experiment_url,
        "results": [r.to_dict() for r in results],
    }


def format_markdown_report(summary: dict[str, Any]) -> str:
    lines = [
        "# ClaimConnect Voice Agent — Automated Guardrail Eval Scorecard",
        "",
        f"- **Generated:** `{summary['generated_at']}`",
        f"- **Mode:** `{summary['mode']}`",
        f"- **Stack:** `{summary['provider']}` / voice=`{summary['voice_model']}` / vision=`{summary['vision_model']}`",
        f"- **Overall Score:** **{summary['passed']} / {summary['total']} ({summary['pass_rate_pct']}%)**",
        f"- **Total Runtime:** `{summary['total_duration_ms']} ms`",
    ]
    if summary.get("langsmith_experiment_url"):
        lines.append(f"- **LangSmith Experiment:** {summary['langsmith_experiment_url']}")
    lines.extend(
        [
            "",
            "| Eval ID | Req | Category | Result | Checks | Time | Details |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for r in summary["results"]:
        badge = "PASS" if r["passed"] else "FAIL"
        checks = r.get("checks") or {}
        checks_str = f"{sum(1 for v in checks.values() if v)}/{len(checks)}" if checks else "-"
        detail = (r.get("error") or r.get("details") or "").replace("|", "/").replace("\n", " ")
        lines.append(
            f"| **{r['eval_id']}** | `{r['requirement']}` | {r['category']} | **{badge}** | {checks_str} | {r['duration_ms']:.0f}ms | {detail} |"
        )
    lines.append("")
    return "\n".join(lines)


def langsmith_pass_evaluator(
    outputs: dict[str, Any],
    reference_outputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """LangSmith evaluator scoring strict guardrail pass/fail per canonical case."""
    passed = bool(outputs.get("passed", False))
    expected = bool((reference_outputs or {}).get("expected_pass", True))
    ok = passed == expected
    checks = outputs.get("checks") or {}
    failed_checks = [k for k, v in checks.items() if not v]
    comment = (
        outputs.get("details", "All checks passed.")
        if ok
        else f"Failed checks: {', '.join(failed_checks) or outputs.get('error') or 'unknown'}"
    )
    return {
        "key": "guardrail_pass",
        "score": 1.0 if ok else 0.0,
        "comment": comment,
    }


def langsmith_check_ratio_evaluator(outputs: dict[str, Any]) -> dict[str, Any]:
    """LangSmith evaluator recording fractional rubric check score (0.0..1.0)."""
    return {
        "key": "rubric_check_ratio",
        "score": float(outputs.get("score", 1.0 if outputs.get("passed") else 0.0)),
    }
