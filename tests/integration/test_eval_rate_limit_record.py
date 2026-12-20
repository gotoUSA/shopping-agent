"""The rate_limit run's record of Gemini responses (001 success criterion on 429).

Runs the real google-genai client under Baldur's ``wrap`` against the local fake
Gemini server: faked, not run against the real Gemini (``process.md`` 4).
"""

from __future__ import annotations

import uuid
from collections import Counter

from langchain_core.messages import HumanMessage

from app.agent.llm import GeminiChat
from app.settings import Settings
from evals.run import counting_http_options
from tests.integration.fake_gemini import DAILY_QUOTA, FakeGemini, text_reply


async def test_counts_the_429_that_baldur_hides_behind_the_fallback(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    tag = uuid.uuid4().hex[:8]
    models = {"model": f"m-{tag}", "fallback_model": f"f-{tag}"}
    fake = FakeGemini()
    fake.queues = {models["model"]: [DAILY_QUOTA], models["fallback_model"]: [text_reply("네")]}
    counter: Counter[str] = Counter()
    with fake.serve():
        llm = GeminiChat(
            Settings(**models),
            http_options=counting_http_options(counter, base_url=fake.url, api_version="v1beta"),
        )
        reply = await llm.ainvoke([HumanMessage(content="안녕")], [])
    # The model call succeeded on the fallback, and the record still shows the 429
    assert reply.content == "네"
    assert counter == Counter({f"{models['model']} 429": 1, f"{models['fallback_model']} 200": 1})
