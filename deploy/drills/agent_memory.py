"""5,000 chats in a row against a fake Gemini, and the agent's memory every 1,000 (002 B5).

    python deploy/drills/agent_memory.py --out docs/drills/results/B5_local_run1.json

Every chat is a new conversation: the model asks for the order list, the agent gets it
from the real shop (the copied database), the model answers. Two model calls and two shop
calls each, through the real google-genai client and Baldur. The fake Gemini is the one
from the integration tests; the real one is never called.

Memory is the agent process's own (VmRSS, and the anonymous part, which no file cache can
blur). The shop allows a customer 1,000 calls an hour, so the test account's counter is
cleared on the way, and its 30-minute token is renewed.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
from common import DEPLOY, DRILLS, SERVER, compose, log, now_iso, redis_cli, save, wait_for

sys.path.insert(0, str(DEPLOY.parent))
from evals.run import parse_sse  # noqa: E402
from probes.shop_duplicate_return import PASSWORD, USERNAME  # noqa: E402
from tests.integration.fake_gemini import FakeGemini, call_reply, text_reply  # noqa: E402

FILES = [*SERVER, "-f", str(DRILLS / "compose.memory.yml")]
AGENT = "http://127.0.0.1:8500"
CHATS, EVERY = 5000, 1000
RENEW_TOKEN_SECONDS = 1500
CLEAR_COUNTER_EVERY = 200  # chats; two or three shop calls each

LOGIN = (
    "import httpx;print('TOKEN',httpx.post('http://shop:8000/api/auth/login/',"
    f"json={{'username':{USERNAME!r},'password':{PASSWORD!r}}}).json()['token']['access'])"
)


class OrderListGemini(FakeGemini):
    """Asks for the order list, then answers. Right only for one chat at a time."""

    def __init__(self) -> None:
        super().__init__()
        self.turn = itertools.cycle([call_reply("list_orders"), text_reply("주문 목록입니다.")])
        self.calls = 0

    def next_response(self, model: str) -> tuple[int, dict[str, Any]]:
        self.calls += 1
        self.requests.clear()  # the test server keeps every request; not needed here
        return next(self.turn)


def token() -> str:
    out = compose("exec", "-T", "agent_memory", "python", "-c", LOGIN, files=FILES)
    return re.search(r"TOKEN (\S+)", out)[1]


def clear_counter() -> None:
    keys = [k for k in redis_cli("KEYS", "*throttle_user_global*", db=1).splitlines() if k]
    if keys:
        redis_cli("DEL", *keys, db=1)


def memory() -> dict[str, float]:
    out = compose("exec", "-T", "agent_memory", "sh", "-c",
                  "grep -E 'VmRSS|RssAnon|VmHWM|Threads' /proc/1/status; ls /proc/1/fd | wc -l", files=FILES)
    kb = {k: int(v) for k, v in re.findall(r"(\w+):\s+(\d+)", out)}
    return {
        "rss_mib": round(kb["VmRSS"] / 1024, 1),
        "anonymous_mib": round(kb["RssAnon"] / 1024, 1),
        "highest_rss_mib": round(kb["VmHWM"] / 1024, 1),
        "threads": kb["Threads"],
        "open_files": int(out.split()[-1]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--chats", type=int, default=CHATS)
    parser.add_argument("--every", type=int, default=EVERY)
    args = parser.parse_args()

    started, samples, outcomes = now_iso(), [], Counter()
    fake = OrderListGemini()
    with fake.serve():
        os.environ["FAKE_GEMINI_URL"] = fake.url.replace("127.0.0.1", "host.docker.internal")
        try:
            compose("up", "-d", "--no-deps", "agent_memory", files=FILES)
            wait_for("the agent", lambda: "Uvicorn running" in compose("logs", "agent_memory", files=FILES), 60)
            samples.append({"chats": 0, "seconds": 0.0, **memory()})
            log(str(samples[-1]))
            with httpx.Client(base_url=AGENT, timeout=60) as client:
                begin, renewed = time.monotonic(), float("-inf")
                for i in range(1, args.chats + 1):
                    if time.monotonic() - renewed > RENEW_TOKEN_SECONDS:
                        headers = {"Authorization": f"Bearer {token()}"}
                        renewed = time.monotonic()
                    if i % CLEAR_COUNTER_EVERY == 1:
                        clear_counter()
                    r = client.post("/chat", json={"message": "제 주문 목록 보여 주세요"}, headers=headers)
                    names = [name for name, _ in parse_sse(r.text)] if r.status_code == 200 else [str(r.status_code)]
                    outcomes[" ".join(names)] += 1
                    if i % args.every == 0 or i == 100:
                        samples.append({"chats": i, "seconds": round(time.monotonic() - begin, 1), **memory()})
                        log(str(samples[-1]))
        finally:
            compose("rm", "-sfv", "agent_memory", files=FILES)
    result = {
        "started": started,
        "chats": args.chats,
        "model_calls": fake.calls,
        "events_of_each_chat": dict(outcomes),
        "samples": samples,
        "mib_per_1000_chats_after_the_first": [
            round((b["anonymous_mib"] - a["anonymous_mib"]) * 1000 / (b["chats"] - a["chats"]), 2)
            for a, b in itertools.pairwise(s for s in samples if s["chats"] >= args.every)
        ],
    }
    save(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
