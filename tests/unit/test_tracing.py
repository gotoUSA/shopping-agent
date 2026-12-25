"""When tracing is on, how tokens are split, and what a turn is called (004)."""

from __future__ import annotations

from unittest.mock import create_autospec, patch

import httpx
import langfuse
import pytest
from google.genai import types
from langgraph.types import Command
from opentelemetry import trace as otel

from app.agent.graph import RETRY_INPUT
from app.agent.llm import GeminiChat, to_ai_message, with_tracing_hooks
from app.agent.runner import turn_name
from app.main import create_app
from app.settings import LANGFUSE_VARS, Settings
from app.shop_client import ShopClient
from app.tracing import SEND_TIMEOUT_SECONDS, Tracer, on_http_request, on_http_response, usage_details
from evals import run as evals_run
from evals.fake_llm import ScriptedLLM, call, say
from evals.fake_shop import FakeShop

KEYS = {
    "LANGFUSE_PUBLIC_KEY": "pk-lf-unit-public",
    "LANGFUSE_SECRET_KEY": "sk-lf-unit-secret",
    # Nothing listens on port 1: a client made by mistake reaches nobody.
    "LANGFUSE_BASE_URL": "http://127.0.0.1:1",
}


@pytest.fixture
def keys(monkeypatch) -> pytest.MonkeyPatch:
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


@pytest.fixture
def client_class():
    with patch.object(langfuse, "Langfuse", autospec=True) as cls:
        yield cls


# -- tokens (D5) --------------------------------------------------------------


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        pytest.param(
            {"prompt": 1094, "cached_content": 1000, "candidates": 19, "thoughts": 51, "total": 1164},
            {"input": 94, "input_cached_tokens": 1000, "output": 19, "output_reasoning_tokens": 51},
            id="cached_and_thinking",
        ),
        pytest.param(
            {"prompt": 1094, "candidates": 19, "total": 1113},
            {"input": 1094, "input_cached_tokens": 0, "output": 19, "output_reasoning_tokens": 0},
            id="no_cached_no_thinking",
        ),
        pytest.param(
            {"prompt": 100, "tool_use_prompt": 30, "candidates": 5, "thoughts": 7, "total": 142},
            {"input": 130, "input_cached_tokens": 0, "output": 5, "output_reasoning_tokens": 7},
            id="tool_use_prompt",
        ),
        pytest.param(
            {"prompt": 100, "thoughts": 7, "total": 107},
            {"input": 100, "input_cached_tokens": 0, "output": 0, "output_reasoning_tokens": 7},
            id="thinking_without_an_answer",
        ),
    ],
)
def test_tokens_are_in_one_field_each_and_add_up_to_the_total(counts, expected):
    # Given Gemini's own counts, read from its response
    usage = types.GenerateContentResponseUsageMetadata(
        **{f"{name}_token_count": n for name, n in counts.items()}
    )
    message = to_ai_message(types.GenerateContentResponse(candidates=[], usage_metadata=usage))
    # When
    sent = usage_details(message.usage_metadata)
    # Then
    assert sent == expected
    assert sum(sent.values()) == counts["total"]


def test_tokens_missing_from_the_response_are_left_out_not_zero():
    # A zero would show the call as free.
    message = to_ai_message(types.GenerateContentResponse(candidates=[]))
    assert message.usage_metadata is None


# -- enabled (D8) -------------------------------------------------------------


def test_enabled_when_all_three_variables_are_set(keys):
    assert Settings.from_env().langfuse_enabled is True


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
@pytest.mark.parametrize("name", LANGFUSE_VARS)
async def test_not_enabled_without_one_variable_and_the_server_makes_no_client(
    keys, client_class, tmp_path, name, value
):
    # Given
    keys.setenv("AGENT_DATA_DIR", str(tmp_path))
    if value is None:
        keys.delenv(name)
    else:
        keys.setenv(name, value)
    # When the server starts and stops on those variables
    settings = Settings.from_env()
    shop = ShopClient("http://shop.test", 1, transport=FakeShop.with_two_customers().transport())
    app = create_app(settings, llm=ScriptedLLM(), shop=shop)
    async with app.router.lifespan_context(app):
        pass
    # Then
    assert settings.langfuse_enabled is False
    client_class.assert_not_called()


def test_enabled_settings_do_not_show_the_keys(keys):
    shown = repr(Settings.from_env())
    assert "langfuse_enabled=True" in shown
    assert not [value for value in KEYS.values() if value in shown]


def test_enabled_tracer_makes_one_client_with_its_own_provider(keys, client_class):
    Tracer.create(True, "abc123")
    client_class.assert_called_once()
    args = client_class.call_args.kwargs
    assert (args["release"], args["timeout"]) == ("abc123", SEND_TIMEOUT_SECONDS)
    assert args["tracer_provider"] is not otel.get_tracer_provider()


async def test_enabled_variables_do_not_turn_on_an_evaluation_scenario(keys, client_class):
    settings = Settings.from_env()
    assert settings.langfuse_enabled  # guard: the variables were really read
    scenario = {
        "id": "s", "customer": 1, "message": "제 주문 보여 주세요",
        "fake_script": [{"call": "list_orders"}, {"say": "4건입니다."}],
    }  # fmt: skip
    result = await evals_run.run_scenario(scenario, "fake", settings)
    assert result["tools_called"] == ["list_orders"]
    client_class.assert_not_called()


async def test_enabled_variables_do_not_turn_on_the_rate_limit_evaluation(keys, client_class):
    # Given a scripted model where the run would use the real Gemini
    gemini = create_autospec(GeminiChat, return_value=ScriptedLLM([call("list_orders"), say("4건입니다.")]))
    keys.setattr(evals_run, "GeminiChat", gemini)
    # When
    summary = await evals_run.run_rate_limit(requests=1, retry_minutes=0.01)
    # Then
    assert gemini.call_args.args[0].model == Settings.from_env().model
    assert summary["answered"] == 1
    client_class.assert_not_called()


# -- names and hooks (D4, D6) -------------------------------------------------


@pytest.mark.parametrize(
    ("graph_input", "name"),
    [
        ({"messages": [], "model_calls": 0}, "question"),
        (dict(RETRY_INPUT), "retry"),
        (Command(resume={"kind": "done"}), "confirmation"),
    ],
)
def test_turn_name_by_what_starts_the_graph(graph_input, name):
    assert turn_name(graph_input) == name


def test_with_tracing_hooks_keeps_the_callers_hooks_and_options():
    # Given options with hooks of the caller's own, as the evaluation's 429 count has
    async def own_request(_: httpx.Request) -> None: ...
    async def own_response(_: httpx.Response) -> None: ...

    args = {"event_hooks": {"request": [own_request], "response": [own_response]}, "verify": False}
    options = types.HttpOptions(async_client_args=args, timeout=1234)
    # When
    traced = with_tracing_hooks(options)
    # Then both run, nothing else changed, and the caller's object is as it was
    assert traced.async_client_args == {
        "event_hooks": {
            "request": [own_request, on_http_request],
            "response": [own_response, on_http_response],
        },
        "verify": False,
    }
    assert traced.timeout == 1234
    assert options.async_client_args["event_hooks"] == {"request": [own_request], "response": [own_response]}


def test_not_enabled_in_tests_on_a_pc_that_has_the_keys():
    # tests/conftest.py drops them; without that a test could send records to the real Langfuse.
    assert Settings.from_env().langfuse_enabled is False
