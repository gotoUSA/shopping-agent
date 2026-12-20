"""A proposal leaves the thread waiting on its confirmation, and the confirmation
resumes the graph with the submission's outcome (001 D1, D12, D20)."""

from __future__ import annotations

from langchain_core.messages import AIMessage, ToolMessage

from app.agent.tools import PROPOSE_RETURN
from evals.fake_llm import ScriptedLLM, call, say
from evals.fake_shop import FakeShop, make_token
from tests.helpers import auth, chat, running_app

PROPOSE = {"order_id": 101, "items": [{"order_item_id": 1001, "quantity": 1}], "reason": "defective"}
ACCOUNT = {"refund_account_bank": "부산은행", "refund_account_number": "110987654321", "refund_account_holder": "고객"}


def _confirm(proposal: dict, decision: str = "confirm") -> tuple[str, dict]:
    body = {"confirmation_id": proposal["confirmation_id"], "decision": decision}
    if decision == "confirm":
        body.update(ACCOUNT)
    return f"/threads/{proposal['thread_id']}/confirmations", body


async def test_proposal_leaves_thread_waiting_on_that_confirmation(tmp_path):
    # Regression: the runner used to leave the stream at the interrupt event,
    # before LangGraph saved the interrupted checkpoint.
    async with running_app(tmp_path, ScriptedLLM([call(PROPOSE_RETURN, PROPOSE)])) as (client, app):
        _, events = await chat(client, make_token(1), "101 반품")
        proposal = next(d for n, d in events if n == "confirm_required")
        assert await app.state.service._waiting_on(proposal["thread_id"], proposal["confirmation_id"])


async def test_confirmation_resumes_graph_with_outcome_and_answers_without_model(tmp_path):
    llm = ScriptedLLM([call(PROPOSE_RETURN, PROPOSE), say("또 도와드릴까요?")])
    token = make_token(1)
    async with running_app(tmp_path, llm) as (client, app):
        _, events = await chat(client, token, "101 반품")
        proposal = next(d for n, d in events if n == "confirm_required")
        path, body = _confirm(proposal)
        reply = (await client.post(path, json=body, headers=auth(token))).json()
        runner = app.state.service.runner
        state = await runner.graph.aget_state(runner.config(proposal["thread_id"]))
    # The tool's result is the outcome, the answer is its message, no model call was spent
    tool, answer = state.values["messages"][-2:]
    assert isinstance(tool, ToolMessage) and tool.name == PROPOSE_RETURN and '"kind": "done"' in tool.content
    assert isinstance(answer, AIMessage) and answer.content == reply["message"]
    assert state.interrupts == () and len(llm.requests) == 1


async def test_cancel_resumes_graph_and_sends_nothing(tmp_path):
    shop = FakeShop.with_two_customers()
    token = make_token(1)
    async with running_app(tmp_path, ScriptedLLM([call(PROPOSE_RETURN, PROPOSE)]), shop=shop) as (client, app):
        _, events = await chat(client, token, "101 반품")
        proposal = next(d for n, d in events if n == "confirm_required")
        path, body = _confirm(proposal, "cancel")
        reply = (await client.post(path, json=body, headers=auth(token))).json()
        waiting = await app.state.service._waiting_on(proposal["thread_id"], proposal["confirmation_id"])
    assert reply["kind"] == "cancelled"
    assert shop.creates() == 0
    assert not waiting


async def test_checking_then_resent_confirmation_adds_the_new_result_once(tmp_path):
    # Given the first try ends "checking" (POST timed out after creating, list down)
    shop = FakeShop.with_two_customers()
    token = make_token(1)
    async with running_app(tmp_path, ScriptedLLM([call(PROPOSE_RETURN, PROPOSE)]), shop=shop, shop_timeout_seconds=0.3) as (client, _):
        _, events = await chat(client, token, "101 반품")
        proposal = next(d for n, d in events if n == "confirm_required")
        # failures set after the proposal: its returnability check also lists returns
        shop.create_failures = ["timeout_after_create"]
        shop.list_failures = ["500"]
        path, body = _confirm(proposal)
        first = (await client.post(path, json=body, headers=auth(token))).json()
        # When the customer resends twice (001 D12)
        second = (await client.post(path, json=body, headers=auth(token))).json()
        third = (await client.post(path, json=body, headers=auth(token))).json()
        messages = (await client.get(f"/threads/{proposal['thread_id']}/messages", headers=auth(token))).json()["messages"]
    # Then the new result is told once, and the shop got a single POST
    assert (first["kind"], second["kind"], third["kind"]) == ("checking", "done", "done")
    assert [m["content"] for m in messages].count(second["message"]) == 1
    assert shop.creates() == 1


async def test_expired_token_on_confirm_keeps_proposal_open(tmp_path):
    shop = FakeShop.with_two_customers()
    token = make_token(1)
    async with running_app(tmp_path, ScriptedLLM([call(PROPOSE_RETURN, PROPOSE)]), shop=shop) as (client, app):
        _, events = await chat(client, token, "101 반품")
        proposal = next(d for n, d in events if n == "confirm_required")
        # The token expires between the proposal and the click
        shop.revoked.add(token)
        path, body = _confirm(proposal)
        r = await client.post(path, json=body, headers=auth(token))
        still_waiting = await app.state.service._waiting_on(proposal["thread_id"], proposal["confirmation_id"])
        # With a fresh login the same confirmation goes through
        fresh = make_token(1)
        retry = (await client.post(path, json=body, headers=auth(fresh))).json()
    assert r.status_code == 401
    assert still_waiting
    assert retry["kind"] == "done" and shop.creates() == 1
