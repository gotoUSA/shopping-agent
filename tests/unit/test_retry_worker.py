"""Background retries while the customer token is valid (001 D3, D8, D14)."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from unittest.mock import create_autospec

from app.agent.graph import RETRY_INPUT
from app.agent.llm import LLMUnavailable
from app.agent.runner import TurnRunner
from app.retry_worker import FAILED_TEXT, RetryWorker

SHORT = (0.01, 0.01, 0.01, 0.01, 0.01)


def _worker(store, runner, schedule=SHORT) -> RetryWorker:
    locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
    return RetryWorker(store, runner, schedule, lambda thread_id: locks[thread_id])


async def _run_pending(store, worker, expires_in: float = 600) -> str:
    thread_id = await store.create_thread(1)
    pending_id = await store.add_pending(thread_id, 1, time.time() + expires_in)
    await worker._run(pending_id, "customer-token")
    return pending_id


async def test_retry_recovers_on_second_attempt(store):
    runner = create_autospec(TurnRunner, instance=True)
    runner.run.side_effect = [LLMUnavailable("down"), "answered"]
    pending_id = await _run_pending(store, _worker(store, runner))
    pending = await store.get_pending(pending_id)
    assert (pending.status, pending.attempts) == ("done", 2)
    # Resumes the stored checkpoint (input None) with the in-memory token
    assert runner.run.call_args.args == (RETRY_INPUT, pending.thread_id, "customer-token", 1)
    assert not [m for m in await store.messages(pending.thread_id) if m["kind"] == "failed"]


async def test_retry_gives_up_after_schedule_and_tells_customer(store):
    runner = create_autospec(TurnRunner, instance=True)
    runner.run.side_effect = LLMUnavailable("down")
    pending_id = await _run_pending(store, _worker(store, runner))
    pending = await store.get_pending(pending_id)
    assert (pending.status, pending.attempts) == ("failed", len(SHORT))
    assert runner.run.call_count == len(SHORT)
    assert [m["content"] for m in await store.messages(pending.thread_id)] == [FAILED_TEXT]


async def test_retry_stops_at_token_expiry_before_schedule_ends(store):
    # Given a token that expires before the first scheduled retry
    runner = create_autospec(TurnRunner, instance=True)
    runner.run.side_effect = LLMUnavailable("down")
    pending_id = await _run_pending(store, _worker(store, runner, schedule=(5.0,) * 5), expires_in=0.05)
    pending = await store.get_pending(pending_id)
    # Then no retry runs with the expired token, and the customer is told
    assert runner.run.call_count == 0
    assert pending.status == "failed"
    assert [m["content"] for m in await store.messages(pending.thread_id)] == [FAILED_TEXT]


async def test_retry_other_error_ends_request_without_more_attempts(store):
    runner = create_autospec(TurnRunner, instance=True)
    runner.run.side_effect = RuntimeError("bug")
    pending_id = await _run_pending(store, _worker(store, runner))
    assert runner.run.call_count == 1
    assert (await store.get_pending(pending_id)).status == "failed"


async def test_fail_leftovers_marks_every_waiting_request_failed(store):
    runner = create_autospec(TurnRunner, instance=True)
    threads = [await store.create_thread(1) for _ in range(2)]
    for thread_id in threads:
        await store.add_pending(thread_id, 1, time.time() + 600)
    count = await _worker(store, runner).fail_leftovers()
    assert count == 2
    assert await store.all_pending() == []
    for thread_id in threads:
        assert [m["content"] for m in await store.messages(thread_id)] == [FAILED_TEXT]
    runner.run.assert_not_called()
