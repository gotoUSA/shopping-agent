"""Runs inside the agent's image (load.py): the requests of memory check 2026-12-21.

    python - <seconds>  < load_client.py

Ten threads, each asking for the product list and one product in turn, the next request
as soon as the last one is answered. The shop allows 100 requests an hour from one address
without a login, so each address (X-Forwarded-For, which the shop believes) is used for
fewer than that; otherwise this would measure 429s.
"""

import itertools
import json
import sys
import threading
import time
from collections import Counter

import httpx

SECONDS, THREADS, PATHS = int(sys.argv[1]), 10, ("/api/products/", "/api/products/140/")
REQUESTS_PER_ADDRESS = 90
addresses = itertools.count(int(time.time()) % 200 << 16)  # not those of the run before
first = time.monotonic()
stop = first + SECONDS
rows = []  # (when, seconds, outcome)


def browse():
    with httpx.Client(base_url="http://shop:8000", timeout=30) as client:
        for sent in itertools.count():
            if sent % REQUESTS_PER_ADDRESS == 0:
                n = next(addresses)
                visitor = {"X-Forwarded-For": f"10.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"}
            at = time.monotonic()
            if at >= stop:
                return
            try:
                outcome = str(client.get(PATHS[sent % 2], headers=visitor).status_code)
            except httpx.HTTPError as exc:
                outcome = type(exc).__name__
            rows.append((at - first, time.monotonic() - at, outcome))


threads = [threading.Thread(target=browse) for _ in range(THREADS)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()


def summary(part, seconds):
    times = sorted(r[1] for r in part)
    pick = lambda q: round(1000 * times[min(len(times) - 1, int(len(times) * q))])  # noqa: E731
    return {"per_second": round(len(part) / seconds, 1), "p50_ms": pick(0.5), "p95_ms": pick(0.95),
            "outcomes": dict(Counter(r[2] for r in part))}  # fmt: skip


minutes = [[r for r in rows if m * 60 <= r[0] < (m + 1) * 60] for m in range((SECONDS + 59) // 60)]
print(json.dumps({
    "seconds": SECONDS, "requests": len(rows), **summary(rows, SECONDS),
    "by_minute": [summary(m, min(60, SECONDS - i * 60)) for i, m in enumerate(minutes) if m],
}))
