"""Tenant-Isolated Policy Wording RAG Service (`GR-05`).

Purpose:
    Answers unstructured policy wording questions (exclusions, rental rules, glass
    coverage, hit-and-run clauses) using semantic search over `PolicyDocChunk` rows,
    strictly filtered to the verified caller's `policy_id` (plus shared clauses) and
    guarded by a cosine similarity floor (`>= 0.72` or `NO_MATCHING_CLAUSE`).

Entry Point(s):
    - `PolicyRAGService(settings).search_policy_wording(session, policy_id, query)`:
      Returns grounded matching clauses or `NO_MATCHING_CLAUSE` so Sarah never invents
      policy terms.

Important Classes & Functions:
    - `PolicyRAGService._embed_batch()`: Batch-embeds the query and any uncached
      chunks in a single `gemini-embedding-001` API call and caches vectors in DB.
    - `_cosine_similarity()`: Exact vector similarity scoring between query and chunks.
    - `_tokenize_keywords()` / `_lexical_similarity()`: Deterministic offline fallback
      when running unit tests without a live Gemini API key.

Used By:
    - `app/agent/tool_registry.py` (`_tool_search_policy_wording`).
"""

import json
import logging
import math
import re
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PolicyDocChunk

logger = logging.getLogger("claimconnect.rag")

EMBEDDING_SIMILARITY_THRESHOLD = 0.72
LEXICAL_SIMILARITY_THRESHOLD = 0.25

STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "have",
        "how",
        "i",
        "if",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "policy",
        "tell",
        "that",
        "the",
        "this",
        "to",
        "what",
        "when",
        "will",
        "with",
        "you",
        "your",
    }
)


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _tokenize_keywords(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {w for w in words if len(w) > 2 and w not in STOP_WORDS}


def _lexical_similarity(query: str, text: str) -> float:
    q_tokens = _tokenize_keywords(query)
    t_tokens = _tokenize_keywords(text)
    if not q_tokens or not t_tokens:
        return 0.0
    overlap = len(q_tokens & t_tokens)
    # Coverage-weighted score: strong when key query terms appear in the clause
    return overlap / math.sqrt(len(q_tokens) * min(len(t_tokens), len(q_tokens) * 3))


class PolicyRAGService:
    """Retrieves unstructured policy clauses via Gemini embeddings + cosine similarity (GR-05)."""

    def __init__(
        self,
        gemini_api_key: str = "",
        embedding_model: str = "gemini-embedding-001",
        enable_remote_embeddings: bool = True,
    ) -> None:
        self._api_key = gemini_api_key
        self._embedding_model = embedding_model
        self._enable_remote = enable_remote_embeddings and bool(gemini_api_key)
        self._client = None

    def _get_client(self):
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self._api_key)
        return self._client

    async def _embed_batch(self, texts: list[str]) -> list[list[float]] | None:
        if not self._enable_remote or not texts:
            return None
        try:
            client = self._get_client()
            resp = await client.aio.models.embed_content(
                model=self._embedding_model,
                contents=texts,
            )
            if resp.embeddings and len(resp.embeddings) == len(texts):
                return [list(e.values) for e in resp.embeddings if e.values]
        except Exception as exc:
            logger.warning("Remote batch embedding failed; using lexical fallback: %s", exc)
        return None

    async def search_policy_wording(
        self,
        session: AsyncSession,
        *,
        policy_id: str,
        query: str,
        top_k: int = 2,
    ) -> dict[str, Any]:
        chunks = list(
            (
                await session.execute(
                    select(PolicyDocChunk).where(
                        or_(
                            PolicyDocChunk.policy_id == policy_id,
                            PolicyDocChunk.policy_id.is_(None),
                        )
                    )
                )
            ).scalars().all()
        )
        if not chunks:
            return {
                "found": False,
                "status": "NO_MATCHING_CLAUSE",
                "passages": [],
            }

        unembedded = [ch for ch in chunks if not ch.embedding_json]
        batch_inputs = [query] + [f"{ch.section_title}\n{ch.content}" for ch in unembedded]
        batch_vecs = await self._embed_batch(batch_inputs)
        query_vec = batch_vecs[0] if (batch_vecs and len(batch_vecs) == len(batch_inputs)) else None

        scored: list[tuple[float, PolicyDocChunk]] = []

        if query_vec is not None and batch_vecs is not None:
            for ch, vec in zip(unembedded, batch_vecs[1:]):
                ch.embedding_json = json.dumps(vec)
            for ch in chunks:
                try:
                    ch_vec = json.loads(ch.embedding_json) if ch.embedding_json else None
                except Exception:
                    ch_vec = None
                if ch_vec is not None:
                    score = _cosine_similarity(query_vec, ch_vec)
                    if score >= EMBEDDING_SIMILARITY_THRESHOLD:
                        scored.append((score, ch))
            await session.flush()
        else:
            for ch in chunks:
                score = _lexical_similarity(query, f"{ch.section_title} {ch.content}")
                if score >= LEXICAL_SIMILARITY_THRESHOLD:
                    scored.append((score, ch))

        if not scored:
            return {
                "found": False,
                "status": "NO_MATCHING_CLAUSE",
                "passages": [],
            }

        scored.sort(key=lambda pair: pair[0], reverse=True)
        top = scored[:top_k]
        return {
            "found": True,
            "status": "MATCHED",
            "passages": [
                {
                    "section_title": ch.section_title,
                    "content": ch.content,
                    "similarity": round(score, 3),
                }
                for score, ch in top
            ],
        }
