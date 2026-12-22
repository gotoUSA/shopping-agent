"""Twelve customers of the real shop ask at the same moment (002 B1).

    python deploy/drills/chats.py --gemini fake --out <file>
    python deploy/drills/chats.py --gemini real --out docs/drills/results/B1_local_run1.json

Every customer has an account and an order of their own in the copied database, and a
token taken before the start. The agent is one of its own (compose.chats.yml) with the
server's models and retry times; a proxy next to it counts Gemini's answers.

- ``lost``: no answer, no failure notice and nothing saying that one is on its way.
- ``still_waiting``: told to wait, and still waiting when the measurement ended. That is
  before the first token runs out.
- ``waited_seconds``: from sending until the answer or the failure notice was there to
  read. For an answer that came after the stream it can be up to POLL_SECONDS too long.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from common import DEPLOY, DRILLS, SERVER, compose, log, now_iso, redis_cli, save, wait_for

sys.path.insert(0, str(DEPLOY.parent))
from app.auth import token_expiry  # noqa: E402

FILES = [*SERVER, "-f", str(DRILLS / "compose.chats.yml")]
AGENT = "http://127.0.0.1:8500"
AGENT_REDIS_DB = 5
CUSTOMERS = 12
COMPOSE_DEFAULTS = {"AGENT_MODEL": "gemini-3.5-flash-lite", "AGENT_FALLBACK_MODEL": "gemini-3.6-flash"}
QUESTION = "제 주문 목록 보여 주세요"
POLL_SECONDS = 3  # the shop allows a customer 1,000 calls an hour, and each poll is one
END_BEFORE_EXPIRY_SECONDS = 60
# Nothing to read is only a loss if it stays so: the agent ends the waiting a moment before
# it saves the failure notice, and a chat whose stream broke may still be running.
LOST_AFTER_SECONDS, LOST_AFTER_BROKEN_STREAM_SECONDS = 6, 120
ANSWERS, FAILURES = {"text", "confirm_required"}, {"failed", "error"}

# The shop lets one address log in three times a minute. Logging in is not what is
# measured, so the counter is cleared on the way, as B5 does with the calls per hour.
LOGIN = """
import json, sys, httpx, redis
cache = redis.Redis(host="redis", db=1)
for c in json.loads(sys.argv[1]):
    for key in cache.keys("*throttle_login*"):
        cache.delete(key)
    r = httpx.post("http://shop:8000/api/auth/login/", json=c, timeout=30)
    r.raise_for_status()
    print("TOKEN", r.json()["token"]["access"])
