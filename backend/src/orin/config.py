"""Runtime settings, read from environment variables and `.env`."""

import re
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from orin.privacy import Redactor


class Settings(BaseSettings):
    # Empty values (e.g. `ORIN_OWNER_TOKEN=` copied from .env.example) mean "unset".
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    meta_api_base_url: str = "https://api.meta.ai/v1"
    model_api_key: SecretStr | None = None
    # Standard by default so real data is never shared; set the -contributor ID for dev/demo.
    router_model: str = "muse-spark-1.3"
    router_reasoning_effort: Literal["minimal", "low", "medium", "high"] = "minimal"
    image_model: str = "muse-image-1.0"

    # Open-weights hosts, tried in this order (see `open_weights_hosts`).
    baseten_base_url: str | None = None
    baseten_api_key: SecretStr | None = None
    baseten_model: str = "meta-models/muse-spark-open-1026"
    modal_base_url: str | None = None
    modal_api_key: SecretStr | None = None
    modal_model: str = "meta-models/muse-spark-open-1026"
    open_weights_order: str = "baseten,modal"

    # Bring your own key: any OpenAI-compatible chat completions API; used only when all 3 are set.
    byok_base_url: str | None = None
    byok_api_key: SecretStr | None = None
    byok_model: str | None = None

    # Meaning-based memory search (Postgres with pgvector only): any OpenAI-compatible
    # /embeddings API. Without a URL and a model, search matches words.
    embeddings_base_url: str | None = None
    embeddings_api_key: SecretStr | None = None
    embeddings_model: str | None = None

    # Voice notes and the web app's microphone: Muse Voice Transcribe on the Meta Model API.
    transcribe_model: str = "muse-voice-transcribe-1.0"
    # Spoken replies (optional): any OpenAI-compatible /audio/speech API.
    speech_base_url: str | None = None
    speech_api_key: SecretStr | None = None
    speech_model: str | None = None
    speech_voice: str = "alloy"

    # Telegram: the bot's token, the secret Telegram sends back on every webhook call, and
    # the one Telegram user (you) the bot answers.
    telegram_bot_token: SecretStr | None = None
    telegram_webhook_secret: SecretStr | None = None
    telegram_owner_id: int | None = None

    # Scheduled jobs: the secret a scheduler sends to the cron route (Vercel Cron sends its
    # CRON_SECRET as a bearer token), and the time zone new jobs' schedules are read in.
    cron_secret: SecretStr | None = None
    orin_timezone: str = "UTC"

    # Seals secrets Orin stores, such as the Google tokens (see orin.crypto).
    orin_encryption_key: SecretStr | None = None
    # Earlier keys, comma separated, kept only while a rotation re-seals what they sealed.
    orin_old_encryption_keys: SecretStr | None = None
    # Google Calendar, Gmail and Google Docs: one OAuth client of type "Web application" with
    # the redirect URIs <ORIN_PUBLIC_URL>/api/calendar/callback, /api/gmail/callback and
    # /api/google-docs/callback.
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None

    # "spark": best fit → Muse Spark → Muse Spark Open. "free": best fit → Muse Spark Open.
    orin_route_fallback: Literal["spark", "free"] = "spark"

    orin_owner_token: SecretStr | None = None
    # MCP hub at /mcp. The public URL is the OAuth issuer later; hosts are checked on every call
    # (DNS-rebinding protection). Localhost and Vercel's own URLs are always allowed.
    orin_public_url: str | None = None
    orin_mcp_allowed_hosts: str = ""
    vercel_url: str | None = None
    vercel_project_production_url: str | None = None
    vercel_branch_url: str | None = None
    # Without an owner token the API stays locked, so an empty or missing value can't open it by
    # accident. ORIN_PUBLIC_DEMO=true opens it on purpose; ORIN_LOCAL_OPEN=true opens it for local
    # development and is ignored on Vercel (which sets VERCEL=1).
    vercel: bool = False
    orin_public_demo: bool = False
    # Orin as an A2A agent other agents can ask questions (see orin.a2a_server): off unless set,
    # and never in the public demo. The card's description is the owner's; each answer counts
    # ORIN_A2A_ASK_COST_USD against the asking agent's monthly cap.
    orin_a2a_server: bool = False
    orin_a2a_description: str = ""
    orin_a2a_ask_cost_usd: float = 0.01
    orin_local_open: bool = False
    # Postgres (e.g. Neon on Vercel). Unset: a local SQLite file under ORIN_DATA_DIR.
    database_url: SecretStr | None = None
    orin_data_dir: Path = Path("data")
    # Extra secret shapes to redact, as a JSON list of regular expressions, on top of the built-in
    # API keys, tokens, passwords and card numbers.
    orin_redact_patterns: list[str] = []
    # Built web app to serve at `/` (production); unset in development.
    orin_web_dist: Path | None = None

    @field_validator("orin_redact_patterns")
    @classmethod
    def _patterns_compile(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            try:
                re.compile(pattern)
            except re.error as error:
                message = f"ORIN_REDACT_PATTERNS: {pattern!r} is not a regex: {error}"
                raise ValueError(message) from error
        return patterns

    @cached_property
    def redactor(self) -> Redactor:
        return Redactor(self.orin_redact_patterns)

    @property
    def database_path(self) -> Path:
        return self.orin_data_dir / "orin.db"

    @property
    def mcp_allowed_hosts(self) -> list[str]:
        # Bare names too: a client on the default port sends `Host: localhost`.
        hosts = ["localhost", "127.0.0.1", "[::1]", "localhost:*", "127.0.0.1:*", "[::1]:*"]
        vercel = (self.vercel_project_production_url, self.vercel_branch_url, self.vercel_url)
        hosts += [h for h in vercel if h]
        if self.orin_public_url:
            hosts.append(urlparse(self.orin_public_url).netloc)
        hosts += [h.strip() for h in self.orin_mcp_allowed_hosts.split(",") if h.strip()]
        return list(dict.fromkeys(hosts))


@lru_cache
def get_settings() -> Settings:
    return Settings()
