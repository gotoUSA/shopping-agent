"""Cut the server's power while jobs wait in Redis, and count after the reboot (002 E5, B3).

    python deploy/drills/server_crash.py cut   orders default      # the server is gone at the end
    python deploy/drills/server_crash.py count --out docs/drills/results/E5_server_default_run1.json
    python deploy/drills/server_crash.py clean                     # if a run is given up

``cut`` puts jobs in Redis like crash.py does and then reboots without syncing
(`sysrq` b). What was accepted is written to a file, each line synced before the next,
because this machine's memory is lost too. ``count`` reads it after the reboot.

What cannot take part in the count stays off over the reboot: the shop's workers were
stopped by hand, and the check app has no restart policy.

``--pretend`` kills the containers instead of the machine: for trying the script on a PC.
Nothing on the disk is lost then.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import crash
from common import CHECK, DRILLS, PROJECT, SERVER, compose, create_orders, log, must_be_the_server, now_iso, order_lines, orders, run, save, wait_for

EXTRA = ["-f", str(DRILLS / "compose.server_crash.yml")]
VOLUME = f"{PROJECT}_drill_redis"
RECORD = Path("/var/lib/shopping-agent/drill.jsonl")


def files_for(what: str, mode: str) -> list[str]:
    os.environ["REDIS_ARGS"] = crash.MODES[mode]
    return [*(SERVER if what == "orders" else CHECK), *EXTRA]


class Record(list):
    """The accepted jobs, each on the disk before the next one is asked for."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)

    def note(self, **line: Any) -> None:
        os.write(self.file, (json.dumps(line) + "\n").encode())
        os.fsync(self.file)

    def append(self, job: dict[str, Any]) -> None:
        self.note(job=job)
        super().append(job)


def cut_power(record: Record, pretend: bool) -> None:
    record.note(cut=time.time(), redis=crash.persistence())
    if pretend:
        run("docker", "kill", *run("docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}").split())
        return
    record.note(cut=time.time())  # closer: the line above took a `docker exec`
    Path("/proc/sysrq-trigger").write_text("b")
    time.sleep(60)
    raise SystemExit("still running: the reboot did not happen")


def cut(args: argparse.Namespace) -> None:
    files = files_for(args.what, args.mode)
    compose("rm", "-sf", *crash.CHECK_SERVICES, files=CHECK)
    compose("stop", "worker", "worker_external")
    compose("rm", "-sf", "redis")
    if VOLUME in run("docker", "volume", "ls", "-q").split():
        run("docker", "volume", "rm", VOLUME)
    compose("up", "-d", "--no-deps", "--wait", "redis", files=files)
    log(f"Redis on an empty volume: {crash.persistence()}")
    record = Record(args.record)
    record.note(what=args.what, mode=args.mode, started=now_iso(), pretend=args.pretend)
    if args.what == "orders":
        for made in create_orders([crash.PRODUCT], crash.FIRST_BATCH, crash.PER_SECOND):
            record.append(made)
        record.note(snapshot=crash.wait_for_snapshot(args.mode))
        with orders([crash.PRODUCT], 2000, crash.PER_SECOND) as producer:
            for i, made in enumerate(order_lines(producer), 1):
                record.append(made)
                if i == crash.SECOND_BATCH_AT_LEAST:
                    # In a thread of its own, so that orders go on being noted until then.
                    cutting = threading.Thread(target=cut_power, args=(record, args.pretend))
                    cutting.start()
        cutting.join()
        return
    compose("up", "-d", "--no-deps", *crash.CHECK_SERVICES, files=files)
    wait_for("the check app", crash.app_answers, 60)
    crash.control(external="down")
    asyncio.run(crash.fail_jobs("a", crash.FIRST_BATCH, record))
    record.note(snapshot=crash.wait_for_snapshot(args.mode))
    asyncio.run(fail_until_cut(record, args.pretend))


async def fail_until_cut(record: Record, pretend: bool) -> None:
    sending = asyncio.create_task(crash.fail_jobs("b", 2000, record))
    await asyncio.sleep(crash.SECOND_BATCH_AT_LEAST / crash.PER_SECOND)
    await asyncio.to_thread(cut_power, record, pretend)
    sending.cancel()


def count(args: argparse.Namespace) -> None:
    known: dict[str, Any] = {}
    jobs = []
    for line in args.record.read_text().splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            break  # the line being written at the cut
        jobs += [entry.pop("job")] if "job" in entry else []
        known |= entry
    if "cut" not in known:
        raise SystemExit(f"{args.record}: `cut` did not get as far as the power cut; run `clean` and start again")
    what, mode, at, snapshot = known["what"], known["mode"], known["cut"], known["snapshot"]
    files = files_for(what, mode)
    if known["pretend"]:
        compose("up", "-d", "--no-deps", "--wait", "redis", "db", files=files)
    # On the server Docker has to have started these by itself.
    wait_for("Redis", lambda: "PONG" in compose("exec", "-T", "redis", "redis-cli", "ping", files=files, check=False), 300)
    after = crash.persistence()
    if what == "orders":
        jobs, not_queued = [j for j in jobs if j["queued"] and j["at"] <= at], [j for j in jobs if not j["queued"]]
        left = set(crash.waiting_orders())
        lost = [j for j in jobs if j["order"] not in left]
        outcome = crash.orders_outcome(jobs, lost, files, args.republish, at)
        outcome["accepted_orders_missing_in_database"] = len(jobs) - outcome["orders_in_database"]
        outcome["orders_saved_but_never_queued"] = len(not_queued)
    else:
        jobs = [j for j in jobs if j["at"] <= at]
        parked = crash.parked_jobs(files)
        left = {p["job"] for p in parked}
        lost = [j for j in jobs if j["job"] not in left]
        # Its own record was in memory: from here on it counts the replayed jobs only.
        compose("up", "-d", "--no-deps", "mock", files=files)
        wait_for("the external API", mock_answers, 30)
        outcome = crash.dlq_outcome(jobs, parked, files)
    result = {"started": known["started"], "what": what, "redis": mode, "pretend": known["pretend"],
              **crash.counts(jobs, lost, snapshot, at, known["redis"], after), **outcome}
    save(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    clean(args)


def mock_answers() -> bool:
    try:
        crash.accepted_jobs()
        return True
    except OSError:
        return False


def clean(_: argparse.Namespace) -> None:
    """Back to the server's own Redis volume and settings."""
    compose("rm", "-sf", *crash.CHECK_SERVICES, files=CHECK)
    compose("rm", "-sf", "redis")
    compose("up", "-d")
    if VOLUME in run("docker", "volume", "ls", "-q").split():
        run("docker", "volume", "rm", VOLUME)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--record", type=Path, default=RECORD)
    sub = parser.add_subparsers(required=True)
    first = sub.add_parser("cut")
    first.add_argument("what", choices=("orders", "dlq"))
    first.add_argument("mode", choices=crash.MODES)
    first.add_argument("--pretend", action="store_true")
    first.set_defaults(func=cut)
    second = sub.add_parser("count")
    second.add_argument("--out", type=Path, required=True)
    second.add_argument("--republish", action="store_true", help="orders only: see crash.py")
    second.set_defaults(func=count)
    sub.add_parser("clean").set_defaults(func=clean)
    args = parser.parse_args()
    if args.func is cut and not args.pretend:
        must_be_the_server()
    args.func(args)


if __name__ == "__main__":
    main()
