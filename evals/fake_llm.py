"""A model that answers from a script, for CI and tests (001 D9).

Each step is an ``AIMessage``, a callable that builds one from the messages so
far (to use ids it read from a tool result), or an exception to raise. Every
call's messages are recorded as text, so a test can search what would have been
sent to Gemini.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.tools import BaseTool

from app.agent.llm import to_contents

Step = AIMessage | BaseException | Callable[[Sequence[BaseMessage]], AIMessage]


def call(name: str, args: dict[str, Any] | None = None, call_id: str | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args or {}, "id": call_id or f"call_{name}", "type": "tool_call"}],
    )


def say(text: str) -> AIMessage:
    return AIMessage(content=text)


def last_tool_json(messages: Sequence[BaseMessage]) -> Any:
    for message in reversed(messages):
        if isinstance(message, ToolMessage):
            return json.loads(str(message.content))
    raise LookupError("no tool result yet")


class ScriptedLLM:
    def __init__(self, steps: Sequence[Step] = ()) -> None:
        self.steps: list[Step] = list(steps)
        self.requests: list[str] = []

    def push(self, *steps: Step) -> None:
        self.steps.extend(steps)

    async def ainvoke(self, messages: Sequence[BaseMessage], tools: Sequence[BaseTool]) -> AIMessage:
        # Record exactly what the Gemini adapter would send.
        contents = to_contents(messages)
        self.requests.append(json.dumps([c.model_dump(mode="json") for c in contents], ensure_ascii=False))
        if not self.steps:
            return say("(script ended)")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        if callable(step) and not isinstance(step, AIMessage):
            return step(messages)
        return step
