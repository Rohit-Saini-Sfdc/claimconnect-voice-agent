"""Centralized Application Configuration & Environment Loader.

Purpose:
    Loads runtime settings from environment variables / `.env` into an immutable
    `Settings` dataclass so every module reads consistent API keys, model IDs,
    database URLs, telephony timeouts, and feature toggles.

Entry Point(s):
    - `load_settings() -> Settings`: Parses env vars with safe defaults.

Important Classes & Functions:
    - `Settings` (`@dataclass(frozen=True)`): Read-only config container covering
      LLM/Vision/Embedding providers, Twilio credentials & Verify SID, Mem0 Cloud
      API key, SQLite/PostgreSQL `DATABASE_URL`, storage paths, and latency/silence
      tuning knobs (`ttft_hedge_sec`, `prompt_debounce_sec`, `silence_checkin_sec`).

Used By:
    - `app/main.py`, `app/agent/*`, `app/db/database.py`, `app/services/*`,
      `app/telephony/*`, and `app/api/dashboard_routes.py`.
"""

from dataclasses import dataclass
import os

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    llm_provider: str
    voice_model: str
    vision_model: str
    embedding_model: str
    gemini_thinking_level: str
    gemini_api_key: str
    openai_api_key: str
    anthropic_api_key: str
    database_url: str
    photo_storage_dir: str
    twilio_account_sid: str
    twilio_auth_token: str
    twilio_verify_service_sid: str
    twilio_phone_number: str
    twilio_validate_signature: bool
    demo_fallback_pin: str
    mem0_api_key: str
    public_domain: str
    tts_provider: str
    tts_voice: str
    silence_checkin_1_sec: float
    silence_checkin_2_sec: float
    silence_final_sec: float
    wrapup_silence_sec: float
    llm_hedge_delay_sec: float
    llm_first_token_timeout_sec: float
    prompt_debounce_sec: float
    prompt_fragment_debounce_sec: float
    langsmith_tracing: bool = False
    langsmith_api_key: str = ""
    langsmith_project: str = "claimconnect-voice-agent"
    langsmith_endpoint: str = "https://api.smith.langchain.com"
    calls_enabled: bool = True
    caller_access_code: str = ""
    bypass_access_code_phones: tuple[str, ...] = ()
    max_daily_calls: int = 0
    max_call_duration_sec: int = 0
    public_hide_demo_credentials: bool = False


def load_settings() -> Settings:
    load_dotenv(override=False)
    ls_api_key = (
        os.getenv("LANGSMITH_API_KEY") or os.getenv("LANGCHAIN_API_KEY") or ""
    ).strip()
    ls_tracing_raw = (
        os.getenv("LANGSMITH_TRACING") or os.getenv("LANGCHAIN_TRACING_V2") or ""
    ).strip().lower()
    ls_tracing = ls_tracing_raw in {"1", "true", "yes"}
    ls_project = (
        os.getenv("LANGSMITH_PROJECT")
        or os.getenv("LANGCHAIN_PROJECT")
        or "claimconnect-voice-agent"
    ).strip()
    ls_endpoint = (
        os.getenv("LANGSMITH_ENDPOINT")
        or os.getenv("LANGCHAIN_ENDPOINT")
        or "https://api.smith.langchain.com"
    ).strip()
    bypass_raw = os.getenv("BYPASS_ACCESS_CODE_PHONES", "")
    bypass_phones = tuple(
        p.strip() for p in bypass_raw.split(",") if p.strip()
    )
    access_code = "".join(
        ch for ch in os.getenv("CALLER_ACCESS_CODE", "").strip() if ch.isdigit()
    )
    return Settings(
        llm_provider=os.getenv("LLM_PROVIDER", "gemini").strip().lower(),
        voice_model=os.getenv("VOICE_MODEL", "gemini-3.1-flash-lite").strip(),
        vision_model=os.getenv("VISION_MODEL", "gemini-4-hydrogen").strip(),
        embedding_model=os.getenv("EMBEDDING_MODEL", "gemini-embedding-001").strip(),
        gemini_thinking_level=os.getenv("GEMINI_THINKING_LEVEL", "minimal").strip().lower(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
        database_url=os.getenv(
            "DATABASE_URL", "sqlite+aiosqlite:///./data/claimconnect.db"
        ).strip(),
        photo_storage_dir=os.getenv("PHOTO_STORAGE_DIR", "./data/photos").strip(),
        twilio_account_sid=os.getenv("TWILIO_ACCOUNT_SID", "").strip(),
        twilio_auth_token=os.getenv("TWILIO_AUTH_TOKEN", "").strip(),
        twilio_verify_service_sid=os.getenv("TWILIO_VERIFY_SERVICE_SID", "").strip(),
        twilio_phone_number=os.getenv("TWILIO_PHONE_NUMBER", "").strip(),
        twilio_validate_signature=os.getenv("TWILIO_VALIDATE_SIGNATURE", "false").strip().lower()
        in {"1", "true", "yes"},
        demo_fallback_pin=os.getenv("DEMO_FALLBACK_PIN", "2468").strip() or "2468",
        mem0_api_key=os.getenv("MEM0_API_KEY", "").strip(),
        public_domain=os.getenv("PUBLIC_DOMAIN", "").strip(),
        tts_provider=os.getenv("TTS_PROVIDER", "google").strip(),
        tts_voice=os.getenv("TTS_VOICE", "en-US-Journey-O").strip(),
        silence_checkin_1_sec=float(os.getenv("SILENCE_CHECKIN_1_SEC", "15")),
        silence_checkin_2_sec=float(os.getenv("SILENCE_CHECKIN_2_SEC", "15")),
        silence_final_sec=float(os.getenv("SILENCE_FINAL_SEC", "10")),
        wrapup_silence_sec=float(os.getenv("WRAPUP_SILENCE_SEC", "10")),
        llm_hedge_delay_sec=float(os.getenv("LLM_HEDGE_DELAY_SEC", "2.5")),
        llm_first_token_timeout_sec=float(os.getenv("LLM_FIRST_TOKEN_TIMEOUT_SEC", "8.0")),
        prompt_debounce_sec=float(os.getenv("PROMPT_DEBOUNCE_SEC", "0.6")),
        prompt_fragment_debounce_sec=float(os.getenv("PROMPT_FRAGMENT_DEBOUNCE_SEC", "1.0")),
        langsmith_tracing=ls_tracing,
        langsmith_api_key=ls_api_key,
        langsmith_project=ls_project,
        langsmith_endpoint=ls_endpoint,
        calls_enabled=os.getenv("CALLS_ENABLED", "true").strip().lower()
        not in {"0", "false", "no", "off"},
        caller_access_code=access_code,
        bypass_access_code_phones=bypass_phones,
        max_daily_calls=max(0, int(os.getenv("MAX_DAILY_CALLS", "0") or "0")),
        max_call_duration_sec=max(0, int(os.getenv("MAX_CALL_DURATION_SEC", "0") or "0")),
        public_hide_demo_credentials=os.getenv(
            "PUBLIC_HIDE_DEMO_CREDENTIALS", "false"
        ).strip().lower()
        in {"1", "true", "yes"},
    )
