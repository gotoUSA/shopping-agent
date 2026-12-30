"""Running one turn of the graph and turning its progress into events (001 D7).

Every answer the customer should see is also written to the messages table,
so a client that lost the stream, or a request answered later by the retry
worker, reads it from ``GET /threads/{id}/messages``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from app.agent.llm import LLMUnavailable
from app.agent.tools import PROPOSE_RETURN, STEP_LABELS, AgentContext
from app.shop_client import ShopClient
from app.store import Store
from app.tracing import Tracer, TurnName


@dataclass
class Event:
    name: str
    data: dict[str, Any] = field(default_factory=dict)


Emit = Callable[[Event], Awaitable[None]]


class EmptyReply(Exception):
    """The graph ended without anything for the customer (Gemini answered with
    no text and no tool call). The caller tells the customer it failed (001 D3)."""


async def discard(_: Event) -> None:
    return None


def turn_name(graph_input: Any) -> TurnName:
    if isinstance(graph_input, Command):
        return "confirmation"
    return "question" if "messages" in graph_input else "retry"


def confirm_text(payload: dict[str, Any]) -> str:
    proposal = payload["proposal"]
    items = ", ".join(
        f"{i['product_name']} {i['quantity']}개" for i in proposal["items"]
    )
    return (
        f"주문 {proposal['order_id']}의 {items}을(를) 반품(환불) 신청할까요? "
        f"사유: {proposal['reason_display']}. 환불 계좌를 입력하고 확인해 주세요."
    )


def other_answer(message: AIMessage) -> str:
    """The answer to what the customer asked besides the return (005 D3). The
    model leaves it in the proposal's arguments: it rarely writes text next to
    a tool call."""
    for call in message.tool_calls:
        if call["name"] == PROPOSE_RETURN:
            return str(call["args"].get("other_answer") or "").strip()
    return ""


class TurnRunner:
    def __init__(
        self,
        graph: CompiledStateGraph,
        store: Store,
        shop: ShopClient,
        tracer: Tracer,
    ) -> None:
        self.graph = graph
        self._store = store
        self._shop = shop
        self._tracer = tracer

    def config(self, thread_id: str) -> dict[str, Any]:
        # Only the thread id goes into config: config is written to the checkpoint file (001 D18).
        return {"configurable": {"thread_id": thread_id}}

    def context(self, token: str, customer_id: int, thread_id: str) -> AgentContext:
        return AgentContext(token, customer_id, thread_id, self._shop, self._store)

    async def run(
        self,
        graph_input: Any,
        thread_id: str,
        token: str,
        customer_id: int,
        emit: Emit = discard,
    ) -> str:
        """Run until the graph ends or stops for a confirmation.

        Returns ``answered`` or ``confirm``. Raises what the graph raises,
        ``LLMUnavailable`` included, and ``EmptyReply`` when the run gave the
        customer nothing to read.

        The stream is always read to its end: leaving it at the interrupt
        event would close the run before LangGraph has saved the interrupted
        checkpoint, and a confirmation arriving next would find nothing to
        resume (found by /test 4, 2026-12-20).
        """
        with self._tracer.turn(turn_name(graph_input), thread_id):
            return await self._run(graph_input, thread_id, token, customer_id, emit)

    async def _run(
        self,
        graph_input: Any,
        thread_id: str,
        token: str,
        customer_id: int,
        emit: Emit,
    ) -> str:
        outcome = "answered"
        said = False
        llm_failed = False
        beside_proposal = ""
        async for update in self.graph.astream(
            graph_input,
            self.config(thread_id),
            context=self.context(token, customer_id, thread_id),
            stream_mode="updates",
        ):
            for node, value in update.items():
                if node == "__interrupt__":
                    for interrupt in value:
                        payload = dict(interrupt.value)
                        if beside_proposal:
                            await self._store.add_message(
                                thread_id, "assistant", "text", beside_proposal
                            )
                            await emit(Event("message", {"text": beside_proposal}))
                        text = confirm_text(payload)
                        await self._store.add_message(
                            thread_id, "assistant", "confirm_required", text, payload
                        )
                        await emit(Event("confirm_required", {"text": text, **payload}))
                        said = True
                    outcome = "confirm"
                    continue
                if node == "agent" and (value or {}).get("llm_failed"):
                    llm_failed = True
                for message in (value or {}).get("messages", []):
                    if not isinstance(message, AIMessage):
                        continue
                    if message.tool_calls:
                        # Text written next to tool calls (the answer to another
                        # request in the same message) reaches the customer too:
                        # a proposal ends the turn at its interrupt (001 D29).
                        if message.content:
                            text = str(message.content)
                            await self._store.add_message(
                                thread_id, "assistant", "text", text
                            )
                            await emit(Event("message", {"text": text}))
                            said = True
                        # Shown only if the proposal reaches the confirmation screen.
                        beside_proposal = "" if message.content else other_answer(message)
                        for call in message.tool_calls:
                            label = STEP_LABELS.get(call["name"], call["name"])
                            await emit(
                                Event("step", {"tool": call["name"], "label": label})
                            )
                    elif message.content:
                        text = str(message.content)
                        await self._store.add_message(
                            thread_id, "assistant", "text", text
                        )
                        await emit(Event("message", {"text": text}))
                        said = True
        if llm_failed:
            raise LLMUnavailable(thread_id)
        if not said:
            raise EmptyReply(thread_id)
        return outcome
