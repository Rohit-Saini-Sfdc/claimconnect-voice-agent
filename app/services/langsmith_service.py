"""Optional LangSmith Tracing Environment, Run Config & Trace URL Helpers.

Purpose:
    Integrates LangGraph runs cleanly with LangSmith (`smith.langchain.com`) when
    `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` are configured, while staying
    100% zero-overhead and non-blocking when no LangSmith key is set.

Entry Point(s):
    - `configure_langsmith_env(settings) -> bool`: Syncs `Settings` into standard
      `LANGSMITH_*` / `LANGCHAIN_*` environment variables on app startup.
    - `build_langsmith_run_config(...) -> dict`: Creates LangGraph `RunnableConfig`
      with deterministic `run_id`, tags, and call/stage/model metadata.
    - `build_langsmith_trace_url(settings, run_id) -> str | None`: Produces a
      clickable trace URL for the Live Adjuster Dashboard (`DR-07`).

Important Functions:
    - `is_langsmith_enabled(settings)`: True only when tracing flag AND API key exist.
    - `configure_langsmith_env(settings)`: Enables or explicitly leaves tracing quiet.
    - `build_langsmith_run_config(...)`: Attaches `call_sid`, `stage`, `provider`,
      `model`, and `turn_index` to every LangGraph turn trace.
    - `build_langsmith_trace_url(settings, run_id)`: Returns `https://smith.langchain.com/r/<run_id>`
      when enabled, or `None` when running locally without LangSmith.

Used By:
    - `app/main.py` (lifespan & `/ws` telemetry), `app/agent/graph.py` (`run_turn`),
      and `evals/run_evals.py`.
"""

import os
from typing import Any
import uuid

from app.config import Settings


def is_langsmith_enabled(settings: Settings) -> bool:
    """Return True only when LangSmith tracing is explicitly enabled AND an API key is present."""
    return bool(settings.langsmith_tracing and settings.langsmith_api_key)


def configure_langsmith_env(settings: Settings) -> bool:
    """Propagate Settings into LangSmith / LangChain tracing env vars when enabled."""
    if not is_langsmith_enabled(settings):
        return False

    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGCHAIN_TRACING_V2"] = "true"
    os.environ["LANGSMITH_API_KEY"] = settings.langsmith_api_key
    os.environ["LANGCHAIN_API_KEY"] = settings.langsmith_api_key
    os.environ["LANGSMITH_PROJECT"] = settings.langsmith_project
    os.environ["LANGCHAIN_PROJECT"] = settings.langsmith_project
    if settings.langsmith_endpoint:
        os.environ["LANGSMITH_ENDPOINT"] = settings.langsmith_endpoint
        os.environ["LANGCHAIN_ENDPOINT"] = settings.langsmith_endpoint
    return True


def build_langsmith_run_config(
    settings: Settings,
    *,
    call_sid: str,
    turn_index: int,
    stage: str,
    run_id: uuid.UUID,
) -> dict[str, Any]:
    """Build LangGraph RunnableConfig with tags, metadata, and a known trace run_id."""
    return {
        "run_id": run_id,
        "run_name": "claimconnect_voice_turn",
        "tags": [
            f"call:{call_sid}",
            f"stage:{stage}",
            f"provider:{settings.llm_provider}",
            f"model:{settings.voice_model}",
        ],
        "metadata": {
            "call_sid": call_sid,
            "turn_index": turn_index,
            "stage": stage,
            "provider": settings.llm_provider,
            "model": settings.voice_model,
            "project": settings.langsmith_project,
        },
    }


def build_langsmith_trace_url(settings: Settings, run_id: uuid.UUID) -> str | None:
    """Build a direct LangSmith trace redirect URL when tracing is active."""
    if not is_langsmith_enabled(settings):
        return None
    endpoint = (settings.langsmith_endpoint or "").lower()
    host = "https://eu.smith.langchain.com" if "eu.api.smith" in endpoint else "https://smith.langchain.com"
    return f"{host}/r/{run_id}"
