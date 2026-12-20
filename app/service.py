"""What the HTTP layer calls: a chat turn, a confirmation, and the bookkeeping around them.

One turn runs at a time per thread (an in-process lock). A turn runs in its own
task and writes its answers to the messages table, so a customer who drops the
stream still finds the answer with ``GET /threads/{id}/messages``.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command

from app.agent.llm import LLMUnavailable
from app.agent.runner import Event, TurnRunner
from app.auth import token_expiry
from app.retry_worker import RetryWorker
from app.returns.submit import OUTCOME_CANCELLED, ReturnSubmitter, SubmitOutcome, outcome_from_row
from app.store import Confirmation, Store

logger = logging.getLogger(__name__)

DELAYED_TEXT = "지금은 답변을 만들 수 없어 잠시 뒤 다시 시도합니다. 답이 준비되면 이 대화에 남겨 드립니다."
ERROR_TEXT = "요청을 처리하는 중 오류가 났습니다. 다시 보내 주세요."
BUSY_TEXT = "이전 요청을 처리하는 중입니다. 답을 받은 뒤 다시 보내 주세요."


class ThreadBusy(Exception):
    pass


class ProposalOpen(ThreadBusy):
    """The thread waits on a return confirmation (001 D33)."""


class ChatService:
    def __init__(
        self,
        store: Store,
        runner: TurnRunner,
        submitter: ReturnSubmitter,
        retry_schedule_seconds: tuple[float, ...],
    ) -> None:
        self.store = store
        self.runner = runner
        self._submitter = submitter
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.retry = RetryWorker(store, runner, retry_schedule_seconds, self.lock)
        self._turns: set[asyncio.Task[None]] = set()
        # Threads whose turn was started but has not taken the lock yet: set
        # and checked without an await, so a second request cannot slip in.
        self._starting: set[str] = set()

    def lock(self, thread_id: str) -> asyncio.Lock:
        return self._locks[thread_id]

    async def check_free(self, thread_id: str) -> None:
        """409 for a thread with a turn running, a request waiting on Gemini,
        or a return proposal waiting on the customer (001 D21, D33)."""
        if self.lock(thread_id).locked() or await self.store.pending_for_thread(
            thread_id
        ):
            raise ThreadBusy(thread_id)
        state = await self.runner.graph.aget_state(self.runner.config(thread_id))
        if state.interrupts:
            raise ProposalOpen(thread_id)

    def start_turn(
        self, thread_id: str, customer_id: int, token: str, text: str
    ) -> asyncio.Queue[Event | None]:
        """Raises ``ThreadBusy`` if the thread has a turn starting or running."""
        if thread_id in self._starting or self.lock(thread_id).locked():
            raise ThreadBusy(thread_id)
        self._starting.add(thread_id)
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        task = asyncio.create_task(
            self._turn(queue, thread_id, customer_id, token, text)
        )
        self._turns.add(task)
        task.add_done_callback(self._turns.discard)
        return queue

    async def _turn(
        self,
        queue: asyncio.Queue[Event | None],
        thread_id: str,
        customer_id: int,
        token: str,
        text: str,
    ) -> None:
        async def emit(event: Event) -> None:
            event.data.setdefault("thread_id", thread_id)
            await queue.put(event)

        try:
            lock = self.lock(thread_id)
            if lock.locked():
                await emit(Event("error", {"text": BUSY_TEXT}))
                return
            async with lock:
                self._starting.discard(thread_id)
                await self.store.add_message(thread_id, "customer", "text", text)
                try:
                    await self.runner.run(
                        {"messages": [HumanMessage(content=text)], "model_calls": 0},
                        thread_id,
                        token,
                        customer_id,
                        emit,
                    )
                except LLMUnavailable:
                    pending_id = await self.store.add_pending(
                        thread_id, customer_id, token_expiry(token)
                    )
                    await self.store.add_message(
                        thread_id, "assistant", "delayed", DELAYED_TEXT
                    )
                    self.retry.schedule(pending_id, token)
                    await emit(Event("delayed", {"text": DELAYED_TEXT}))
                except Exception as exc:  # noqa: BLE001 - the customer gets a generic error
                    logger.warning(
                        "turn failed on thread %s: %s", thread_id, type(exc).__name__
                    )
                    await self.store.add_message(
                        thread_id, "assistant", "error", ERROR_TEXT
                    )
                    await emit(Event("error", {"text": ERROR_TEXT}))
        finally:
            self._starting.discard(thread_id)
            await emit(Event("done"))
            await queue.put(None)

    async def confirm(
        self,
        confirmation: Confirmation,
        decision: str,
        account: dict[str, str] | None,
        token: str,
        customer_id: int,
    ) -> SubmitOutcome:
        thread_id = confirmation.thread_id
        async with self.lock(thread_id):
            if decision == "cancel":
                # A confirmation already sent cannot be cancelled here: report what happened.
                existing = await self.store.get_submission(confirmation.confirmation_id, customer_id)
                outcome = OUTCOME_CANCELLED if existing is None else outcome_from_row(existing)
            else:
                outcome = await self._submitter.submit(confirmation, account or {}, token, customer_id)
            if outcome.kind == "auth":
                # Nothing was sent; the proposal stays open for a retry with a new token.
                return outcome
            if await self._waiting_on(thread_id, confirmation.confirmation_id):
                try:
                    await self.runner.run(
                        Command(resume=outcome.as_resume_value()),
                        thread_id,
                        token,
                        customer_id,
                    )
                except Exception as exc:  # noqa: BLE001 - the outcome below still reaches the customer
                    logger.warning(
                        "resume failed on thread %s: %s", thread_id, type(exc).__name__
                    )
                    await self.store.add_message(
                        thread_id, "assistant", "text", outcome.message
                    )
                await self.store.set_told(confirmation.confirmation_id, outcome.kind)
            elif (
                await self.store.told_kind(confirmation.confirmation_id) != outcome.kind
            ):
                # The graph already went on, after "checking": tell the new result (001 D12).
                await self.store.add_message(
                    thread_id, "assistant", "text", outcome.message
                )
                await self.runner.graph.aupdate_state(
                    self.runner.config(thread_id),
                    {"messages": [AIMessage(content=outcome.message)]},
                )
                await self.store.set_told(confirmation.confirmation_id, outcome.kind)
            return outcome

    async def _waiting_on(self, thread_id: str, confirmation_id: str) -> bool:
        state = await self.runner.graph.aget_state(self.runner.config(thread_id))
        for interrupt in state.interrupts:
            value: Any = interrupt.value
            if (
                isinstance(value, dict)
                and value.get("confirmation_id") == confirmation_id
            ):
                return True
        return False

    async def stop(self) -> None:
        await self.retry.stop()
        for task in list(self._turns):
            task.cancel()
        await asyncio.gather(*self._turns, return_exceptions=True)
