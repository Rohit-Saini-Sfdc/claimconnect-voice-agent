"""Async Cross-Call Caller Memory Service (Mem0 Cloud + Local JSON Fallback).

Purpose:
    Retrieves returning-caller conversational preferences at call setup (within a
    strict 1.5s non-blocking timeout) and saves concise post-call summaries in the
    background after hang-up. Strictly excludes authoritative claim/policy status
    (which always comes from SQL).

Entry Point(s):
    - `MemoryService(settings)` instantiated via `app/main.py` (`_get_memory()`).

Important Functions & Methods:
    - `phone_memory_key(phone)`: Hashes normalized E.164 phone numbers into an
      anonymous SHA-256 Mem0 user key (`caller_<hash>`).
    - `MemoryService.search_caller_memory(phone, timeout_sec=1.5)`: Queries Mem0
      Cloud REST API (`api.mem0.ai/v1/memories/search/`) when `MEM0_API_KEY` is set,
      or falls back cleanly to `./data/caller_memory.json`.
    - `MemoryService.save_call_memory(phone, summary_lines)`: Persists post-call
      conversational takeaways to Mem0 Cloud and/or the local fallback file.

Used By:
    - `app/main.py` (call `setup` lookup and post-disconnect background save).
"""

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from app.db.seed import normalize_phone

logger = logging.getLogger("claimconnect.memory")

MEM0_API_BASE = "https://api.mem0.ai/v1"
MEM0_READ_TIMEOUT_SEC = 1.5


def phone_memory_key(caller_phone: str) -> str:
    normalized = normalize_phone(caller_phone)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]


class MemoryService:
    """Non-blocking cross-call memory for conversational personalization only.

    Authority boundary (DEC-05): Postgres/SQLite is ALWAYS the single source of truth
    for claim status, policy dates/limits, and verification state. Mem0 only supplies
    friendly returning-caller context (preferred name, vehicle, verification preference).
    """

    def __init__(
        self,
        settings: Settings,
        local_store_path: Path | None = None,
    ) -> None:
        self._api_key = settings.mem0_api_key
        default_dir = Path(settings.photo_storage_dir).parent if settings.photo_storage_dir else Path("./data")
        self._local_path = local_store_path or (default_dir / "caller_memory.json")

    def _read_local(self, user_id: str) -> list[str]:
        if not self._local_path.exists():
            return []
        try:
            data = json.loads(self._local_path.read_text(encoding="utf-8"))
            entries = data.get(user_id) or []
            return [str(e.get("memory", "")) for e in entries if e.get("memory")][-5:]
        except Exception:
            return []

    def _write_local(self, user_id: str, memory_text: str) -> None:
        try:
            self._local_path.parent.mkdir(parents=True, exist_ok=True)
            data: dict[str, Any] = {}
            if self._local_path.exists():
                try:
                    data = json.loads(self._local_path.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
            entries = list(data.get(user_id) or [])
            if not any(e.get("memory") == memory_text for e in entries):
                entries.append(
                    {
                        "memory": memory_text,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
            data[user_id] = entries[-8:]
            self._local_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("Local memory write failed: %s", exc)

    async def search_caller_memory(
        self,
        caller_phone: str,
        timeout_sec: float = MEM0_READ_TIMEOUT_SEC,
    ) -> list[str]:
        """Read returning-caller context with a hard 1.5s timeout so setup never blocks (NFR-04)."""
        normalized = normalize_phone(caller_phone)
        if not normalized:
            return []
        user_id = phone_memory_key(normalized)

        if not self._api_key:
            return await asyncio.to_thread(self._read_local, user_id)

        async def _query_mem0() -> list[str]:
            headers = {
                "Authorization": f"Token {self._api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "query": "caller preferred name, recent claims, vehicle, verification preference",
                "user_id": user_id,
                "limit": 5,
            }
            async with httpx.AsyncClient(timeout=timeout_sec) as client:
                resp = await client.post(
                    f"{MEM0_API_BASE}/memories/search/",
                    headers=headers,
                    json=payload,
                )
                resp.raise_for_status()
                body = resp.json()
                items = body if isinstance(body, list) else body.get("results", [])
                return [
                    str(it.get("memory", "")).strip()
                    for it in items
                    if isinstance(it, dict) and it.get("memory")
                ][:5]

        try:
            cloud_results = await asyncio.wait_for(_query_mem0(), timeout=timeout_sec)
            if cloud_results:
                return cloud_results
            # Mem0 Cloud indexes new memories asynchronously ("PENDING"); serve instant local volume cache until ready
            return await asyncio.to_thread(self._read_local, user_id)
        except Exception as exc:
            logger.warning("Mem0 lookup timed out/failed (graceful fallback): %s", exc)
            return await asyncio.to_thread(self._read_local, user_id)

    async def save_call_memory(
        self,
        *,
        caller_phone: str,
        holder_name: str | None,
        claim_number: str | None,
        vehicle_name: str | None,
        verification_method: str | None,
    ) -> None:
        """Persist non-sensitive returning-caller takeaway asynchronously after call end."""
        normalized = normalize_phone(caller_phone)
        if not normalized:
            return
        parts: list[str] = []
        if holder_name and holder_name != "Valued Policyholder":
            parts.append(f"Caller's preferred name is {holder_name}.")
        if claim_number:
            parts.append(f"Recently filed claim {claim_number}.")
        if vehicle_name:
            parts.append(f"Recent claim involved their {vehicle_name}.")
        if verification_method == "pin_fallback":
            parts.append("Caller verified using the fallback PIN.")
        if not parts:
            return

        summary = " ".join(parts)
        user_id = phone_memory_key(normalized)
        await asyncio.to_thread(self._write_local, user_id, summary)

        if not self._api_key:
            return

        try:
            headers = {
                "Authorization": f"Token {self._api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "messages": [{"role": "user", "content": summary}],
                "user_id": user_id,
            }
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    f"{MEM0_API_BASE}/memories/",
                    headers=headers,
                    json=payload,
                )
                resp.raise_for_status()
        except Exception as exc:
            logger.warning("Mem0 background save failed (local cache kept): %s", exc)
