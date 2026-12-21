"""Runs in a container next to the check app (outage.py): jobs at a steady rate.

    python - <per second>  < outage_traffic.py

Prints one JSON line per job and one the first time each process of the app answers
``/state``. On SIGTERM it sends no more and waits for the answers still due. From inside the network a missing app is a refused
connection; through a published port Docker would accept it and hang up, which looks the
same as a job lost half way.
"""

import asyncio
import json
import signal
import sys
import time

import httpx

APP = "http://check:8300"
ANSWER_TIMEOUT_SECONDS = 10
per_second = float(sys.argv[1])


def say(row):
    print(json.dumps(row), flush=True)


async def one(client, job):
    row = {"job": job, "at": time.time(), "error": None}
    try:
        r = await client.post(f"{APP}/jobs/{job}")
        row["result"], row["error"] = r.json()["result"], r.json().get("error")
    except (httpx.ConnectError, httpx.ConnectTimeout):
        row["result"] = "refused"  # the app was not there: it never had the job
    except httpx.HTTPError as exc:
        row["result"], row["error"] = "cut off", type(exc).__name__
    row["until"] = time.time()
    say(row)


async def watch_state(client):
    """What each process says about the breaker the first time it answers."""
    seen = set()
    while True:
        try:
            state = (await client.get(f"{APP}/state")).json()
            if (state["version"], state["pid"]) not in seen:
                seen.add((state["version"], state["pid"]))
                say({"state": state, "at": time.time()})
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.1)


async def main():
    # No keep-alive: with it one connection's requests would all go to one process.
    limits = httpx.Limits(max_keepalive_connections=0)
    stopped = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopped.set)
    async with httpx.AsyncClient(timeout=ANSWER_TIMEOUT_SECONDS, limits=limits) as client:
        watching = asyncio.create_task(watch_state(client))
        async with asyncio.TaskGroup() as jobs:
            first, i = time.monotonic(), 0
            while not stopped.is_set():
                jobs.create_task(one(client, f"j{i}"))
                i += 1
                await asyncio.sleep(max(0.0, first + i / per_second - time.monotonic()))
        watching.cancel()
    say({"sent": i})


asyncio.run(main())
