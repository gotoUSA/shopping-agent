"""Step times and token counts sent to Langfuse: the only module that calls it (004).

One customer question is one trace; under it, each Gemini call (with the HTTP
requests Baldur made for it) and each tool, in the order they ran.

What leaves this server is an allow list (004 D2): step, tool and model names,
start and end times, token counts, HTTP status codes, ok/failed with the
exception's class name, the thread id and the server version. No function here
takes a message, a tool's arguments or result, or an exception's text, so a
caller has nowhere to pass content. Observations are opened with
``start_observation`` and closed in ``finally``: ``start_as_current_observation``
would attach the exception message and stack, and ``interrupt`` is an exception
that carries the whole return proposal (004 D3).

Recording never fails or delays a chat (004 D7): an error in here ends as one
log line, and the SDK sends from its own thread.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Literal

from langchain_core.messages.ai import UsageMetadata
from langgraph.errors import GraphInterrupt

if TYPE_CHECKING:
    from langfuse import Langfuse

logger = logging.getLogger(__name__)

# 004 D7: seconds one send may take, and the most the server's stop waits for
# the last one. The second is longer because a send already running when the
# server stops is finished first.
SEND_TIMEOUT_SECONDS = 3
STOP_WAIT_SECONDS = 4.0
SERVICE_NAME = "shopping-agent"
MODEL_CALL = "model_call"
GEMINI_HTTP = "gemini_http"
# Gemini writes the name of the tool it wants; one that does not exist could be any text.
UNKNOWN_TOOL = "unknown_tool"

TurnName = Literal["question", "retry", "confirmation"]


@contextmanager
def _never_raises() -> Iterator[None]:
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - recording must not break the chat
        logger.warning("tracing failed: %s", type(exc).__name__)


class Step:
    """One open Langfuse observation, or nothing when tracing is off or broken."""

    def __init__(self, observation: Any = None, thread_id: str = "") -> None:
        self._observation = observation
        self._thread_id = thread_id
        self._requests: list[_HttpRequest] = []

    @property
    def recording(self) -> bool:
        return self._observation is not None

    def child(self, name: str, as_type: str, **fields: Any) -> Step:
        if not self.recording:
            return Step()
        return _open(self._observation, name, as_type, self._thread_id, **fields)

    def http_request(self, model: str) -> _HttpRequest:
        request = _HttpRequest(self.child(GEMINI_HTTP, "span", metadata={"model": model}))
        self._requests.append(request)
        return request

    def answered(self, model: str | None, usage: UsageMetadata | None) -> None:
        """The model that answered, which is the fallback after a fallback, and its tokens."""
        with _never_raises():
            self._update(model=model, usage_details=usage_details(usage) if usage else None)

    def waiting(self) -> None:
        """Stopped for the customer's confirmation: not a failure."""
        with _never_raises():
            self._update(status_message="waiting")

    def failed(self, error: str | None = None) -> None:
        """``error`` is an exception's class name, never its text."""
        with _never_raises():
            self._update(level="ERROR", status_message=error)

    def http_status(self, status: int) -> None:
        with _never_raises():
            self._update(
                metadata={"http_status": status}, level="WARNING" if status >= 400 else None
            )

    def end(self, end_time: int | None = None) -> None:
        for request in self._requests:
            request.close()
        with _never_raises():
            if self.recording:
                self._observation.end(end_time=end_time)

    def _update(self, **fields: Any) -> None:
        if self.recording:
            self._observation.update(**fields)


class _HttpRequest:
    """One HTTP request to Gemini.

    httpx calls the response hook only when a response came, and before its body
    is read, so the end, a timeout or a broken connection is taken from the
    transport's own events. A failure is kept, not closed at once: the server may
    answer before it has read the whole request, which fails the send and still
    brings a response.
    """

    def __init__(self, step: Step) -> None:
        self._step = step
        self._open = True
        self._responded = False
        self._failed_at: int | None = None
        self._error: str | None = None

    async def on_transport_event(self, event: str, info: dict[str, Any]) -> None:
        if not self._open:
            return
        if event.endswith(".failed"):
            self._failed_at = time.time_ns()
            self._error = type(info.get("exception")).__name__
        elif event.endswith(".receive_response_body.complete"):
            self.close()

    def responded(self, status: int) -> None:
        self._responded = True
        self._failed_at = self._error = None  # of the send, which the answer makes up for
        self._step.http_status(status)

    def close(self) -> None:
        if self._open:
            self._open = False
            if self._error or not self._responded:
                self._step.failed(self._error)
            self._step.end(self._failed_at)


