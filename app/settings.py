"""Operating values, read once from the environment.

Every value here has an environment variable with the ``AGENT_`` prefix; the
Gemini key is read by google-genai itself from ``GEMINI_API_KEY``, and the
Langfuse keys and address by its SDK from ``LANGFUSE_VARS``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# 001 D14: background retries after Gemini fails, in minutes (5 attempts).
DEFAULT_RETRY_SCHEDULE_MINUTES = (1.0, 2.0, 4.0, 8.0, 15.0)
# 001 D15: Gemini calls (one wrap call each) per customer message.
DEFAULT_MAX_MODEL_CALLS_PER_MESSAGE = 8
# The answer model of the Baldur docs RAG project (001 D4, P3); the fallback is
# a smaller model on the same API, so it has its own quota bucket.
DEFAULT_MODEL = "gemini-3.6-flash"
DEFAULT_FALLBACK_MODEL = "gemini-3.5-flash-lite"
DEFAULT_SHOP_TIMEOUT_SECONDS = 10.0
DEFAULT_GEMINI_TIMEOUT_SECONDS = 60.0
# 002 D9: how long /healthz waits for the shop. Shorter than the demo page's
# wait for the agent (scripts/demo_web.py), so a slow shop is still reported as one.
HEALTH_SHOP_TIMEOUT_SECONDS = 3.0
# 004 D8: tracing is on when all three are set. The address is required because
# the SDK sends to Langfuse's EU servers without one.
LANGFUSE_VARS = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")


def _float_list(raw: str) -> tuple[float, ...]:
    return tuple(float(part) for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    shop_base_url: str = "http://127.0.0.1:8000"
    shop_timeout_seconds: float = DEFAULT_SHOP_TIMEOUT_SECONDS
    model: str = DEFAULT_MODEL
    fallback_model: str = DEFAULT_FALLBACK_MODEL
    gemini_timeout_seconds: float = DEFAULT_GEMINI_TIMEOUT_SECONDS
    data_dir: Path = Path("data")
    # Seconds between background retries; the env var is in minutes.
    retry_schedule_seconds: tuple[float, ...] = field(
        default=tuple(m * 60 for m in DEFAULT_RETRY_SCHEDULE_MINUTES)
    )
    max_model_calls_per_message: int = DEFAULT_MAX_MODEL_CALLS_PER_MESSAGE
    # 002 D9: the commit SHA the image was built from, reported by /healthz.
    version: str = "dev"
    # 004 D8: whether LANGFUSE_VARS are all set; the keys themselves are not kept here.
    langfuse_enabled: bool = False

    @property
    def store_path(self) -> Path:
        return self.data_dir / "agent.sqlite3"

    @property
    def checkpoint_path(self) -> Path:
        return self.data_dir / "checkpoints.sqlite3"

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        default = cls()
        retry_minutes = env.get("AGENT_RETRY_SCHEDULE_MINUTES")
        return cls(
            shop_base_url=env.get("AGENT_SHOP_BASE_URL", default.shop_base_url).rstrip(
                "/"
            ),
            shop_timeout_seconds=float(
                env.get("AGENT_SHOP_TIMEOUT_SECONDS", default.shop_timeout_seconds)
            ),
            model=env.get("AGENT_MODEL", default.model),
            fallback_model=env.get("AGENT_FALLBACK_MODEL", default.fallback_model),
            gemini_timeout_seconds=float(
                env.get("AGENT_GEMINI_TIMEOUT_SECONDS", default.gemini_timeout_seconds)
            ),
            data_dir=Path(env.get("AGENT_DATA_DIR", str(default.data_dir))),
            retry_schedule_seconds=(
                tuple(m * 60 for m in _float_list(retry_minutes))
                if retry_minutes
                else default.retry_schedule_seconds
            ),
            max_model_calls_per_message=int(
                env.get(
                    "AGENT_MAX_MODEL_CALLS_PER_MESSAGE",
                    default.max_model_calls_per_message,
                )
            ),
            version=env.get("AGENT_VERSION", default.version),
            langfuse_enabled=all(env.get(name) for name in LANGFUSE_VARS),
        )
