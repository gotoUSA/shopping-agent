"""Gemini outage: the customer gets ``delayed``, a recovery before the token
expires saves the answer, otherwise a failure notice is saved (001 D3, D7, D8).

Runs the real google-genai client under Baldur's ``wrap`` against a local fake
Gemini server: faked, not run against the real Gemini (``process.md`` 4).
"""

from __future__ import annotations

import uuid

import pytest
from google.genai import types

from app.agent.llm import GeminiChat
from app.retry_worker import FAILED_TEXT
from app.service import DELAYED_TEXT
from app.settings import Settings
from evals.fake_shop import make_token
from tests.helpers import chat, running_app, wait_until_answered
from tests.integration.fake_gemini import DAILY_QUOTA, FakeGemini, call_reply, text_reply


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    fake = FakeGemini()
    with fake.serve():
        yield fake


def _models() -> dict[str, str]:
    # Fresh endpoint names per test: Baldur keeps waits and breakers per name in memory.
    tag = uuid.uuid4().hex[:8]
    return {"model": f"m-{tag}", "fallback_model": f"f-{tag}"}


def _llm(fake: FakeGemini, models: dict[str, str]) -> GeminiChat:
    return GeminiChat(Settings(**models), http_options=types.HttpOptions(base_url=fake.url, api_version="v1beta"))


async def test_outage_then_recovery_saves_answer_in_conversation(tmp_path, gemini):
    # Given both models out of quota on the first try, the primary back on the first retry
    models = _models()
    gemini.queues = {
        models["model"]: [DAILY_QUOTA, call_reply("list_orders"), text_reply("주문은 4건입니다.")],
        models["fallback_model"]: [DAILY_QUOTA],
    }
    token = make_token(1)
    async with running_app(tmp_path, _llm(gemini, models), retry_schedule_seconds=(0.05,) * 5, **models) as (client, _):
        # When
        _, events = await chat(client, token, "제 주문 보여 주세요")
        thread_id = events[-1][1]["thread_id"]
        data = await wait_until_answered(client, token, thread_id)
    # Then the stream said delayed, and the late answer is in the conversation
    assert [n for n, _ in events] == ["delayed", "done"]
    assert [m["content"] for m in data["messages"]] == ["제 주문 보여 주세요", DELAYED_TEXT, "주문은 4건입니다."]
    assert data["waiting"] is False


async def test_outage_past_token_expiry_saves_failure_and_stops_retrying(tmp_path, gemini):
    # Given Gemini stays down and the token has about a second left
    models = _models()
    token = make_token(1, ttl_seconds=1.5)
    async with running_app(tmp_path, _llm(gemini, models), retry_schedule_seconds=(0.6,) * 5, **models) as (client, app):
        _, events = await chat(client, token, "제 주문 보여 주세요")
        thread_id = events[-1][1]["thread_id"]
        data = await wait_until_answered(client, token=make_token(1), thread_id=thread_id)
        async with app.state.service.store._db.execute(
            "SELECT status, attempts FROM pending_requests WHERE thread_id = ?", (thread_id,)
        ) as cur:
            status, attempts = await cur.fetchone()
    # Then the customer is told, and retries stopped at expiry, before the schedule ran out
    assert data["messages"][-1]["content"] == FAILED_TEXT
    assert status == "failed"
    assert attempts < 5


async def test_outage_through_whole_schedule_saves_failure(tmp_path, gemini):
    models = _models()
    token = make_token(1)
    async with running_app(tmp_path, _llm(gemini, models), retry_schedule_seconds=(0.02,) * 5, **models) as (client, _):
        _, events = await chat(client, token, "제 주문 보여 주세요")
        data = await wait_until_answered(client, token, events[-1][1]["thread_id"])
    assert data["messages"][-1]["content"] == FAILED_TEXT
    # 1 first try + 5 retries, 2 endpoints each = 12 at most. Baldur opens an
    # endpoint's breaker after 5 straight failures, so the last tries can stop
    # before reaching the server: retried, but never beyond the schedule.
    assert 2 * 3 <= len(gemini.requests) <= 2 + 5 * 2
