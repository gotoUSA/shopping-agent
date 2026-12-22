"""Does Baldur tell Slack when a breaker opens and when it has recovered? (002, after B4)

    SLACK_WEBHOOK_URL=... python deploy/drills/slack_alert.py --out docs/drills/results/slack_server_run1.json

The external API is the mock, Slack is the real one. Jobs are sent all the time; the API
is dead for OUTAGE_SECONDS. "Sent" means that Slack answered 200, from the worker's log;
that the message is in the channel has to be looked at there.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from common import CHECK, DRILLS, compose, log, now_iso, redis_cli, save, wait_for
from crash import APP, CHECK_SERVICES, MOCK, app_answers, control

FILES = [*CHECK, "-f", str(DRILLS / "compose.slack.yml")]
LEAD_SECONDS, OUTAGE_SECONDS = 5, 30
RECOVERED_WITHIN = 150  # the breaker tries again 60 s after it opened
PER_SECOND = 5


def slack_lines(secret: str) -> list[dict[str, Any]]:
    found = []
    for line in compose("logs", "-t", "--no-log-prefix", "check", "check_worker", files=FILES).splitlines():
        if "notification.slack_send" in line or "notification.slack_sent" in line:
            stamp, _, text = line.partition(" ")
            at = datetime.fromisoformat(re.sub(r"(\.\d{6})\d*Z$", r"\1+00:00", stamp)).timestamp()
            text = re.sub(r"\x1b\[[0-9;]*m", "", text).replace(secret, "<webhook>")
            what = "opened" if "OPEN" in text else "recovered" if "recovered" in text else "?"
            found.append({"at": at, "what": what, "accepted_by_slack": "slack_sent" in text, "log": text[:300]})
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    secret = os.environ["SLACK_WEBHOOK_URL"]
    started, answers, stop = now_iso(), [], threading.Event()

    def send() -> None:
        while not stop.is_set():
            # A new connection each time: a kept one stays with one of the app's two processes.
            r = httpx.post(f"{APP}/jobs/s{len(answers)}", timeout=5).json()
            answers.append((time.time(), r.get("error", "sent")))
            stop.wait(1 / PER_SECOND)

    sender = threading.Thread(target=send, daemon=True)
    try:
        compose("rm", "-sf", *CHECK_SERVICES, files=FILES)
        redis_cli("FLUSHDB", db=3)  # the check app's own database
        compose("up", "-d", "--no-deps", *CHECK_SERVICES, files=FILES)
        wait_for("the check app", app_answers, 60)
        wait_for("its worker", lambda: " ready." in compose("logs", "check_worker", files=FILES), 60)
        sender.start()
        time.sleep(LEAD_SECONDS)
        control(external="down")
        down = time.time()
        log("external API down")
        time.sleep(OUTAGE_SECONDS)
        control(external="up")
        up = time.time()
        log("external API up")
        opened = sum(m["what"] == "opened" for m in slack_lines(secret))
        try:
            wait_for("a message for every recovery", lambda: sum(
                m["what"] == "recovered" for m in slack_lines(secret)) >= max(opened, 1), RECOVERED_WITHIN, 3)
        except TimeoutError as exc:
            log(str(exc))
        time.sleep(5)
        messages = slack_lines(secret)
        attempts = httpx.get(f"{MOCK}/external/jobs").json()["attempts"]
    finally:
        stop.set()
        if sender.ident:
            sender.join(timeout=10)
        compose("rm", "-sf", *CHECK_SERVICES, files=FILES)
    refused = [at for at, error in answers if error == "CircuitBreakerOpenError"]
    for m in messages:
        m["seconds_after_api_down"], m["seconds_after_api_up"] = round(m["at"] - down, 1), round(m.pop("at") - up, 1)
    result = {
        "started": started,
        "outage_seconds": round(up - down, 1),
        "first_refused_call_seconds_after_api_down": round(refused[0] - down, 1) if refused else None,
        "last_refused_call_seconds_after_api_up": round(refused[-1] - up, 1) if refused else None,
        # Each process has a breaker of its own, so this says how many could have opened.
        "calls_that_reached_the_dead_api": dict(Counter(a["sender"] for a in attempts if not a["up"])),
        "messages": messages,
    }
    save(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
