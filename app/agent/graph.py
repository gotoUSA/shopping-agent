"""The LangGraph graph: model → tools → model, and a return proposal that stops for the customer.

    START → agent ─(tool calls)→ tools ─(a propose_return result)→ finish_return → END
              ↑                    │
              └────(read results)──┘
    agent ─(no tool calls)→ END

``propose_return`` stops the run with ``interrupt`` inside the tool node; the
confirmation API resumes it with the submission's outcome. The answer after a
confirmation is written by ``finish_return`` from that outcome, without another
Gemini call: the customer learns the result even when Gemini is down, and the
call does not count against the per-message limit (001 D15, D20).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langgraph.types import Command

from app.agent.llm import ChatModel, LLMUnavailable
from app.agent.tools import ALL_TOOLS, ONE_AT_A_TIME, PROPOSE_RETURN, AgentContext
from app.tracing import model_call, tool_call

LIMIT_MESSAGE = (
    "요청을 처리하지 못했습니다. 질문을 조금 더 구체적으로 다시 보내 주세요."
)
# Added to the answer after a confirmation when the same reply also asked for
# another return, which propose_return held back (001 D32).
HELD_BACK_NOTE = "함께 요청하신 다른 반품은 다시 요청해 주세요."
# Input that starts a background retry: the agent node runs again on the saved
# conversation, keeping this message's call count (001 D31).
RETRY_INPUT = {"llm_failed": False}


class AgentState(MessagesState):
    # Gemini calls made for the current customer message, failed ones included (001 D15, D31).
    model_calls: int
    # The last agent step's Gemini call failed; the runner raises LLMUnavailable.
    llm_failed: bool


def build_graph(llm: ChatModel, max_model_calls: int) -> StateGraph:
    async def agent(
        state: AgentState, runtime: Runtime[AgentContext]
    ) -> dict[str, Any]:
        calls = state.get("model_calls", 0)
        if calls >= max_model_calls:
            return {"messages": [AIMessage(content=LIMIT_MESSAGE)], "llm_failed": False}
        try:
            with model_call() as step:
                reply = await llm.ainvoke(state["messages"], ALL_TOOLS)
                step.answered(
                    reply.response_metadata.get("model_version"), reply.usage_metadata
                )
        except LLMUnavailable:
            # Counted and saved, so retries cannot go past the limit (001 D31).
            return {"model_calls": calls + 1, "llm_failed": True}
        return {"messages": [reply], "model_calls": calls + 1, "llm_failed": False}

    def finish_return(state: AgentState) -> dict[str, Any]:
        outcome = _latest_proposal_outcome(state)
        message = (outcome or {}).get("message") or (outcome or {}).get("error_message")
        if message and _held_back(state):
            message = f"{message} {HELD_BACK_NOTE}"
        return {"messages": [AIMessage(content=message or LIMIT_MESSAGE)]}

    def after_agent(state: AgentState) -> str:
        if state.get("llm_failed"):
            return END
        last = state["messages"][-1]
        return "tools" if isinstance(last, AIMessage) and last.tool_calls else END

    def after_tools(state: AgentState) -> str:
        outcome = _latest_proposal_outcome(state)
        return "finish_return" if outcome is not None and "kind" in outcome else "agent"

    graph = StateGraph(AgentState, context_schema=AgentContext)
    graph.add_node("agent", agent)
    graph.add_node("tools", ToolNode(ALL_TOOLS, awrap_tool_call=_traced_tool))
    graph.add_node("finish_return", finish_return)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", after_agent, ["tools", END])
    graph.add_conditional_edges("tools", after_tools, ["finish_return", "agent"])
    graph.add_edge("finish_return", END)
    return graph


async def _traced_tool(
    request: ToolCallRequest,
    execute: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
) -> ToolMessage | Command:
    with tool_call(request.tool.name if request.tool else None) as step:
        result = await execute(request)
        # ToolNode turns bad arguments into an error message instead of raising.
        if isinstance(result, ToolMessage) and result.status == "error":
            step.failed()
        return result


def _proposal_results(state: AgentState) -> list[dict[str, Any]]:
    """The propose_return results among the tool messages after the last model turn."""
    results: list[dict[str, Any]] = []
    for message in reversed(state["messages"]):
        if not isinstance(message, ToolMessage):
            break
        if message.name == PROPOSE_RETURN:
            try:
                data = json.loads(str(message.content))
            except ValueError:
                continue
            if isinstance(data, dict):
                results.append(data)
    return results


def _latest_proposal_outcome(state: AgentState) -> dict[str, Any] | None:
    """The confirmation's outcome if one came back, else the last proposal result."""
    results = _proposal_results(state)
    return next((r for r in results if "kind" in r), results[0] if results else None)


def _held_back(state: AgentState) -> bool:
    return any(r.get("error") == ONE_AT_A_TIME for r in _proposal_results(state))
