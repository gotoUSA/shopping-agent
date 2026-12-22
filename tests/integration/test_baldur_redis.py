"""The agent's Baldur state in Redis (002 D11): a new process takes over an open
breaker, and the agent still answers without Redis.

Real agent processes, the real google-genai client and a real Redis; Gemini and the
shop are fakes, not run against the real ones (``process.md`` 4).
"""

from __future__ import annotations

import os
import socket
import uuid

import httpx
import pytest

from evals.fake_shop import make_token
from tests.helpers import auth, parse_sse
from tests.integration.agent_process import running_agent
from tests.integration.fake_gemini import FakeGemini, call_reply, text_reply

# A 500 opens the breaker and nothing else. Baldur treats a 503 and a 429 as a rate
# limit too, and the shared wait would then keep the primary quiet by itself.
SERVER_ERROR = (500, {"error": {"code": 500, "message": "internal", "status": "INTERNAL"}})
# Baldur 1.18's default: this many failed calls in a row open a breaker, for 60 s.
FAILURES_TO_OPEN = 5


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def gemini():
    fake = FakeGemini()
    with fake.serve():
        yield fake


@pytest.fixture
def models() -> dict[str, str]:
    # Baldur's keys carry the model name, so a new name is a clean start in a shared Redis.
    tag = uuid.uuid4().hex[:8]
    return {"model": f"m-{tag}", "fallback_model": f"f-{tag}"}


def _answer(client: httpx.Client) -> str:
    response = client.post("/chat", json={"message": "제 주문 보여 주세요"}, headers=auth(make_token(1)))
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events[-1][0] == "done"
    [text] = [data["text"] for name, data in events if name == "message"]
    return text


@pytest.mark.requires_redis
def test_open_breaker_is_taken_over_by_a_new_process(tmp_path, gemini, models):
    redis_url = os.environ["TEST_REDIS_URL"]
    primary, fallback = models["model"], models["fallback_model"]

    def primary_calls() -> int:
        return sum(1 for model, _ in gemini.requests if model == primary)

    # Given a process whose calls to the primary model failed until its breaker opened
    gemini.defaults = {primary: SERVER_ERROR, fallback: text_reply("보조 모델의 답")}
    with running_agent(tmp_path / "first", _free_port(), gemini.url, redis_url, models) as client:
        for _ in range(FAILURES_TO_OPEN):
            before = primary_calls()
            assert _answer(client) == "보조 모델의 답"
            assert primary_calls() > before
        before = primary_calls()
        assert _answer(client) == "보조 모델의 답"
        assert primary_calls() == before, "the first process never opened its breaker"

    # When that process is gone, the primary is well again, and a new process gets a chat
    gemini.defaults[primary] = text_reply("주 모델의 답")
    with running_agent(tmp_path / "second", _free_port(), gemini.url, redis_url, models) as client:
        answer = _answer(client)

    # Then it holds the breaker open: straight to the fallback, not one call to the primary
    assert answer == "보조 모델의 답"
    assert primary_calls() == before


def test_agent_answers_when_redis_is_not_there(tmp_path, gemini, models):
    # Given nothing listening where BALDUR_REDIS_URL points
    redis_url = f"redis://127.0.0.1:{_free_port()}/2"
    gemini.queues = {models["model"]: [call_reply("list_orders"), text_reply("주문은 4건입니다.")]}
    # When
    with running_agent(tmp_path / "agent", _free_port(), gemini.url, redis_url, models) as client:
        answer = _answer(client)
    # Then the primary model answered, with the shop's orders in its second call
    assert answer == "주문은 4건입니다."
    assert [model for model, _ in gemini.requests] == [models["model"]] * 2
    assert "delivered" in str(gemini.requests[1][1])
