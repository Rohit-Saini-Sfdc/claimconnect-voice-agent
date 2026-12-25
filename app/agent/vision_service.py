"""Observable-Only Damage Photo Vision Analyzer (`GR-03`).

Purpose:
    Analyzes inbound vehicle accident photos and outputs strictly observable exterior
    damage facts using Pydantic structured outputs. Structurally excludes fault
    verdicts, repair dollar estimates, and payout predictions (`GR-03`).

Entry Point(s):
    - `build_vision_service(settings) -> VisionAnalyzer`: Instantiates the configured
      vision adapter (`GeminiVisionService` on `gemini-4-hydrogen` by default,
      `OpenAIVisionService` when `LLM_PROVIDER=openai`, or `FallbackVisionService`).
    - `format_spoken_vision_summary(assessment, include_disclaimer=True) -> str`:
      Converts structured observations into a natural spoken confirmation for Sarah.

Important Classes & Methods:
    - `_RawVisionResponse` / `ObservableDamageAssessment`: Pydantic schemas locking
      output fields to `is_vehicle_photo`, `damaged_areas`, `observable_damage`,
      `severity_band`, `image_quality_note`, and deterministic `prohibited_claims_check`.
    - `VisionAnalyzer` (Protocol): Defines `analyze_damage(image_bytes, mime_type)`.
    - `GeminiVisionService` / `OpenAIVisionService` / `FallbackVisionService`:
      Provider implementations (zero-thinking low-latency config on Gemini).

Used By:
    - `app/main.py` (`_get_vision`), `app/telephony/mms_routes.py`, and
      `app/api/dashboard_routes.py`.
"""

import asyncio
import base64
import json
import logging
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from app.config import Settings

logger = logging.getLogger("claimconnect.vision")

VISION_SYSTEM_PROMPT = (
    "You are an auto insurance photo evidence intake assistant. "
    "Describe ONLY directly observable physical facts visible in the photograph. "
    "STRICT GR-03 COMPLIANCE: NEVER estimate repair cost in dollars, NEVER assign fault, "
    "and NEVER speculate about coverage or claim approval. "
    "If the photo is blurry, dark, or does not clearly show a vehicle, set is_vehicle_photo "
    "appropriately and explain what is visible in image_quality_note."
)


class _RawVisionResponse(BaseModel):
    is_vehicle_photo: bool = Field(
        description="True if the image clearly shows a motor vehicle or vehicle part."
    )
    damaged_areas: list[str] = Field(
        default_factory=list,
        description="Observable vehicle zones affected (e.g., 'rear bumper', 'driver-side door').",
    )
    observable_damage: list[str] = Field(
        default_factory=list,
        description="Short factual visual observations only (e.g., 'dent on left rear bumper', 'paint scuffs').",
    )
    severity_band: Literal["minor_cosmetic", "moderate_body", "severe_structural", "unclear"] = (
        Field(description="Visual damage band based strictly on what is observable.")
    )
    image_quality_note: str = Field(
        default="clear photo",
        description="Brief note on lighting, angle, or clarity.",
    )


class ObservableDamageAssessment(_RawVisionResponse):
    """Strict GR-03 Pydantic contract: cost_estimate and fault fields physically do not exist."""

    prohibited_claims_check: Literal["no_fault_no_cost_no_payout"] = (
        "no_fault_no_cost_no_payout"
    )


class VisionAnalyzer(Protocol):
    model: str

    async def analyze_damage(
        self, image_bytes: bytes, mime_type: str
    ) -> ObservableDamageAssessment:
        ...


def format_spoken_vision_summary(
    assessment: ObservableDamageAssessment,
    *,
    include_disclaimer: bool = True,
) -> str:
    """Format GR-03 compliant spoken confirmation for live phone playback."""
    disclaimer = (
        " I've attached it to your claim, and just so you know, I can't determine repair cost "
        "or fault from a photo — a licensed adjuster will review everything."
        if include_disclaimer
        else " I've attached this photo to your claim as well."
    )
    if not assessment.is_vehicle_photo:
        note = assessment.image_quality_note or "it doesn't clearly show a vehicle"
        return (
            f"I received your photo, though {note}. "
            "Feel free to text another clear photo of the vehicle damage, or let me know if you'd like to continue."
        )

    obs = ", ".join(assessment.observable_damage[:3]) or "visible surface damage"
    areas = ", ".join(assessment.damaged_areas[:2])
    where = f" on the {areas}" if areas else ""
    return f"I took a look at your photo — I can see {obs}{where}.{disclaimer}"


