"""Gemini ↔ LangChain message conversion (001 D4)."""

from __future__ import annotations

import base64

from google.genai import types
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.llm import SIGNATURES_KEY, to_ai_message, to_contents


def _response(*parts: types.Part) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)))]
    )


def test_to_contents_groups_tool_results_after_one_model_turn():
    # Given a model turn with two calls and their two results
    messages = [
        HumanMessage("주문 101, 102 알려 주세요"),
        AIMessage(
            content="",
            tool_calls=[
                {"name": "get_order", "args": {"order_id": 101}, "id": "c1"},
                {"name": "get_order", "args": {"order_id": 102}, "id": "c2"},
            ],
        ),
        ToolMessage(content='{"id": 101}', tool_call_id="c1", name="get_order"),
        ToolMessage(content='{"id": 102}', tool_call_id="c2", name="get_order"),
    ]
    # When
    contents = to_contents(messages)
    # Then both results go back in one user turn, in order, pointing at their calls
    assert [c.role for c in contents] == ["user", "model", "user"]
    responses = [p.function_response for p in contents[2].parts]
    assert [(r.id, r.name, r.response) for r in responses] == [
        ("c1", "get_order", {"result": '{"id": 101}'}),
        ("c2", "get_order", {"result": '{"id": 102}'}),
    ]
    calls = [p.function_call for p in contents[1].parts]
    assert [(c.id, c.args) for c in calls] == [("c1", {"order_id": 101}), ("c2", {"order_id": 102})]


def test_to_ai_message_fills_missing_call_id_and_drops_thought_text():
    response = _response(
        types.Part(text="생각 중", thought=True),
        types.Part(text="확인해 볼게요."),
        types.Part(function_call=types.FunctionCall(name="list_orders", args={})),
    )
    message = to_ai_message(response)
    assert message.content == "확인해 볼게요."
    (call,) = message.tool_calls
    assert call["name"] == "list_orders" and call["args"] == {}
    assert call["id"].startswith("call_")


def test_thought_signature_survives_the_round_trip():
    # Given Gemini signs its function call
    signature = b"\x00\x01signed\xff"
    response = _response(
        types.Part(function_call=types.FunctionCall(id="g1", name="get_order", args={"order_id": 7}), thought_signature=signature)
    )
    # When the reply is stored as an AIMessage and sent back
    message = to_ai_message(response)
    sent = to_contents([HumanMessage("q"), message])
    # Then the stored form is text (checkpointer-safe) and the same bytes go back
    assert message.additional_kwargs[SIGNATURES_KEY] == {"g1": base64.b64encode(signature).decode()}
    assert sent[1].parts[0].thought_signature == signature


def test_to_ai_message_without_candidates_is_an_empty_reply():
    message = to_ai_message(types.GenerateContentResponse(candidates=[]))
    assert message.content == "" and message.tool_calls == []


def test_to_ai_message_keeps_the_model_that_answered():
    # Given a reply from the fallback model
    response = _response(types.Part(text="확인했어요."))
    response.model_version = "gemini-3.5-flash-lite"
    # When
    message = to_ai_message(response)
    sent = to_contents([HumanMessage("q"), message])
    # Then the evaluation can see which model answered, and nothing extra goes back to Gemini
    assert message.response_metadata["model_version"] == "gemini-3.5-flash-lite"
    assert [p.text for p in sent[1].parts] == ["확인했어요."]
