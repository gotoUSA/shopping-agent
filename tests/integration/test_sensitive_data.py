"""Refund account, customer token and personal fields stay out of Gemini, the
checkpoint and agent databases, and the logs (001 D1, D5, D17, D18).

Fake shop and scripted model: the model's input is recorded exactly as the
Gemini adapter would send it (``ScriptedLLM.requests``)."""

from __future__ import annotations

import logging

import pytest

from evals.fake_llm import ScriptedLLM, call, last_tool_json, say
from evals.fake_shop import PROFILE_ADDRESS, PROFILE_PHONE, SHIPPING_NAME, FakeShop, make_token
from tests.helpers import auth, chat, running_app

ACCOUNT_NUMBER = "110987654321"
ACCOUNT = {"refund_account_bank": "부산은행", "refund_account_number": ACCOUNT_NUMBER, "refund_account_holder": "홍예금"}
ORDER_MEMO = "문 앞에 두세요"


@pytest.fixture
async def full_flow(tmp_path, caplog):
    """Order list → order detail → proposal → confirmation → answer."""
    caplog.set_level(logging.DEBUG)
    shop = FakeShop.with_two_customers()
    llm = ScriptedLLM(
        [
            call("list_orders"),
            call("get_order", {"order_id": 101}),
            lambda m: call(
                "propose_return",
                {"order_id": 101, "items": [{"order_item_id": last_tool_json(m)["order_items"][0]["id"], "quantity": 1}], "reason": "defective"},
            ),
            say("다른 질문 있으세요?"),
        ]
    )
    token = make_token(1)
    async with running_app(tmp_path, llm, shop=shop) as (client, _):
        _, events = await chat(client, token, "101 이어폰 불량이라 반품할게요")
        proposal = next(d for n, d in events if n == "confirm_required")
        body = {"confirmation_id": proposal["confirmation_id"], "decision": "confirm", **ACCOUNT}
        reply = await client.post(f"/threads/{proposal['thread_id']}/confirmations", json=body, headers=auth(token))
        # a later turn sends the whole conversation to the model again
        await chat(client, token, "고마워요", proposal["thread_id"])
    files = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    return {"llm": llm, "token": token, "files": files, "reply": reply, "logs": caplog.text, "shop": shop}


SECRETS = [ACCOUNT_NUMBER, "홍예금", PROFILE_ADDRESS, PROFILE_PHONE, SHIPPING_NAME, ORDER_MEMO]


def test_flow_actually_submitted_the_return(full_flow):
    # Guard: the searches below mean something only if the account was really used.
    assert full_flow["reply"].json()["kind"] == "done"
    assert full_flow["shop"].returns_of(1)[-1]["account_last4"] == ACCOUNT_NUMBER[-4:]


@pytest.mark.parametrize("secret", SECRETS)
def test_secret_never_sent_to_model(full_flow, secret):
    assert len(full_flow["llm"].requests) >= 4
    assert not any(secret in request for request in full_flow["llm"].requests)


@pytest.mark.parametrize("secret", SECRETS)
def test_secret_not_in_any_sqlite_file(full_flow, secret):
    assert secret.encode() not in full_flow["files"]


def test_customer_token_not_in_files_model_input_or_logs(full_flow):
    token = full_flow["token"]
    assert token.encode() not in full_flow["files"]
    assert not any(token in request for request in full_flow["llm"].requests)
    assert token not in full_flow["logs"]


@pytest.mark.parametrize("secret", [ACCOUNT_NUMBER, PROFILE_ADDRESS, PROFILE_PHONE])
def test_secret_not_in_logs(full_flow, secret):
    assert secret not in full_flow["logs"]


def test_confirmation_reply_does_not_echo_account(full_flow):
    assert ACCOUNT_NUMBER not in full_flow["reply"].text
