"""Send requests at a fixed rate while a command runs, and count the failures (002 E1, E2, E6).

    python deploy/drills/probe.py --out docs/drills/results/E2_run1.json -- bash deploy/update.sh <tag>

Two series, each sent on schedule whether or not earlier requests have answered:

- ``health``: GET /healthz, 5 per second. Caddy -> demo page -> agent -> shop.
- ``customer``: 1 per second, a confirmation for a thread that does not exist.
  It takes the customer's whole path (basic auth, shop login, the agent asking the
  shop who the customer is) and stops there with 404, so Gemini is not called and
  nothing is written. 1 per second keeps it under the shop's 1000 per hour.

Sending goes on after the command ends until ``health`` has been fine for
SETTLE_SECONDS in a row, or MAX_TAIL_SECONDS have passed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import httpx

LEAD_SECONDS = 3.0
SETTLE_SECONDS = 5.0
MAX_TAIL_SECONDS = 300.0
REQUEST_TIMEOUT_SECONDS = 10.0
PASSWORD_FILE = Path(__file__).resolve().parents[1] / ".env.demo_password"

SERIES = {
    "health": (5.0, "GET", "/healthz", None, 200),
    "customer": (
        1.0,
        "POST",
        "/threads/drill/confirmations",
        {"confirmation_id": "drill", "decision": "cancel"},
        404,
    ),
}


async def send(client, started, series, rows, method, path, body, expected) -> None:
    at = time.monotonic()
    try:
        r = await client.request(method, path, json=body)
        outcome, ok = str(r.status_code), r.status_code == expected
    except httpx.HTTPError as exc:
        outcome, ok = type(exc).__name__, False
    rows.append(
        {
            "series": series,
            "at": round(at - started, 2),
            "seconds": round(time.monotonic() - at, 3),
            "outcome": outcome,
            "ok": ok,
        }
    )


async def sender(client, started, series, rows, stop: asyncio.Event) -> None:
    rate, *request = SERIES[series]
    tasks, sent = [], 0
    first = time.monotonic()
    while not stop.is_set():
        tasks.append(asyncio.create_task(send(client, started, series, rows, *request)))
        sent += 1
        await asyncio.sleep(max(0.0, first + sent / rate - time.monotonic()))
    await asyncio.gather(*tasks)


def settled(rows: list[dict], now: float) -> bool:
    recent = [r for r in rows if r["series"] == "health" and r["at"] > now - SETTLE_SECONDS]
    return len(recent) >= SETTLE_SECONDS * SERIES["health"][0] * 0.8 and all(r["ok"] for r in recent)


def summary(rows: list[dict], series: str) -> dict:
    mine = sorted((r for r in rows if r["series"] == series), key=lambda r: r["at"])
    bad = [r for r in mine if not r["ok"]]
    return {
        "sent": len(mine),
        "failed": len(bad),
        "failed_by": dict(Counter(r["outcome"] for r in bad)),
        "first_failure_at": bad[0]["at"] if bad else None,
        "last_failure_at": bad[-1]["at"] if bad else None,
        "slowest_ok_seconds": max((r["seconds"] for r in mine if r["ok"]), default=None),
    }


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # the command may print characters a Windows console lacks
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="https://localhost")
    parser.add_argument("--password-file", type=Path, default=PASSWORD_FILE)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("command", nargs="+")
    args = parser.parse_args()

    rows: list[dict] = []
    stop = asyncio.Event()
    async with httpx.AsyncClient(
        base_url=args.url,
        auth=("demo", args.password_file.read_text().strip()),
        timeout=REQUEST_TIMEOUT_SECONDS,
        verify=not args.url.startswith("https://localhost"),
    ) as client:
        # The shop login behind the first customer request is not part of the drill.
        await client.request(*SERIES["customer"][1:3], json=SERIES["customer"][3])
        clock = datetime.now().astimezone().isoformat(timespec="seconds")
        started = time.monotonic() + LEAD_SECONDS
        senders = [
            asyncio.create_task(sender(client, started, name, rows, stop)) for name in SERIES
        ]
        await asyncio.sleep(LEAD_SECONDS)
        done = await asyncio.to_thread(
            subprocess.run,
            args.command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
        ended = time.monotonic() - started
        while time.monotonic() - started < ended + MAX_TAIL_SECONDS:
            await asyncio.sleep(0.2)
            if settled(rows, time.monotonic() - started):
                break
        stop.set()
        await asyncio.gather(*senders)

    result = {
        "started": clock,
        "command": " ".join(args.command),
        "exit_code": done.returncode,
        "command_seconds": round(ended, 1),
        # All times are seconds from the start of the command.
        **{name: summary(rows, name) for name in SERIES},
        "output": done.stdout.splitlines(),
        "failures": sorted((r for r in rows if not r["ok"]), key=lambda r: r["at"]),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "failures"}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