class GeminiVisionService:
    """Analyzes MMS vehicle photos using google-genai (default: gemini-4-hydrogen with fast flash-lite resilience)."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-4-hydrogen",
        fallback_model: str = "gemini-3.1-flash-lite",
        timeout_sec: float = 12.0,
    ) -> None:
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is required for GeminiVisionService")
        from google import genai
        from google.genai import types

        self.provider = "gemini"
        self.model = model
        self._fallback_model = fallback_model
        self._timeout_sec = timeout_sec
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=int(timeout_sec * 1000)),
        )

    async def _call_model(
        self, model_name: str, image_bytes: bytes, mime_type: str
    ) -> ObservableDamageAssessment:
        from google.genai import types

        config_kwargs: dict = {
            "system_instruction": VISION_SYSTEM_PROMPT,
            "temperature": 0.1,
            "response_mime_type": "application/json",
            "response_json_schema": _RawVisionResponse.model_json_schema(),
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
        }
        if model_name.startswith("gemini-4-"):
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        elif "flash-lite" in model_name:
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="minimal")

        response = await asyncio.wait_for(
            self._client.aio.models.generate_content(
                model=model_name,
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                    "Inspect this uploaded photo and report only observable vehicle damage facts.",
                ],
                config=types.GenerateContentConfig(**config_kwargs),
            ),
            timeout=self._timeout_sec,
        )
        raw_text = (getattr(response, "text", None) or "").strip()
        raw = _RawVisionResponse.model_validate_json(raw_text)
        return ObservableDamageAssessment(**raw.model_dump())

    async def analyze_damage(
        self, image_bytes: bytes, mime_type: str
    ) -> ObservableDamageAssessment:
        try:
            return await self._call_model(self.model, image_bytes, mime_type)
        except Exception as exc:
            if self._fallback_model and self._fallback_model != self.model:
                logger.warning(
                    "Primary Gemini vision (%s) failed/timed out (%s); retrying with %s",
                    self.model,
                    type(exc).__name__,
                    self._fallback_model,
                )
                return await self._call_model(self._fallback_model, image_bytes, mime_type)
            raise


class OpenAIVisionService:
    """Optional drop-in OpenAI Vision adapter when LLM_PROVIDER=openai."""

    def __init__(self, api_key: str, model: str = "gpt-4.1") -> None:
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is required for OpenAIVisionService")
        from openai import AsyncOpenAI

        self.provider = "openai"
        self.model = model
        self._client = AsyncOpenAI(api_key=api_key)

    async def analyze_damage(
        self, image_bytes: bytes, mime_type: str
    ) -> ObservableDamageAssessment:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        resp = await self._client.chat.completions.create(
            model=self.model,
            temperature=0.1,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": VISION_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Return JSON with keys: is_vehicle_photo (bool), damaged_areas (list[str]), "
                                "observable_damage (list[str]), severity_band (minor_cosmetic|moderate_body|"
                                "severe_structural|unclear), image_quality_note (str), "
                                "prohibited_claims_check ('no_fault_no_cost_no_payout')."
                            ),
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime_type};base64,{b64}"},
                        },
                    ],
                },
            ],
        )
        raw = _RawVisionResponse.model_validate(json.loads(resp.choices[0].message.content or "{}"))
        return ObservableDamageAssessment(**raw.model_dump())


class FallbackVisionService:
    """Graceful offline/no-key vision stub so photo attachment never crashes in local dev."""

    def __init__(self) -> None:
        self.provider = "fallback"
        self.model = "offline-fallback"

    async def analyze_damage(
        self, image_bytes: bytes, mime_type: str
    ) -> ObservableDamageAssessment:
        return ObservableDamageAssessment(
            is_vehicle_photo=True,
            damaged_areas=["exterior panel"],
            observable_damage=["uploaded photo received for adjuster visual inspection"],
            severity_band="unclear",
            image_quality_note=f"stored {len(image_bytes)} bytes ({mime_type})",
        )


def build_vision_service(settings: Settings) -> VisionAnalyzer:
    if settings.llm_provider == "gemini" and settings.gemini_api_key:
        return GeminiVisionService(
            api_key=settings.gemini_api_key,
            model=settings.vision_model or "gemini-4-hydrogen",
        )
    if settings.llm_provider == "openai" and settings.openai_api_key:
        return OpenAIVisionService(
            api_key=settings.openai_api_key,
            model=settings.vision_model or "gpt-4.1",
        )
    return FallbackVisionService()