# The step the running code belongs to. asyncio copies it into the tasks
# LangGraph starts, so the graph's nodes and the HTTP hooks find their parent.
_current: ContextVar[Step | None] = ContextVar("tracing_step", default=None)


def _open(parent: Any, name: str, as_type: str, thread_id: str, **fields: Any) -> Step:
    """``parent`` is the Langfuse client (a new trace) or an observation."""
    with _never_raises():
        from langfuse import propagate_attributes

        # The SDK takes the session only from the context. Every observation gets
        # it: Langfuse adds up a conversation's cost over those that carry it.
        with propagate_attributes(session_id=thread_id):
            return Step(
                parent.start_observation(name=name, as_type=as_type, **fields), thread_id
            )
    return Step()


@contextmanager
def _running(step: Step) -> Iterator[Step]:
    token = _current.set(step)
    try:
        yield step
    except GraphInterrupt:
        step.waiting()
        raise
    except BaseException as exc:
        step.failed(type(exc).__name__)
        raise
    finally:
        _current.reset(token)
        step.end()


@contextmanager
def _child(name: str, as_type: str) -> Iterator[Step]:
    parent = _current.get()
    with _running(parent.child(name, as_type) if parent else Step()) as step:
        yield step


@contextmanager
def model_call() -> Iterator[Step]:
    """One model call as the graph sees it: Baldur's waits and the fallback included."""
    with _child(MODEL_CALL, "generation") as step:
        yield step


@contextmanager
def tool_call(name: str | None) -> Iterator[Step]:
    """``name`` is a registered tool's, None when Gemini asked for one that does not exist."""
    with _child(name or UNKNOWN_TOOL, "tool") as step:
        yield step


def usage_details(usage: UsageMetadata) -> dict[str, int]:
    """Langfuse prices each field on its own, so no token may be in two of them
    (004 D5). LangChain counts cached tokens in the input and thinking in the output."""
    cached = usage.get("input_token_details", {}).get("cache_read", 0)
    reasoning = usage.get("output_token_details", {}).get("reasoning", 0)
    return {
        "input": usage["input_tokens"] - cached,
        "input_cached_tokens": cached,
        "output": usage["output_tokens"] - reasoning,
        "output_reasoning_tokens": reasoning,
    }


def gemini_model(request: Any) -> str:
    # .../models/gemini-3.6-flash:generateContent -> gemini-3.6-flash
    return request.url.path.rsplit("/", 1)[-1].split(":")[0]


async def on_http_request(request: Any) -> None:
    """httpx request hook on the Gemini client (004 D6)."""
    step = _current.get()
    if step is None or not step.recording:
        return
    with _never_raises():
        http = step.http_request(gemini_model(request))
        request.extensions = {
            **request.extensions,
            "trace": http.on_transport_event,
            "tracing_request": http,
        }


async def on_http_response(response: Any) -> None:
    """httpx response hook on the Gemini client (004 D6)."""
    with _never_raises():
        http = response.request.extensions.get("tracing_request")
        if http is not None:
            http.responded(response.status_code)


class Tracer:
    """Starts a trace per turn. Without a client every step records nothing."""

    def __init__(self, client: Langfuse | None = None) -> None:
        self._client = client

    @classmethod
    def create(cls, enabled: bool, version: str) -> Tracer:
        """``enabled``: the three LANGFUSE_ variables are set (004 D8); the SDK reads them itself."""
        if not enabled:
            return cls()
        with _never_raises():
            from langfuse import Langfuse
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider

            # 004 D9: a provider of its own, so no other library's spans are sent.
            # Resource() and not Resource.create(), which adds what it finds in the environment.
            provider = TracerProvider(
                resource=Resource({"service.name": SERVICE_NAME}), shutdown_on_exit=False
            )
            return cls(
                Langfuse(
                    release=version, timeout=SEND_TIMEOUT_SECONDS, tracer_provider=provider
                )
            )
        return cls()

    @contextmanager
    def turn(self, name: TurnName, thread_id: str) -> Iterator[Step]:
        step = _open(self._client, name, "agent", thread_id) if self._client else Step()
        with _running(step):
            yield step

    async def close(self) -> None:
        """Send what is left, for at most ``STOP_WAIT_SECONDS``; the rest is lost."""
        client = self._client
        if client is None:
            return

        def shutdown() -> None:
            with _never_raises():
                client.shutdown()

        # A daemon thread: one still waiting on Langfuse must not hold the process.
        thread = threading.Thread(target=shutdown, name="tracing-shutdown", daemon=True)
        thread.start()
        await asyncio.to_thread(thread.join, STOP_WAIT_SECONDS)
        if thread.is_alive():
            logger.warning("tracing: Langfuse did not answer, the last records are lost")
