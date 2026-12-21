"""Operating values and their environment variable names (001 D14, D15, D24)."""

from __future__ import annotations

from pathlib import Path

from app.settings import Settings


def test_defaults_are_the_decided_numbers():
    s = Settings()
    # D14: five retries, 1, 2, 4, 8, 15 minutes apart
    assert s.retry_schedule_seconds == (60.0, 120.0, 240.0, 480.0, 900.0)
    # D15: eight Gemini calls per customer message
    assert s.max_model_calls_per_message == 8
    # D24: main and fallback model
    assert (s.model, s.fallback_model) == ("gemini-3.6-flash", "gemini-3.5-flash-lite")


def test_every_agent_env_var_is_read(monkeypatch):
    env = {
        "AGENT_SHOP_BASE_URL": "http://shop.example/",
        "AGENT_SHOP_TIMEOUT_SECONDS": "3.5",
        "AGENT_MODEL": "m-main",
        "AGENT_FALLBACK_MODEL": "m-fallback",
        "AGENT_GEMINI_TIMEOUT_SECONDS": "12",
        "AGENT_DATA_DIR": "elsewhere",
        "AGENT_RETRY_SCHEDULE_MINUTES": "0.5,1",
        "AGENT_MAX_MODEL_CALLS_PER_MESSAGE": "3",
        "AGENT_VERSION": "abc123",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    s = Settings.from_env()
    assert s.shop_base_url == "http://shop.example"
    assert s.shop_timeout_seconds == 3.5
    assert (s.model, s.fallback_model) == ("m-main", "m-fallback")
    assert s.gemini_timeout_seconds == 12.0
    assert s.data_dir == Path("elsewhere")
    assert s.retry_schedule_seconds == (30.0, 60.0)
    assert s.max_model_calls_per_message == 3
    assert s.version == "abc123"