"""


def env_file() -> dict[str, str]:
    lines = (DEPLOY / ".env").read_text(encoding="utf-8").splitlines()
    pairs = (line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
    # The server's .env has quotes and names no models: compose.yml's defaults run there.
    return COMPOSE_DEFAULTS | {name: value.strip("'\"") for name, value in pairs}


def customers(count: int) -> list[dict[str, Any]]:
    script = (DRILLS / "shop_customers.py").read_text(encoding="utf-8")
    out = compose("exec", "-T", "shop", "python", "-", str(count), stdin=script)
    made = json.loads(re.search(r"^CUSTOMERS (.*)$", out, re.M)[1])
    if len({c["id"] for c in made}) != count or not all(c["orders"] for c in made):
        raise RuntimeError(f"wanted {count} customers with an order each")
    return made


def log_in(people: list[dict[str, Any]]) -> None:
    logins = json.dumps([{k: c[k] for k in ("username", "password")} for c in people])
    out = compose("exec", "-T", "agent_chats", "python", "-c", LOGIN, logins, files=FILES)
    tokens = re.findall(r"^TOKEN (\S+)", out, re.M)
    if len(set(tokens)) != len(people):
        raise RuntimeError(f"{len(tokens)} tokens for {len(people)} customers")
    for customer, token in zip(people, tokens):
        customer["token"] = token


def verdict(kinds: list[str], waiting: bool) -> str:
    if ANSWERS & set(kinds):
        return "answered"
    if FAILURES & set(kinds):
        return "failed_with_notice"
    return "still_waiting" if waiting else "lost"


async def one(client: httpx.AsyncClient, customer: dict[str, Any], start: asyncio.Event, end: float) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {customer['token']}"}
    row: dict[str, Any] = {"customer": customer["username"], "events": [], "outcome": "lost"}
    thread, name = None, ""
    await start.wait()
    sent = time.monotonic()
    row["sent_at"] = time.time()

    def waited() -> float:
        return round(time.monotonic() - sent, 1)

    try:
        async with asyncio.timeout(end - time.time()):
            async with client.stream("POST", "/chat", json={"message": QUESTION}, headers=headers) as r:
                row["status"] = r.status_code
                async for line in r.aiter_lines():
                    if line.startswith("event: "):
                        name = line[7:]
                        row["events"].append([name, waited()])
                    elif line.startswith("data: ") and name:
                        thread = json.loads(line[6:]).get("thread_id", thread)
                        name = ""
    except (httpx.HTTPError, TimeoutError) as exc:
        row["stream_error"] = type(exc).__name__
    lost_after = LOST_AFTER_BROKEN_STREAM_SECONDS if "stream_error" in row else LOST_AFTER_SECONDS
    ended = time.monotonic()
    # What the customer can read afterwards decides, not what the stream said.
    while thread:
        try:
            r = await client.get(f"/threads/{thread}/messages", headers=headers)
            r.raise_for_status()
        except httpx.HTTPError as exc:
            row["read_error"] = type(exc).__name__
            break
        said = [m for m in r.json()["messages"] if m["role"] == "assistant"]
        row["outcome"] = verdict([m["kind"] for m in said], r.json()["waiting"])
        if row["outcome"] == "still_waiting":
            ended = time.monotonic()
        unsure = row["outcome"] == "still_waiting" or (
            row["outcome"] == "lost" and time.monotonic() - ended < lost_after
        )
        if not unsure or time.time() >= end:
            row["delayed"] = any(m["kind"] == "delayed" for m in said)
            text = " ".join(m["content"] for m in said if m["kind"] == "text")
            row["order_ids_in_answer"] = [int(n) for n in re.findall(r"(?<![\d,.-])\d+(?![\d,.-]*\d)", text)]
            break
        await asyncio.sleep(POLL_SECONDS)
    in_stream = [at for event, at in row["events"] if event in ("message", "confirm_required", "error")]
    row["waited_seconds"] = in_stream[-1] if in_stream else waited()
    return row


async def everyone(people: list[dict[str, Any]], end: float) -> list[dict[str, Any]]:
    start = asyncio.Event()
    async with httpx.AsyncClient(base_url=AGENT, timeout=httpx.Timeout(30, read=None)) as client:
        chats = [asyncio.create_task(one(client, c, start, end)) for c in people]
        await asyncio.sleep(0.5)
        start.set()
        return await asyncio.gather(*chats)


def summary(rows: list[dict[str, Any]], people: list[dict[str, Any]], calls: list[dict[str, Any]]) -> dict[str, Any]:
    first = min(r["sent_at"] for r in rows)
    owner = {order: c["username"] for c in people for order in c["orders"]}
    own = others = 0
    for row in rows:
        owners = {owner[n] for n in row.pop("order_ids_in_answer", []) if n in owner}
        row["own_order_in_answer"] = row["customer"] in owners
        own += row["own_order_in_answer"]
        others += bool(owners - {row["customer"]})
    count = Counter(r["outcome"] for r in rows)
    by_model = Counter(f"{c['model']} {c['status']}" for c in calls)
    for call in calls:
        call["time"] = datetime.fromtimestamp(call["at"]).astimezone().isoformat(timespec="milliseconds")
        call["at"] = round(call["at"] - first, 1)
    return {
        "customers": len(rows),
        "sent_within_seconds": round(max(r.pop("sent_at") for r in rows) - first, 2),
        **{k: count[k] for k in ("answered", "failed_with_notice", "still_waiting", "lost")},
        "delayed": sum(r.get("delayed", False) for r in rows),
        "answers_with_own_order": own,
        "answers_with_another_customers_order": others,
        "longest_wait_seconds": max(r["waited_seconds"] for r in rows),
        "gemini_429_by_model": {m: by_model[f"{m} 429"] for m in sorted({c["model"] for c in calls})},
        "gemini_answers": dict(sorted(by_model.items())),
        "chats": sorted(rows, key=lambda r: r["waited_seconds"]),
        "gemini_calls": calls,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gemini", choices=["fake", "real"], required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fake-window", type=float, default=10, help="the fake's minute, in seconds")
    parser.add_argument("--fake-down", type=float, default=0, help="seconds with no model at all")
    parser.add_argument("--customers", type=int, default=CUSTOMERS)
    parser.add_argument("--retry-minutes", help="fake only; the server's are 1,2,4,8,15")
    args = parser.parse_args()
    real = args.gemini == "real"
    if real and args.retry_minutes:
        parser.error("the real run keeps the server's retry times")

    env = env_file()
    # A variable of the shell would win over deploy/.env: another key, another quota.
    os.environ["GEMINI_API_KEY"] = env["GEMINI_API_KEY"] if real else "fake"
    for name in ("AGENT_TAG", "AGENT_MODEL", "AGENT_FALLBACK_MODEL"):
        os.environ[name] = env[name]
    os.environ["B1_UPSTREAM"] = "https://generativelanguage.googleapis.com" if real else "http://fake_gemini_limits:8600"
    os.environ["B1_FAKE_WINDOW_SECONDS"] = str(args.fake_window)
    os.environ["B1_FAKE_DOWN_SECONDS"] = str(args.fake_down)
    if args.retry_minutes:
        os.environ["B1_RETRY_MINUTES"] = args.retry_minutes

    services = ["gemini_proxy", "agent_chats"] + ([] if real else ["fake_gemini_limits"])
    try:
        people = customers(args.customers)
        redis_cli("FLUSHDB", db=AGENT_REDIS_DB)  # waits and breakers of an earlier run
        compose("up", "-d", "--no-deps", "--force-recreate", *services, files=FILES)
        wait_for("the agent", lambda: httpx_ok("/healthz"), 60)
        log_in(people)
        started, tokens_until = now_iso(), min(token_expiry(c["token"]) for c in people)
        log(f"{len(people)} customers logged in; first token ends in {tokens_until - time.time():.0f} s")
        rows = asyncio.run(everyone(people, tokens_until - END_BEFORE_EXPIRY_SECONDS))
        lines = compose("exec", "-T", "gemini_proxy", "cat", "/tmp/calls.jsonl", files=FILES).splitlines()
        result = {
            "started": started,
            "gemini": args.gemini,
            "agent_version": env["AGENT_TAG"],
            "model": env["AGENT_MODEL"],
            "fallback_model": env["AGENT_FALLBACK_MODEL"],
            "retry_minutes": args.retry_minutes or "1,2,4,8,15",
            **({} if real else {"fake_window_seconds": args.fake_window, "fake_down_seconds": args.fake_down}),
            "seconds_left_on_first_token": round(tokens_until - time.time()),
            **summary(rows, people, [json.loads(line) for line in lines]),
        }
        save(args.out, result)
        # Not in the repository; what Baldur logged about its waits is only here.
        agent_log = DEPLOY.parent / "logs" / f"{args.out.stem}_agent.log"
        agent_log.parent.mkdir(exist_ok=True)
        agent_log.write_text(compose("logs", "--no-color", "-t", "agent_chats", files=FILES), encoding="utf-8")
        log(f"agent log {agent_log}")
        print(json.dumps({k: v for k, v in result.items() if k not in ("chats", "gemini_calls")}, indent=1))
    finally:
        compose("rm", "-sfv", "agent_chats", "gemini_proxy", "fake_gemini_limits", files=FILES, check=False)


def httpx_ok(path: str) -> bool:
    try:
        return httpx.get(AGENT + path, timeout=5).status_code == 200
    except httpx.HTTPError:
        return False


if __name__ == "__main__":
    main()
