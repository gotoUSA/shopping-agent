"""Retrying requests that Gemini could not answer (001 D3, D8, D14).

A request is retried inside this server process, at the scheduled delays, while
the customer's token is still valid. The token lives only in this process's
memory (in the running task), never in the database, so a restart turns every
waiting request into a failure notice instead of a retry (001 D3).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

from app.agent.graph import RETRY_INPUT
from app.agent.llm import LLMUnavailable
from app.agent.runner import TurnRunner
from app.store import Store

logger = logging.getLogger(__name__)

FAILED_TEXT = "처리하지 못했습니다, 다시 보내 주세요."


class RetryWorker:
    def __init__(
        self,
        store: Store,
        runner: TurnRunner,
        schedule_seconds: tuple[float, ...],
        thread_lock: Callable[[str], asyncio.Lock],
    ) -> None:
        self._store = store
        self._runner = runner
        self._schedule = schedule_seconds
        self._lock = thread_lock
        self._tasks: set[asyncio.Task[None]] = set()

    async def fail_leftovers(self) -> int:
        """At startup: requests left waiting by the previous process cannot be
        retried (their tokens are gone), so the customer is told. So is a
        customer whose message the previous process never answered (stopped or
        killed while the turn ran, before any waiting row)."""
        leftovers = await self._store.all_pending()
        for pending in leftovers:
            await self._store.update_pending(pending.id, "failed", pending.attempts)
            await self._store.add_message(
                pending.thread_id, "assistant", "failed", FAILED_TEXT
            )
        unanswered = await self._store.unanswered_threads()
        for thread_id in unanswered:
            await self._store.add_message(thread_id, "assistant", "failed", FAILED_TEXT)
        return len(leftovers) + len(unanswered)

    def schedule(self, pending_id: str, token: str) -> None:
        task = asyncio.create_task(self._run(pending_id, token))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _run(self, pending_id: str, token: str) -> None:
        pending = await self._store.get_pending(pending_id)
        if pending is None:
            return
        attempts = 0
        for delay in self._schedule:
            remaining = pending.expires_at - time.time()
            await asyncio.sleep(max(0.0, min(delay, remaining)))
            if time.time() >= pending.expires_at:
                break
            attempts += 1
            async with self._lock(pending.thread_id):
                try:
                    await self._runner.run(
                        dict(RETRY_INPUT), pending.thread_id, token, pending.customer_id
                    )
                except LLMUnavailable:
                    await self._store.update_pending(pending_id, "pending", attempts)
                    logger.info(
                        "retry %s attempt %d: Gemini still unavailable",
                        pending_id,
                        attempts,
                    )
                    continue
                except Exception as exc:  # noqa: BLE001 - any other failure ends the request
                    logger.warning(
                        "retry %s attempt %d failed: %s",
                        pending_id,
                        attempts,
                        type(exc).__name__,
                    )
                    break
            await self._store.update_pending(pending_id, "done", attempts)
            return
        await self._store.update_pending(pending_id, "failed", attempts)
        await self._store.add_message(
            pending.thread_id, "assistant", "failed", FAILED_TEXT
        )
