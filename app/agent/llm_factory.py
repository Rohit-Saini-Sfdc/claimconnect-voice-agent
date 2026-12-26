"""Model-Agnostic Async Streaming LLM & Native Tool-Calling Factory.

Purpose:
    Provides one uniform streaming contract (`VoiceLLMClient`) across Gemini, OpenAI,
    and Anthropic so models can be swapped via `.env` (`LLM_PROVIDER`, `VOICE_MODEL`)
    without touching LangGraph or telephony code.

Entry Point(s):
    - `build_voice_llm(settings) -> VoiceLLMClient`: Instantiates the configured
      provider adapter (defaults to `GeminiVoiceClient` on `gemini-3.1-flash-lite`).

Important Classes & Functions:
    - `ToolSpec` / `TurnEvent`: Provider-neutral tool declaration and streaming event
      dataclasses (`kind="text"` or `kind="tool_call"`).
    - `VoiceLLMClient` (Protocol): Defines `stream_turn(messages, system_prompt, tools)`
      and `stream_reply(messages, system_prompt)`.
    - `GeminiVoiceClient`: Active default using `google-genai` async streaming with
      `thinking_level="minimal"` and disabled automatic function calling (AFC).
    - `OpenAIVoiceClient` / `AnthropicVoiceClient`: Lazy-imported drop-in adapters.
    - `_merge_consecutive_messages()`: Merges adjacent same-role turns cleanly.

Used By:
    - `app/main.py` (`_get_llm`) and `app/agent/graph.py` (`_run_hedged_turn`).
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import json
from typing import Any, Literal, Protocol

from app.config import Settings


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters_schema: dict[str, Any]


@dataclass(frozen=True)
class TurnEvent:
    kind: Literal["text", "tool_call", "usage"]
    text: str = ""
    tool_name: str = ""
    tool_args: dict[str, Any] = field(default_factory=dict)
    tool_call_id: str = ""
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0


class VoiceLLMClient(Protocol):
    provider: str
    model: str

    def stream_reply(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[str]:
        ...

    def stream_turn(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
        tools: list[ToolSpec] | None = None,
    ) -> AsyncIterator[TurnEvent]:
        ...


def _merge_consecutive_messages(
    messages: list[dict[str, str]],
    assistant_role: str = "assistant",
) -> list[tuple[str, str]]:
    """Merge adjacent same-role turns so cancelled utterances never break alternation."""
    merged: list[tuple[str, str]] = []
    for m in messages:
        text = (m.get("content") or "").strip()
        if not text:
            continue
        role = assistant_role if m.get("role") == "assistant" else "user"
        if merged and merged[-1][0] == role:
            merged[-1] = (role, f"{merged[-1][1]} {text}")
        else:
            merged.append((role, text))
    return merged


class GeminiVoiceClient:
    """Streams text tokens & tool calls using the official google-genai SDK."""

    def __init__(self, api_key: str, model: str, thinking_level: str = "minimal") -> None:
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is required when LLM_PROVIDER=gemini")
        from google import genai

        self.provider = "gemini"
        self.model = model
        self.thinking_level = thinking_level
        self._client = genai.Client(api_key=api_key)

    async def stream_turn(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
        tools: list[ToolSpec] | None = None,
    ) -> AsyncIterator[TurnEvent]:
        from google.genai import types

        merged = _merge_consecutive_messages(messages, assistant_role="model")
        contents = [
            types.Content(
                role=role,
                parts=[types.Part.from_text(text=text)],
            )
            for role, text in merged
        ]

        config_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt,
            "temperature": 0.35 if tools else 0.4,
            "max_output_tokens": 200,
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(
                disable=True
            ),
        }
        if tools:
            declarations = [
                types.FunctionDeclaration(
                    name=t.name,
                    description=t.description,
                    parameters_json_schema=t.parameters_schema,
                )
                for t in tools
            ]
            config_kwargs["tools"] = [types.Tool(function_declarations=declarations)]

        if "flash-lite" in self.model:
            config_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=self.thinking_level or "minimal"
            )
        elif self.model.startswith("gemini-4-"):
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)

        stream = await self._client.aio.models.generate_content_stream(
            model=self.model,
            contents=contents,
            config=types.GenerateContentConfig(**config_kwargs),
        )
        last_usage: Any = None
        async for chunk in stream:
            um = getattr(chunk, "usage_metadata", None)
            if um is not None:
                last_usage = um
            fcs = getattr(chunk, "function_calls", None)
            if fcs and tools:
                for idx, fc in enumerate(fcs):
                    yield TurnEvent(
                        kind="tool_call",
                        tool_name=str(getattr(fc, "name", "")),
                        tool_args=dict(getattr(fc, "args", None) or {}),
                        tool_call_id=str(getattr(fc, "id", "") or f"fc-{idx}"),
                    )
            else:
                text = getattr(chunk, "text", None)
                if text:
                    yield TurnEvent(kind="text", text=text)

        if last_usage is not None:
            in_tok = int(getattr(last_usage, "prompt_token_count", None) or 0)
            cached_tok = int(getattr(last_usage, "cached_content_token_count", None) or 0)
            cand_tok = int(getattr(last_usage, "candidates_token_count", None) or 0)
            thought_tok = int(getattr(last_usage, "thoughts_token_count", None) or 0)
            out_tok = cand_tok + thought_tok
            if in_tok > 0 or out_tok > 0:
                yield TurnEvent(
                    kind="usage",
                    input_tokens=in_tok,
                    cached_tokens=cached_tok,
                    output_tokens=out_tok,
                )

    async def stream_reply(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[str]:
        async for ev in self.stream_turn(messages, system_prompt, tools=None):
            if ev.kind == "text" and ev.text:
                yield ev.text


class OpenAIVoiceClient:
    """Optional drop-in OpenAI streaming + tool adapter (activated when LLM_PROVIDER=openai)."""

    def __init__(self, api_key: str, model: str) -> None:
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is required when LLM_PROVIDER=openai")
        from openai import AsyncOpenAI

        self.provider = "openai"
        self.model = model
        self._client = AsyncOpenAI(api_key=api_key)

    async def stream_turn(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
        tools: list[ToolSpec] | None = None,
    ) -> AsyncIterator[TurnEvent]:
        merged = _merge_consecutive_messages(messages, assistant_role="assistant")
        payload = [{"role": "system", "content": system_prompt}] + [
            {"role": r, "content": t} for r, t in merged
        ]
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": payload,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0.35 if tools else 0.4,
            "max_tokens": 220,
        }
        if tools:
            kwargs["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters_schema,
                    },
                }
                for t in tools
            ]
        stream = await self._client.chat.completions.create(**kwargs)
        pending_calls: dict[int, dict[str, str]] = {}
        last_usage: Any = None
        async for event in stream:
            if getattr(event, "usage", None) is not None:
                last_usage = event.usage
            if not event.choices:
                continue
            delta = event.choices[0].delta
            if delta.content:
                yield TurnEvent(kind="text", text=delta.content)
            if delta.tool_calls:
                for tc in delta.tool_calls:
                    slot = pending_calls.setdefault(
                        tc.index, {"id": tc.id or "", "name": "", "args": ""}
                    )
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function and tc.function.name:
                        slot["name"] += tc.function.name
                    if tc.function and tc.function.arguments:
                        slot["args"] += tc.function.arguments

        for idx in sorted(pending_calls):
            call = pending_calls[idx]
            try:
                parsed_args = json.loads(call["args"]) if call["args"] else {}
            except Exception:
                parsed_args = {}
            yield TurnEvent(
                kind="tool_call",
                tool_name=call["name"],
                tool_args=parsed_args,
                tool_call_id=call["id"] or f"oa-{idx}",
            )

        if last_usage is not None:
            in_tok = int(getattr(last_usage, "prompt_tokens", None) or 0)
            details = getattr(last_usage, "prompt_tokens_details", None)
            cached_tok = int(getattr(details, "cached_tokens", None) or 0) if details else 0
            out_tok = int(getattr(last_usage, "completion_tokens", None) or 0)
            if in_tok > 0 or out_tok > 0:
                yield TurnEvent(
                    kind="usage",
                    input_tokens=in_tok,
                    cached_tokens=cached_tok,
                    output_tokens=out_tok,
                )

    async def stream_reply(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[str]:
        async for ev in self.stream_turn(messages, system_prompt, tools=None):
            if ev.kind == "text" and ev.text:
                yield ev.text


class AnthropicVoiceClient:
    """Optional drop-in Anthropic streaming + tool adapter (activated when LLM_PROVIDER=anthropic)."""

    def __init__(self, api_key: str, model: str) -> None:
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
        from anthropic import AsyncAnthropic

        self.provider = "anthropic"
        self.model = model
        self._client = AsyncAnthropic(api_key=api_key)

    async def stream_turn(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
        tools: list[ToolSpec] | None = None,
    ) -> AsyncIterator[TurnEvent]:
        merged = _merge_consecutive_messages(messages, assistant_role="assistant")
        payload = [{"role": r, "content": t} for r, t in merged]
        kwargs: dict[str, Any] = {
            "model": self.model,
            "system": system_prompt,
            "messages": payload,
            "max_tokens": 220,
            "temperature": 0.35 if tools else 0.4,
        }
        if tools:
            kwargs["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.parameters_schema,
                }
                for t in tools
            ]
        async with self._client.messages.stream(**kwargs) as stream:
            async for text in stream.text_stream:
                if text:
                    yield TurnEvent(kind="text", text=text)
            final_msg = await stream.get_final_message()
            for block in getattr(final_msg, "content", []):
                if getattr(block, "type", None) == "tool_use":
                    yield TurnEvent(
                        kind="tool_call",
                        tool_name=str(getattr(block, "name", "")),
                        tool_args=dict(getattr(block, "input", None) or {}),
                        tool_call_id=str(getattr(block, "id", "")),
                    )
            usage = getattr(final_msg, "usage", None)
            if usage is not None:
                in_tok = int(getattr(usage, "input_tokens", None) or 0)
                cached_tok = int(getattr(usage, "cache_read_input_tokens", None) or 0)
                out_tok = int(getattr(usage, "output_tokens", None) or 0)
                if in_tok > 0 or out_tok > 0:
                    yield TurnEvent(
                        kind="usage",
                        input_tokens=in_tok,
                        cached_tokens=cached_tok,
                        output_tokens=out_tok,
                    )

    async def stream_reply(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[str]:
        async for ev in self.stream_turn(messages, system_prompt, tools=None):
            if ev.kind == "text" and ev.text:
                yield ev.text


def build_voice_llm(settings: Settings) -> VoiceLLMClient:
    provider = settings.llm_provider
    if provider == "gemini":
        return GeminiVoiceClient(
            api_key=settings.gemini_api_key,
            model=settings.voice_model or "gemini-3.1-flash-lite",
            thinking_level=settings.gemini_thinking_level,
        )
    if provider == "openai":
        return OpenAIVoiceClient(
            api_key=settings.openai_api_key,
            model=settings.voice_model or "gpt-4.1-mini",
        )
    if provider == "anthropic":
        return AnthropicVoiceClient(
            api_key=settings.anthropic_api_key,
            model=settings.voice_model or "claude-sonnet-4-20250514",
        )
    raise ValueError(f"Unsupported LLM_PROVIDER: {provider!r}")
