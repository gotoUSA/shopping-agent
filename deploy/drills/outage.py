"""Take the external API away from the Baldur check app and give it back (002 B2, B4).

    python deploy/drills/outage.py outage  --out docs/drills/results/B2_local_run1.json
    python deploy/drills/outage.py replace --out docs/drills/results/B4_local_run1.json

Jobs are sent at a steady rate all the time (outage_traffic.py), each with an id of its
own. The mock server keeps what really arrived, so nothing here rests on Baldur's counts.

- ``outage`` (B2): the API is dead for OUTAGE_SECONDS. Is every failed job parked, and
  does every one of them arrive in the end?
- ``replace`` (B4): the same, but while the API is dead the app and its worker are replaced
  with another version. Is a job lost on the way, and does the new version start with the
  breaker still open?
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
from common import CHECK, DRILLS, compose, log, now_iso, redis_cli, run, save, wait_for
from crash import CHECK_SERVICES, MOCK, accepted_jobs, app_answers, containers_clock, control, parked_jobs

LEAD_SECONDS = 15
TAIL_SECONDS = 75  # past the breaker's 60 s wait: a service keeps getting work after an outage
OUTAGE_SECONDS = {"outage": 300, "replace": 90}
REPLACE_AFTER_SECONDS = 30
PER_SECOND = {"outage": 2, "replace": 5}
DRAIN_SECONDS = 1200
SETTLE_SECONDS = 10
UNFINISHED = {"pending", "replaying"}
SENDER = "shopping-agent-drill-traffic"


class Traffic:
    """outage_traffic.py in its container, and the lines it has printed."""

    def __init__(self, per_second: float) -> None:
        self.rows: list[dict[str, Any]] = []
        self.states: list[dict[str, Any]] = []
        self.sent: int | None = None
        self.process = subprocess.Popen(
            ["docker", "compose", *CHECK, "run", "--rm", "--no-deps", "-T", "--name", SENDER, "check_worker",
             "python", "-", str(per_second)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
        )
        self.process.stdin.write((DRILLS / "outage_traffic.py").read_text(encoding="utf-8"))
        self.process.stdin.close()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        wait_for("the first job", lambda: self.rows, 30)

    def read(self) -> None:
        for line in self.process.stdout:
            if line.startswith("{"):
                row = json.loads(line)
                if "sent" in row:
                    self.sent = row["sent"]
                else:
                    (self.states if "state" in row else self.rows).append(row)

    def stop(self) -> None:
        run("docker", "stop", "-t", "15", SENDER, check=False)  # longer than one answer may take
        self.process.wait(timeout=30)
        self.reader.join(timeout=10)


def play(what: str, outage: float, times: dict[str, float]) -> tuple[Traffic, list[dict[str, str]]]:
    traffic = Traffic(PER_SECOND[what])
    try:
        time.sleep(LEAD_SECONDS)
        control(external="down")
        down = time.monotonic()
        times["down"] = containers_clock()
        log("external API down")
        if what == "replace":
            time.sleep(REPLACE_AFTER_SECONDS)
            os.environ["CHECK_VERSION"] = "v2"
            times["replace"] = containers_clock()
            compose("up", "-d", "--no-deps", "check", "check_worker", files=CHECK)
            times["replaced"] = containers_clock()
            log(f"replaced in {times['replaced'] - times['replace']:.1f} s")
        time.sleep(max(0.0, down + outage - time.monotonic()))
        times["counted"] = containers_clock()
        time.sleep(1)  # the queue is written a moment after the answer
        parked = parked_jobs(CHECK)
        control(external="up")
        times["up"] = containers_clock()
        log(f"external API up, {len(parked)} jobs parked")
        time.sleep(TAIL_SECONDS)
    finally:
        traffic.stop()
    return traffic, parked


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("what", choices=OUTAGE_SECONDS)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--outage", type=float, help="seconds; for trying the script out")
    args = parser.parse_args()

    os.environ["CHECK_VERSION"] = "v1"
    started = now_iso()
    times: dict[str, float] = {}
    try:
        compose("rm", "-sf", *CHECK_SERVICES, files=CHECK)
        redis_cli("FLUSHDB", db=3)  # the check app's own database
        compose("up", "-d", "--no-deps", *CHECK_SERVICES, files=CHECK)
        wait_for("the check app", app_answers, 60)
        wait_for("its worker", lambda: " ready." in compose("logs", "check_worker", files=CHECK), 60)
        traffic, parked = play(args.what, args.outage or OUTAGE_SECONDS[args.what], times)
        rows = traffic.rows

        failed = {r["job"] for r in rows if r["result"] == "failed"}
        try:
            wait_for("every failed job", lambda: failed <= accepted_jobs().keys(), DRAIN_SECONDS, 2)
            drained = round(containers_clock() - times["up"], 1)
        except TimeoutError:
            drained = None
        # Until nothing is left to replay, and a little longer: a second arrival of the
        # last job would come after the first one.
        try:
            wait_for("an empty queue", lambda: not ({p["status"] for p in parked_jobs(CHECK)} & UNFINISHED), 180, 5)
        except TimeoutError:
            log("some jobs are still waiting in the queue; see queue_at_the_end")
        time.sleep(SETTLE_SECONDS)
        accepted = accepted_jobs()
        attempts = httpx.get(f"{MOCK}/external/jobs").json()["attempts"]
        at_the_end = parked_jobs(CHECK)
    finally:
        compose("rm", "-sf", *CHECK_SERVICES, files=CHECK)

    failed_by_then = {r["job"] for r in rows if r["result"] == "failed" and r["until"] <= times["counted"]}
    in_queue = Counter(p["job"] for p in parked)
    in_queue_at_the_end = Counter(p["job"] for p in at_the_end)
    result: dict[str, Any] = {
        "started": started,
        "what": args.what,
        "outage_seconds": round(times["up"] - times["down"], 1),
        "jobs_sent": traffic.sent,
        "jobs_with_an_answer_or_error": len(rows),
        "results": dict(Counter(r["result"] for r in rows)),
        "failed_by": dict(Counter(r["error"] for r in rows if r["result"] == "failed")),
        "failed_before_the_count": len(failed_by_then),
        "of_those_parked": len(failed_by_then & in_queue.keys()),
        "failed_but_not_parked": sorted(failed_by_then - in_queue.keys()),
        "parked_but_not_reported_failed": sorted(in_queue.keys() - failed),
        "parked_twice": sorted(j for j, n in (in_queue | in_queue_at_the_end).items() if n > 1),
        "parked_as": dict(Counter(p["failure"] for p in parked)),
        "calls_that_reached_the_dead_api": dict(Counter(a["sender"] for a in attempts if not a["up"])),
        "seconds_from_api_up_to_all_replayed": drained,
        # A refused job never reached the app; the caller knows it was not taken.
        "lost": sorted(r["job"] for r in rows if r["result"] != "refused" and r["job"] not in accepted),
        "arrived_more_than_once": sorted(j for j, n in accepted.items() if n > 1),
        "queue_at_the_end": dict(Counter(p["status"] for p in at_the_end)),
        "first_state_of_each_process": [
            s["state"] | {"seconds_after_the_outage_began": round(s["at"] - times["down"], 1)} for s in traffic.states
        ],
    }
    if args.what == "replace":
        gap = [r for r in rows if r["result"] in ("refused", "cut off")]
        after = [r for r in rows if times["replaced"] <= r["at"] < times["up"] and r["result"] == "failed"]
        result |= {
            "replace_command_seconds": round(times["replaced"] - times["replace"], 1),
            "seconds_without_the_app": round(max(r["at"] for r in gap) - min(r["at"] for r in gap), 1) if gap else 0,
            "failed_by_after_the_replacement": dict(Counter(r["error"] for r in after)),
            "cut_off": [r for r in rows if r["result"] == "cut off"],
        }
    save(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
