"""What reaches Langfuse from a chat, and what a broken Langfuse does to it (004).

The real Langfuse SDK sends to a local receiver, and the tests read the bytes it
got. Gemini, the shop and Langfuse itself are fakes: not run against the real
ones (``process.md`` 4).
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from itertools import pairwise
from typing import Any
from unittest.mock import patch

import httpx
import langfuse
import pytest
from google.genai import types
from langchain_core.messages import AIMessage
from opentelemetry import trace as otel

from app.agent.llm import GeminiChat, LLMUnavailable
from app.service import ERROR_TEXT
from app.settings import Settings
from app.shop_client import ShopClient
from evals.fake_llm import ScriptedLLM, call, last_tool_json, say
from evals.fake_shop import PROFILE_ADDRESS, PROFILE_PHONE, SHIPPING_NAME, FakeShop, make_token
from tests.helpers import auth, chat, running_app, wait_until_answered
from tests.integration.fake_gemini import DAILY_QUOTA, FakeGemini, text_reply
from tests.integration.fake_langfuse import FakeLangfuse, Span

# Long numbers, so that finding one in what was sent is not a coincidence.
CUSTOMER = 90417733
ORDER = 88120457
ITEM = 55180923
PRODUCT = "무선 이어폰 프로"
QUESTION = "이어폰 왼쪽에서 소리가 안 나요, 반품할게요"
REASON_DETAIL = "왼쪽 유닛 무음"
ANSWER = "반품 접수를 도와드렸습니다"
ACCOUNT = {
    "refund_account_bank": "부산은행",
    "refund_account_number": "110987654321",
    "refund_account_holder": "홍예금",
}
CONTENT = [
    QUESTION, ANSWER, PRODUCT, REASON_DETAIL, str(CUSTOMER), str(ORDER), str(ITEM),
    *ACCOUNT.values(), PROFILE_ADDRESS, PROFILE_PHONE, SHIPPING_NAME, "RET2026", "반품", "주문",
]  # fmt: skip

# 004 D2: everything that may leave. A name added here is a decision, not a fix.
ALLOWED_ATTRIBUTES = {
    "session.id",
    "langfuse.internal.is_app_root",
    "langfuse.release",
    "langfuse.observation.type",
    "langfuse.observation.level",
    "langfuse.observation.status_message",
    "langfuse.observation.model.name",
    "langfuse.observation.usage_details",
    "langfuse.observation.metadata.model",
    "langfuse.observation.metadata.http_status",
}
ALLOWED_OUTER_ATTRIBUTES = {"service.name", "public_key"}
ALLOWED_NAMES = {
    "question", "retry", "confirmation", "model_call", "gemini_http", "unknown_tool",
    "list_orders", "get_order", "list_returns", "get_return", "propose_return",
}  # fmt: skip


def use_langfuse_at(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    # A new public key each time: the SDK keeps one client per key, and a second
    # app would get the first one's, already shut down.
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{uuid.uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setenv("LANGFUSE_BASE_URL", url)


@pytest.fixture
def records(monkeypatch):
    fake = FakeLangfuse()
    with fake.serve():
        use_langfuse_at(monkeypatch, fake.url)
        yield fake


def _new_shop() -> FakeShop:
    fake = FakeShop()
    fake.add_order(ORDER, CUSTOMER, "delivered", [(ITEM, PRODUCT, 1)])
    return fake


@pytest.fixture
def shop() -> FakeShop:
    return _new_shop()


def traced_app(tmp_path, llm, **options: Any):
    return running_app(tmp_path, llm, langfuse_enabled=True, **options)


def propose(messages: Any = None) -> AIMessage:
    item = {"order_item_id": ITEM, "quantity": 1}
    args = {"order_id": ORDER, "items": [item], "reason": "defective", "reason_detail": REASON_DETAIL}
    return call("propose_return", args)


async def confirm(client: httpx.AsyncClient, token: str, events: list) -> dict[str, Any]:
    proposal = next(data for name, data in events if name == "confirm_required")
    body = {"confirmation_id": proposal["confirmation_id"], "decision": "confirm", **ACCOUNT}
    path = f"/threads/{proposal['thread_id']}/confirmations"
    return (await client.post(path, json=body, headers=auth(token))).json()


def assert_only_allowed(records: FakeLangfuse, token: str, *more_content: str) -> None:
    assert records.spans  # guard: something was recorded and received
    found = [text for text in (*CONTENT, *more_content, *token.split(".")[:2]) if records.finds(text)]
    assert found == []
    assert {key for span in records.spans for key in span.attributes} <= ALLOWED_ATTRIBUTES
    assert {key for outer in records.outer_attributes for key in outer} <= ALLOWED_OUTER_ATTRIBUTES
    assert {span.name for span in records.spans} <= ALLOWED_NAMES
    # An exception's message and stack would arrive as an event; what went wrong is one class name.
    assert [span.events for span in records.spans if span.events] == []
    messages = {span.field("status_message") for span in records.spans} - {None}
    assert all(message.isascii() and message.isidentifier() for message in messages)
    assert {span.status_text for span in records.spans} <= {"", *messages}


# -- steps (D1, D4) -----------------------------------------------------------


async def test_steps_of_a_question_are_one_trace_in_the_order_they_ran(tmp_path, records, shop):
    llm = ScriptedLLM([call("list_orders"), call("get_order", {"order_id": ORDER}), say(ANSWER)])
    async with traced_app(tmp_path, llm, shop=shop, version="abc123") as (client, _):
        _, events = await chat(client, make_token(CUSTOMER), QUESTION)
    # Then one trace, the steps under the question
    *steps, question = records.spans
    assert question.name == "question" and question.parent_id == ""
    assert [s.name for s in steps] == ["model_call", "list_orders", "model_call", "get_order", "model_call"]
    assert {s.parent_id for s in steps} == {question.span_id}
    assert {s.trace_id for s in records.spans} == {question.trace_id}
    assert [s.field("type") for s in steps] == ["generation", "tool", "generation", "tool", "generation"]
    # each with its own time, one after the other, inside the question's
    times = [question.start, *(t for s in steps for t in (s.start, s.end)), question.end]
    assert times[0] > 0 and times == sorted(times)
    # and the conversation and the server version are on every one
    assert {s.attributes["session.id"] for s in records.spans} == {events[-1][1]["thread_id"]}
    assert {s.attributes["langfuse.release"] for s in records.spans} == {"abc123"}
    assert not any(s.field("level") for s in records.spans)


async def test_steps_show_which_one_was_slow(tmp_path, records, shop):
    # Given a shop that takes 0.3 s for the order list
    async def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/orders/":
            await asyncio.sleep(0.3)
        return shop._handle(request)

    slow_shop = ShopClient("http://shop.test", 5, transport=httpx.MockTransport(slow))
    async with traced_app(tmp_path, ScriptedLLM([call("list_orders"), say(ANSWER)]), shop_client=slow_shop) as (client, _):
        await chat(client, make_token(CUSTOMER), QUESTION)
    (tool,) = records.named("list_orders")
    # Windows moves the clock in steps of about 16 ms, so a little less can be shown.
    assert tool.seconds >= 0.25
    assert all(s.seconds < tool.seconds for s in records.named("model_call"))


async def test_steps_of_two_tools_in_one_reply_are_side_by_side(tmp_path, records, shop):
    both = AIMessage(content="", tool_calls=[*call("list_orders").tool_calls, *call("list_returns").tool_calls])
    async with traced_app(tmp_path, ScriptedLLM([both, say(ANSWER)]), shop=shop) as (client, _):
        await chat(client, make_token(CUSTOMER), QUESTION)
    (question,) = records.named("question")
    parents = {s.name: s.parent_id for s in records.spans if s.field("type") == "tool"}
    assert parents == {"list_orders": question.span_id, "list_returns": question.span_id}


async def test_steps_of_customers_at_the_same_time_stay_in_their_own_trace(tmp_path, records, shop):
    # Given two customers whose questions wait for each other inside the shop
    both_in = asyncio.Barrier(2)

    async def together(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/api/orders/", "/api/returns/"):
            await both_in.wait()
        return shop._handle(request)

    def reply(messages) -> AIMessage:
        if messages[-1].type == "tool":
            return say(ANSWER)
        return call("list_orders" if messages[-1].content == "주문" else "list_returns")

    shop_client = ShopClient("http://shop.test", 5, transport=httpx.MockTransport(together))
    async with traced_app(tmp_path, ScriptedLLM([reply] * 4), shop_client=shop_client) as (client, _):
        async with asyncio.timeout(10):
            answers = await asyncio.gather(
                chat(client, make_token(CUSTOMER), "주문"), chat(client, make_token(CUSTOMER + 1), "반품")
            )
    # Then each trace has its own conversation's steps only
    threads = [events[-1][1]["thread_id"] for _, events in answers]
    for thread_id, tool in zip(threads, ("list_orders", "list_returns"), strict=True):
        mine = [s for s in records.spans if s.attributes["session.id"] == thread_id]
        assert [s.name for s in mine] == ["model_call", tool, "model_call", "question"]
        assert len({s.trace_id for s in mine}) == 1


async def test_steps_of_a_retry_are_another_trace_of_the_same_conversation(tmp_path, records, shop):
    # Given Gemini down for the question and back for the first retry
    llm = ScriptedLLM([LLMUnavailable("down"), say(ANSWER)])
    token = make_token(CUSTOMER)
    async with traced_app(tmp_path, llm, shop=shop, retry_schedule_seconds=(0.05,)) as (client, _):
        _, events = await chat(client, token, QUESTION)
        thread_id = events[-1][1]["thread_id"]
        await wait_until_answered(client, token, thread_id)
    (question,), (retry,) = records.named("question"), records.named("retry")
    assert question.trace_id != retry.trace_id
    assert question.attributes["session.id"] == retry.attributes["session.id"] == thread_id
    failed, answered = records.children(question) + records.children(retry)
    assert (failed.name, failed.field("level"), failed.field("status_message")) == ("model_call", "ERROR", "LLMUnavailable")
    assert (answered.name, answered.field("level")) == ("model_call", None)


async def test_steps_of_a_confirmation_are_another_trace_and_waiting_is_not_a_failure(tmp_path, records, shop):
    token = make_token(CUSTOMER)
    async with traced_app(tmp_path, ScriptedLLM([propose()]), shop=shop) as (client, _):
        _, events = await chat(client, token, QUESTION)
        outcome = await confirm(client, token, events)
    assert outcome["kind"] == "done"
    (question,), (confirmation,) = records.named("question"), records.named("confirmation")
    assert question.trace_id != confirmation.trace_id
    assert question.attributes["session.id"] == confirmation.attributes["session.id"]
    # The proposal stopped for the customer, then ended without another model call
    _, proposed = records.children(question)
    (resumed,) = records.children(confirmation)
    assert (proposed.name, proposed.field("status_message")) == ("propose_return", "waiting")
    assert (resumed.name, resumed.field("status_message")) == ("propose_return", None)
    assert not any(s.field("level") for s in records.spans)


async def test_steps_of_a_question_cut_off_by_the_servers_stop_are_still_sent(tmp_path, records, shop):
    # Given a question waiting on the model
    asked = asyncio.Event()

    class Waiting:
        async def ainvoke(self, messages, tools):
            asked.set()
            await asyncio.Event().wait()

    async with traced_app(tmp_path, Waiting(), shop=shop) as (client, app):
        thread_id = await app.state.service.store.create_thread(CUSTOMER)
        app.state.service.start_turn(thread_id, CUSTOMER, make_token(CUSTOMER), QUESTION)
        await asyncio.wait_for(asked.wait(), 10)
    # When the server stopped, then the turn was closed before the last send
    assert [(s.name, s.field("status_message")) for s in records.spans] == [
        ("model_call", "CancelledError"),
        ("question", "CancelledError"),
    ]


# -- content (D2, D3, D9) -----------------------------------------------------


async def test_content_of_a_whole_return_is_not_sent(tmp_path, records, shop):
    # Given every read tool, a proposal, its confirmation and one more question
    token = make_token(CUSTOMER)
    llm = ScriptedLLM(
        [
            call("list_orders"),
            call("get_order", {"order_id": ORDER}),
            propose,
            call("list_returns"),
            lambda m: call("get_return", {"return_id": last_tool_json(m)[0]["id"]}),
            say(ANSWER),
        ]
    )
    async with traced_app(tmp_path, llm, shop=shop) as (client, _):
        _, events = await chat(client, token, QUESTION)
        outcome = await confirm(client, token, events)
        _, later = await chat(client, token, "제 반품 어디까지 됐나요", events[-1][1]["thread_id"])
    # Then the return was really made with that account, and every tool was recorded
    assert outcome["kind"] == "done" and shop.creates() == 1
    assert later[-2][1]["text"] == ANSWER
    tools = {s.name for s in records.spans if s.field("type") == "tool"}
    assert tools == {"list_orders", "get_order", "propose_return", "list_returns", "get_return"}
    assert_only_allowed(records, token)


def _shop_with(shop: FakeShop, path: str, answer: Callable[[httpx.Request], httpx.Response]) -> ShopClient:
    """The fake shop, except that ``path`` is answered by ``answer``."""

    def handle(request: httpx.Request) -> httpx.Response:
        return answer(request) if request.url.path == path else shop._handle(request)

    return ShopClient("http://shop.test", 1, transport=httpx.MockTransport(handle))


def _raise(error: type[httpx.TransportError]) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        raise error(f"{PRODUCT} {ORDER}", request=request)

    return answer


# The shop's own words name the product and the order, as its real messages can.
SHOP_TEXT = f"{PRODUCT}(주문 {ORDER})을 처리할 수 없습니다"


@pytest.mark.parametrize(
    ("answer", "told"),
    [
        pytest.param(lambda _: httpx.Response(401, json={"detail": SHOP_TEXT}), "unauthorized", id="401"),
        pytest.param(lambda _: httpx.Response(404, json={"detail": SHOP_TEXT}), "not_found", id="404"),
        pytest.param(lambda _: httpx.Response(400, json={"detail": SHOP_TEXT}), "rejected", id="400"),
        pytest.param(lambda _: httpx.Response(500, text=SHOP_TEXT), "shop_unavailable", id="500"),
        pytest.param(_raise(httpx.ReadTimeout), "shop_unavailable", id="timeout"),
        pytest.param(_raise(httpx.ConnectError), "shop_unavailable", id="no_connection"),
    ],
)
async def test_content_of_a_shop_error_is_not_sent(tmp_path, records, shop, answer, told):
    # Given the shop fails for the order, and the model repeats what the tool said
    token = make_token(CUSTOMER)
    shop_client = _shop_with(shop, f"/api/orders/{ORDER}/", answer)
    llm = ScriptedLLM(
        [call("get_order", {"order_id": ORDER}), lambda m: say(f"{ANSWER} {last_tool_json(m)}")]
    )
    async with traced_app(tmp_path, llm, shop_client=shop_client) as (client, _):
        _, events = await chat(client, token, QUESTION)
    # Then the error reached the model and the customer, and Langfuse has the step without it
    assert told in events[-2][1]["text"]
    (tool,) = records.named("get_order")
    # The tool answered in words, so it is not marked as failed (004, implementation record).
    assert tool.field("level") is None and tool.field("status_message") is None
    assert_only_allowed(records, token, SHOP_TEXT, "처리할 수 없습니다")


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        pytest.param(lambda _: httpx.Response(400, json={"non_field_errors": [SHOP_TEXT]}), "rejected", id="rejected"),
        pytest.param(_raise(httpx.ReadTimeout), "checking", id="timeout"),
    ],
)
async def test_content_of_a_return_the_shop_did_not_take_is_not_sent(tmp_path, records, shop, answer, kind):
    token = make_token(CUSTOMER)

    def on_post(request: httpx.Request) -> httpx.Response:
        return answer(request) if request.method == "POST" else shop._handle(request)

    shop_client = _shop_with(shop, "/api/returns/", on_post)
    async with traced_app(tmp_path, ScriptedLLM([propose()]), shop_client=shop_client) as (client, _):
        _, events = await chat(client, token, QUESTION)
        outcome = await confirm(client, token, events)
    assert outcome["kind"] == kind
    assert len(records.named("confirmation")) == 1
    assert_only_allowed(records, token, SHOP_TEXT, "처리할 수 없습니다")


async def test_content_of_an_unhandled_error_in_a_tool_is_not_sent(tmp_path, records, shop):
    # Given the shop answers 200 with a page instead of JSON, which no tool expects
    token = make_token(CUSTOMER)
    page = _shop_with(shop, f"/api/orders/{ORDER}/", lambda _: httpx.Response(200, text=SHOP_TEXT))
    async with traced_app(tmp_path, ScriptedLLM([call("get_order", {"order_id": ORDER})]), shop_client=page) as (client, _):
        _, events = await chat(client, token, QUESTION)
    assert events[-2][1]["text"] == ERROR_TEXT
    # Then the tool and the question are failed, with the error's class only
    failed = [(s.name, s.field("status_message")) for s in records.spans if s.field("level") == "ERROR"]
    assert failed == [("get_order", "JSONDecodeError"), ("question", "JSONDecodeError")]
    assert_only_allowed(records, token, SHOP_TEXT)


async def test_content_of_an_unhandled_error_in_the_model_call_is_not_sent(tmp_path, records, shop):
    token = make_token(CUSTOMER)
    error = RuntimeError(f"could not read: {QUESTION} {ORDER} {token}")
    async with traced_app(tmp_path, ScriptedLLM([error]), shop=shop) as (client, _):
        _, events = await chat(client, token, QUESTION)
    assert events[-2][1]["text"] == ERROR_TEXT
    failed = [(s.name, s.field("level"), s.field("status_message")) for s in records.spans]
    assert failed == [("model_call", "ERROR", "RuntimeError"), ("question", "ERROR", "RuntimeError")]
    assert_only_allowed(records, token)


async def test_content_in_a_tool_name_gemini_made_up_is_not_sent(tmp_path, records, shop):
    token = make_token(CUSTOMER)
    made_up = f"cancel_{ORDER}_for_{ACCOUNT['refund_account_number']}"
    async with traced_app(tmp_path, ScriptedLLM([call(made_up), say(ANSWER)]), shop=shop) as (client, _):
        await chat(client, token, QUESTION)
    (tool,) = [s for s in records.spans if s.field("type") == "tool"]
    assert (tool.name, tool.field("level")) == ("unknown_tool", "ERROR")
    assert_only_allowed(records, token, made_up)


async def test_content_in_tool_arguments_that_do_not_fit_is_not_sent(tmp_path, records, shop):
    # ToolNode's own message for bad arguments repeats them.
    token = make_token(CUSTOMER)
    llm = ScriptedLLM([call("get_order", {"order_id": PRODUCT}), say(ANSWER)])
    async with traced_app(tmp_path, llm, shop=shop) as (client, _):
        await chat(client, token, QUESTION)
    assert PRODUCT in llm.requests[1]  # guard: the message really carried it
    (tool,) = records.named("get_order")
    assert (tool.field("level"), tool.field("status_message")) == ("ERROR", None)
    assert_only_allowed(records, token)


async def test_content_other_libraries_record_is_not_sent(tmp_path, records, shop, monkeypatch):
    # Given a library that records what it sees with OpenTelemetry's global provider,
    # under a name the SDK lets through, and a server description in the environment
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", f"host.owner={SHIPPING_NAME}")
    token = make_token(CUSTOMER)

    def other_library(messages) -> AIMessage:
        with otel.get_tracer("openinference.instrumentation.other").start_as_current_span("other") as span:
            span.set_attribute("gen_ai.prompt", QUESTION)
        return say(ANSWER)

    async with traced_app(tmp_path, ScriptedLLM([other_library]), shop=shop) as (client, _):
        _, events = await chat(client, token, QUESTION)
    assert events[-2][1]["text"] == ANSWER
    assert [s.name for s in records.spans] == ["model_call", "question"]
    assert_only_allowed(records, token)


# -- fallback (D5, D6) --------------------------------------------------------


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    fake = FakeGemini()
    with fake.serve():
        yield fake


def _models() -> dict[str, str]:
    # Fresh names per test: Baldur keeps waits and breakers per name in memory.
    tag = uuid.uuid4().hex[:8]
    return {"model": f"m-{tag}", "fallback_model": f"f-{tag}"}


def _gemini_chat(fake: FakeGemini, **settings: Any) -> GeminiChat:
    options = types.HttpOptions(base_url=fake.url, api_version="v1beta")
    return GeminiChat(Settings(**settings), http_options=options)


def _http(request: Span) -> tuple[str, int | None, str | None]:
    # The SDK sends metadata as JSON text.
    status = request.field("metadata.http_status")
    return json.loads(request.field("metadata.model")), status and json.loads(status), request.field("level")


async def test_fallback_shows_both_requests_and_the_model_that_answered(tmp_path, records, shop, gemini):
    # Given the primary out of quota
    models = _models()
    gemini.queues = {models["model"]: [DAILY_QUOTA], models["fallback_model"]: [text_reply(ANSWER)]}
    token = make_token(CUSTOMER)
    async with traced_app(tmp_path, _gemini_chat(gemini, **models), shop=shop, **models) as (client, _):
        _, events = await chat(client, token, QUESTION)
    assert events[-2][1]["text"] == ANSWER
    # Then one model call with a 429 and a 200 under it
    (model_call,) = records.named("model_call")
    requests = records.children(model_call)
    assert [s.name for s in requests] == ["gemini_http", "gemini_http"]
    assert [_http(s) for s in requests] == [
        (models["model"], 429, "WARNING"),
        (models["fallback_model"], 200, None),
    ]
    # the first over before the second began
    assert requests[0].end <= requests[1].start
    # and the call itself carries the fallback's name and tokens, in fields that do not overlap
    assert model_call.field("model.name") == models["fallback_model"]
    assert json.loads(model_call.field("usage_details")) == {
        "input": 94, "input_cached_tokens": 1000, "output": 19, "output_reasoning_tokens": 51,
    }  # fmt: skip
    assert_only_allowed(records, token)


async def test_fallback_after_timeouts_shows_only_the_time_each_request_took(tmp_path, records, shop, gemini):
    # Given a primary that takes the request and never answers
    models = _models()
    gemini.silent = {models["model"]}
    gemini.queues = {models["fallback_model"]: [text_reply(ANSWER)]}
    settings = {**models, "gemini_timeout_seconds": 0.5}
    async with traced_app(tmp_path, _gemini_chat(gemini, **settings), shop=shop, **settings) as (client, _):
        _, events = await chat(client, make_token(CUSTOMER), QUESTION)
    assert events[-2][1]["text"] == ANSWER
    # Then no request runs on into the next one: what lies between them is Baldur's wait
    (model_call,) = records.named("model_call")
    requests = sorted(records.children(model_call), key=lambda s: (s.start, s.end))
    *timed_out, answered = requests
    assert timed_out and _http(answered) == (models["fallback_model"], 200, None)
    for request, following in pairwise(requests):
        assert request.end <= following.start
    for request in timed_out:
        assert _http(request) == (models["model"], None, "ERROR")
        assert "Timeout" in request.field("status_message")
        assert 0.4 < request.seconds < 1.5


async def test_fallback_after_an_answer_cut_off_shows_the_time_until_it_broke(tmp_path, records, shop, gemini):
    # Given a primary that answers 200 and then never sends the rest
    models = _models()
    gemini.stalled = {models["model"]}
    gemini.queues = {models["fallback_model"]: [text_reply(ANSWER)]}
    settings = {**models, "gemini_timeout_seconds": 0.5}
    async with traced_app(tmp_path, _gemini_chat(gemini, **settings), shop=shop, **settings) as (client, _):
        _, events = await chat(client, make_token(CUSTOMER), QUESTION)
    assert events[-2][1]["text"] == ANSWER
    # Then the wait for the rest is the request's own time, and it is not shown as a success
    (model_call,) = records.named("model_call")
    *cut_off, answered = sorted(records.children(model_call), key=lambda s: (s.start, s.end))
    assert cut_off and _http(answered) == (models["fallback_model"], 200, None)
    for request in cut_off:
        assert _http(request) == (models["model"], 200, "ERROR")
        assert "Timeout" in request.field("status_message")
        assert 0.4 < request.seconds < 1.5


# -- unavailable (D7) ---------------------------------------------------------


def _script() -> ScriptedLLM:
    return ScriptedLLM([call("list_orders"), propose(), say(ANSWER)])


async def _conversation(client: httpx.AsyncClient) -> list[Any]:
    """A question, its return confirmation and one more question, as the customer sees them."""
    token = make_token(CUSTOMER)
    _, events = await chat(client, token, QUESTION)
    outcome = await confirm(client, token, events)
    _, later = await chat(client, token, "고마워요", events[-1][1]["thread_id"])
    ids = ("thread_id", "confirmation_id")
    return [
        *((name, {k: v for k, v in data.items() if k not in ids}) for name, data in [*events, *later]),
        {k: v for k, v in outcome.items() if k not in ids},
    ]


async def _untraced_conversation(tmp_path) -> list[Any]:
    async with running_app(tmp_path / "untraced", _script(), shop=_new_shop()) as (client, _):
        return await _conversation(client)


async def test_unavailable_langfuse_changes_no_answer_and_holds_the_stop_under_5_seconds(tmp_path, monkeypatch):
    # Given a Langfuse that takes the records and never answers
    expected = await _untraced_conversation(tmp_path)
    silent = FakeLangfuse(answers=False)
    monkeypatch.setenv("LANGFUSE_FLUSH_INTERVAL", "0.05")
    with silent.serve():
        use_langfuse_at(monkeypatch, silent.url)
        async with traced_app(tmp_path / "traced", _script(), shop=_new_shop()) as (client, _):
            started = time.monotonic()
            answers = await _conversation(client)
            # When the server stops while one send is still waiting for an answer,
            # with one more question recorded behind it
            assert await asyncio.to_thread(silent.got_request.wait, 10)
            await chat(client, make_token(CUSTOMER), QUESTION)
            chat_seconds = time.monotonic() - started
            stopping = time.monotonic()
        stop_seconds = time.monotonic() - stopping
    # Then
    assert answers == expected
    assert chat_seconds < 3  # one send alone waits 3 s, so the chat waited for none
    assert stop_seconds < 5


async def test_unavailable_address_changes_no_answer_and_holds_the_stop_under_5_seconds(tmp_path, monkeypatch):
    # Given an address nobody listens on
    expected = await _untraced_conversation(tmp_path)
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        use_langfuse_at(monkeypatch, f"http://127.0.0.1:{free.getsockname()[1]}")
        async with traced_app(tmp_path / "traced", _script(), shop=_new_shop()) as (client, _):
            answers = await _conversation(client)
            stopping = time.monotonic()
        stop_seconds = time.monotonic() - stopping
    assert answers == expected
    assert stop_seconds < 5


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param([(langfuse.Langfuse, "__init__")], id="create"),
        pytest.param([(langfuse.Langfuse, "start_observation")], id="start_trace"),
        pytest.param([(langfuse.LangfuseAgent, "start_observation")], id="start_step"),
        pytest.param([(langfuse.LangfuseGeneration, "update"), (langfuse.LangfuseTool, "update")], id="update"),
        pytest.param([(langfuse.LangfuseGeneration, "end"), (langfuse.LangfuseAgent, "end")], id="end"),
        pytest.param([(langfuse.Langfuse, "shutdown")], id="stop"),
    ],
)
async def test_unavailable_sdk_that_raises_changes_no_answer(tmp_path, records, broken):
    expected = await _untraced_conversation(tmp_path)
    with ExitStack() as stack:
        mocks = [
            stack.enter_context(patch.object(cls, name, autospec=True, side_effect=RuntimeError("broken SDK")))
            for cls, name in broken
        ]
        async with traced_app(tmp_path / "traced", _script(), shop=_new_shop()) as (client, _):
            answers = await _conversation(client)
    assert all(mock.called for mock in mocks)  # guard: the broken call was really made
    assert answers == expected
