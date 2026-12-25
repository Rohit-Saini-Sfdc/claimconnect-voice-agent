"""Model-agnostic async streaming LLM factory (Gemini 4 default; OpenAI / Anthropic swap)."""

from collections.abc import AsyncIterator
from typing import Protocol

from app.config import Settings


class VoiceLLMClient(Protocol):
    provider: str
    model: str

    def stream_reply(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[str]:
        ...


class GeminiVoiceClient:
    """Streams text tokens using the official google-genai SDK (Gemini 4 Hydrogen default)."""

    def __init__(self, api_key: str, model: str, thinking_level: str = "low") -> None:
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is required when LLM_PROVIDER=gemini")
        from google import genai

        self.provider = "gemini"
        self.model = model
        self.thinking_level = thinking_level
        self._client = genai.Client(api_key=api_key)

    async def stream_reply(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[str]:
        from google.genai import types

        # Merge consecutive same-role messages so cancelled turns never break alternation.
        merged: list[tuple[str, str]] = []
        for m in messages:
            text = (m.get("content") or "").strip()
            if not text:
                continue
            role = "model" if m["role"] == "assistant" else "user"
            if merged and merged[-1][0] == role:
                merged[-1] = (role, f"{merged[-1][1]} {text}")
            else:
                merged.append((role, text))

        contents = [
            types.Content(
                role=role,
                parts=[types.Part.from_text(text=text)],
            )
            for role, text in merged
        ]

        config_kwargs: dict = {
            "system_instruction": system_prompt,
            "temperature": 0.4,
            "max_output_tokens": 160,
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(
                disable=True
            ),
        }
        if "flash-lite" in self.model:
            config_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=self.thinking_level or "minimal"
            )
        elif self.model.startswith("gemini-4-"):
            # Avoid multi-second thinking delays during live phone turns.
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)

        stream = await self._client.aio.models.generate_content_stream(
            model=self.model,
            contents=contents,
            config=types.GenerateContentConfig(**config_kwargs),
        )
        async for chunk in stream:
            text = getattr(chunk, "text", None)
            if text:
                yield text


class OpenAIVoiceClient:
    """Optional drop-in OpenAI streaming adapter (activated when LLM_PROVIDER=openai)."""

    def __init__(self, api_key: str, model: str) -> None:
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is required when LLM_PROVIDER=openai")
        from openai import AsyncOpenAI

        self.provider = "openai"
        self.model = model
        self._client = AsyncOpenAI(api_key=api_key)

    async def stream_reply(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[str]:
        payload = [{"role": "system", "content": system_prompt}, *messages]
        stream = await self._client.chat.completions.create(
            model=self.model,
            messages=payload,
            stream=True,
            temperature=0.4,
            max_tokens=220,
        )
        async for event in stream:
            delta = event.choices[0].delta.content if event.choices else None
            if delta:
                yield delta


class AnthropicVoiceClient:
    """Optional drop-in Anthropic streaming adapter (activated when LLM_PROVIDER=anthropic)."""

    def __init__(self, api_key: str, model: str) -> None:
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
        from anthropic import AsyncAnthropic

        self.provider = "anthropic"
        self.model = model
        self._client = AsyncAnthropic(api_key=api_key)

    async def stream_reply(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[str]:
        async with self._client.messages.stream(
            model=self.model,
            system=system_prompt,
            messages=messages,
            max_tokens=220,
            temperature=0.4,
        ) as stream:
            async for text in stream.text_stream:
                if text:
                    yield text


def build_voice_llm(settings: Settings) -> VoiceLLMClient:
    provider = settings.llm_provider
    if provider == "gemini":
        return GeminiVoiceClient(
            api_key=settings.gemini_api_key,
            model=settings.voice_model or "gemini-4-hydrogen",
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
