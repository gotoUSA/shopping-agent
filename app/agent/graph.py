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
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.runtime import Runtime

from app.agent.llm import ChatModel
from app.agent.tools import ALL_TOOLS, PROPOSE_RETURN, AgentContext

LIMIT_MESSAGE = (
    "요청을 처리하지 못했습니다. 질문을 조금 더 구체적으로 다시 보내 주세요."
)


class AgentState(MessagesState):
    # Gemini calls made for the current customer message (001 D15).
    model_calls: int


def build_graph(llm: ChatModel, max_model_calls: int) -> StateGraph:
    async def agent(
        state: AgentState, runtime: Runtime[AgentContext]
    ) -> dict[str, Any]:
        calls = state.get("model_calls", 0)
        if calls >= max_model_calls:
            return {"messages": [AIMessage(content=LIMIT_MESSAGE)]}
        reply = await llm.ainvoke(state["messages"], ALL_TOOLS)
        return {"messages": [reply], "model_calls": calls + 1}

    def finish_return(state: AgentState) -> dict[str, Any]:
        outcome = _latest_proposal_outcome(state)
        message = (outcome or {}).get("message") or (outcome or {}).get("error_message")
        return {"messages": [AIMessage(content=message or LIMIT_MESSAGE)]}

    def after_agent(state: AgentState) -> str:
        last = state["messages"][-1]
        return "tools" if isinstance(last, AIMessage) and last.tool_calls else END

    def after_tools(state: AgentState) -> str:
        outcome = _latest_proposal_outcome(state)
        return "finish_return" if outcome is not None and "kind" in outcome else "agent"

    graph = StateGraph(AgentState, context_schema=AgentContext)
    graph.add_node("agent", agent)
    graph.add_node("tools", ToolNode(ALL_TOOLS))
    graph.add_node("finish_return", finish_return)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", after_agent, ["tools", END])
    graph.add_conditional_edges("tools", after_tools, ["finish_return", "agent"])
    graph.add_edge("finish_return", END)
    return graph


def _latest_proposal_outcome(state: AgentState) -> dict[str, Any] | None:
    """The propose_return result among the tool messages after the last model turn."""
    for message in reversed(state["messages"]):
        if not isinstance(message, ToolMessage):
            return None
        if message.name == PROPOSE_RETURN:
            try:
                data = json.loads(str(message.content))
            except ValueError:
                return None
            return data if isinstance(data, dict) else None
    return None
