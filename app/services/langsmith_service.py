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

import logging
import os
import re
from typing import Any
import uuid

import httpx

from app.config import Settings

logger = logging.getLogger("claimconnect.langsmith")

_PROJECT_URL_CACHE: dict[tuple[str, str], str] = {}
_LEGACY_RUN_URL_RE = re.compile(
    r"^https?://(?:eu\.)?smith\.langchain\.com/(?:o/[^/]+/)?r/([0-9a-fA-F-]{36})/?$"
)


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


def _cache_key(settings: Settings) -> tuple[str, str]:
    return (
        (settings.langsmith_endpoint or "https://api.smith.langchain.com").rstrip("/"),
        (settings.langsmith_project or "default").strip(),
    )


def get_cached_project_url(settings: Settings) -> str | None:
    """Return cached LangSmith workspace project URL (or explicit env override)."""
    override = os.getenv("LANGSMITH_PROJECT_URL", "").strip().rstrip("/")
    if override:
        return override
    return _PROJECT_URL_CACHE.get(_cache_key(settings))


def set_cached_project_url(settings: Settings, project_url: str) -> None:
    cleaned = (project_url or "").strip().rstrip("/")
    if cleaned:
        _PROJECT_URL_CACHE[_cache_key(settings)] = cleaned


def clear_cached_project_urls() -> None:
    _PROJECT_URL_CACHE.clear()


async def warm_langsmith_project_url(settings: Settings) -> str | None:
    """Resolve and cache the org-scoped LangSmith project URL using pure async httpx."""
    if not is_langsmith_enabled(settings):
        return None
    existing = get_cached_project_url(settings)
    if existing:
        return existing

    api_base = (settings.langsmith_endpoint or "https://api.smith.langchain.com").rstrip("/")
    if not api_base.endswith("/api/v1"):
        sessions_url = f"{api_base}/api/v1/sessions"
    else:
        sessions_url = f"{api_base}/sessions"

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(
                sessions_url,
                params={"name": settings.langsmith_project},
                headers={"x-api-key": settings.langsmith_api_key},
            )
            if resp.status_code != 200:
                return None
            items = resp.json()
            if not isinstance(items, list) or not items:
                return None
            proj = items[0]
            tenant_id = proj.get("tenant_id")
            proj_id = proj.get("id")
            if tenant_id and proj_id:
                host = (
                    "https://eu.smith.langchain.com"
                    if "eu.api.smith" in api_base.lower()
                    else "https://smith.langchain.com"
                )
                url = f"{host}/o/{tenant_id}/projects/p/{proj_id}"
                set_cached_project_url(settings, url)
                logger.info("Cached LangSmith project URL for trace links.")
                return url
    except Exception as exc:
        logger.warning("Could not resolve LangSmith project URL (using fallback): %s", exc)
    return None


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


def build_langsmith_trace_url(settings: Settings, run_id: uuid.UUID | str) -> str | None:
    """Build an authenticated LangSmith project trace peek URL when tracing is active."""
    if not is_langsmith_enabled(settings):
        return None
    project_url = get_cached_project_url(settings)
    if project_url:
        return f"{project_url}?peek={run_id}&peeked_trace={run_id}"
    endpoint = (settings.langsmith_endpoint or "").lower()
    host = "https://eu.smith.langchain.com" if "eu.api.smith" in endpoint else "https://smith.langchain.com"
    return f"{host}/r/{run_id}"


def normalize_langsmith_trace_url(settings: Settings, stored_url: str | None) -> str | None:
    """Upgrade any previously stored legacy `/r/<run_id>` URL to the org-scoped project trace URL."""
    if not stored_url:
        return stored_url
    project_url = get_cached_project_url(settings)
    if not project_url:
        return stored_url
    match = _LEGACY_RUN_URL_RE.match(stored_url.strip())
    if not match:
        return stored_url
    run_id = match.group(1)
    return f"{project_url}?peek={run_id}&peeked_trace={run_id}"
