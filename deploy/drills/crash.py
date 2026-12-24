"""Cut the power while jobs are waiting in Redis, and count what is left (002 E5, B3).

    python deploy/drills/crash.py orders default    --out docs/drills/results/E5_local_default_run1.json
    python deploy/drills/crash.py orders appendonly --out ...
    python deploy/drills/crash.py dlq    default    --out docs/drills/results/B3_local_default_run1.json

An imitation: the server's `sysrq` would take the whole PC's Linux VM down with it.
Instead Redis gets a disk of its own (crash_disk.py) that starts empty, and at the cut
every container is killed at once and that disk loses what was not synced. PostgreSQL is
killed too, but its disk is not cut.

1. FIRST_BATCH jobs are put in Redis. With the default settings, wait until Redis has
   saved a snapshot by itself (300 s and 100 changes); with appendonly, 10 s.
2. More jobs are put in at a steady rate; the power is cut while they are coming in.
3. Redis is started alone and counted, before anything can take a job out.
4. The rest is started, and what became of every job is counted.

``orders``: the shop's order jobs, with its workers stopped so that they pile up.
``dlq``: jobs of the check app that failed because the external API is down.

``--republish`` (orders only): afterwards run the shop's own republish_stalled_orders every
two minutes, as its Beat would, until no order of this run is left waiting.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
from common import (
    CHECK, DRILLS, PROJECT, REPUBLISH_EVERY_SECONDS, SERVER, compose, create_orders, log, now_iso, order_lines, orders,
    redis_cli, republish_stalled_orders, run, save, sql, wait_for,
)

MODES = {"default": "", "appendonly": "--appendonly yes"}
FIRST_BATCH = 120
SECOND_BATCH_AT_LEAST = 60
PER_SECOND = 20
PRODUCT = 140
IMAGE = "crash-disk"
DISK_VOLUME, REDIS_VOLUME = "shopping-agent_crash_disk", "shopping-agent_crash_redis"
CRASH = ["-f", str(DRILLS / "compose.crash.yml")]
APP, MOCK = "http://127.0.0.1:8300", "http://127.0.0.1:8400"
CHECK_SERVICES = ("mock", "check", "check_worker")
DRAIN_SECONDS = 900
REPUBLISH_GIVE_UP_SECONDS = 1200  # the shop sends an order again after 5 minutes and fails it after 30


# --- the disk ---------------------------------------------------------------


def disk(*args: str, mounts: tuple[str, ...] = ()) -> str:
    volumes = [x for m in (f"{DISK_VOLUME}:/img", f"{DRILLS / 'crash_disk.py'}:/crash_disk.py:ro", *mounts) for x in ("-v", m)]
    return run("docker", "run", "--rm", "--privileged", "--pid=host", *volumes, IMAGE, "python", "/crash_disk.py", *args).strip()


def set_up_disk() -> None:
    run("docker", "build", "-q", "-t", IMAGE, "-", stdin=(
        "FROM python:3.12-slim\nRUN apt-get update -qq && apt-get install -qq -y e2fsprogs mount >/dev/null\n"))
    tear_down_disk()
    device = disk("create", "/img/redis.ext4")
    run("docker", "volume", "create", "--driver", "local", "-o", "type=ext4", "-o", f"device={device}", REDIS_VOLUME)


def tear_down_disk() -> None:
    run("docker", "volume", "rm", "-f", REDIS_VOLUME)
    if DISK_VOLUME in run("docker", "volume", "ls", "-q").split():
        disk("destroy", "/img/redis.ext4")
        run("docker", "volume", "rm", DISK_VOLUME)


def cut_power() -> float:
    ids = run("docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}",
              "--filter", "label=com.docker.compose.oneoff=False").split()
    names = {}
    for line in run("docker", "inspect", "-f", '{{.State.Pid}} {{index .Config.Labels "com.docker.compose.service"}}', *ids).splitlines():
        pid, service = line.split()
        names[service] = pid
    # The mock stands for the outside world: it does not lose power, and it keeps the record.
    names.pop("mock", None)
    at, took = disk("cut", "/data", *names.values(), mounts=(f"{REDIS_VOLUME}:/data",)).split()
    log(f"power cut: {', '.join(names)} killed and the Redis disk cut within {float(took) * 1000:.0f} ms")
    return float(at)


# --- what is in Redis -------------------------------------------------------


def waiting_orders() -> list[int]:
    """Order ids of the jobs in the shop's order queue."""
    out = redis_cli("LRANGE", "order_processing", "0", "-1")
    found = []
    for line in out.splitlines():
        if line.startswith("{"):
            _, kwargs, _ = json.loads(base64.b64decode(json.loads(line)["body"]))
            found.append(kwargs["order_id"])
    return found


DUMP_DLQ = """
import json, redis, zlib
r = redis.Redis(host="redis", db=3)
for key in r.scan_iter("baldur:dlq:entry:*", count=1000):
    raw = r.get(key)
    entry = json.loads(zlib.decompress(raw) if raw[:1] == b"x" else raw)
    data = entry.get("request_data") or {}
    data = json.loads(data) if isinstance(data, str) else data
    print(json.dumps({"job": data.get("job_id"), "status": entry.get("status"), "failure": entry.get("failure_type")}))
"""


def parked_jobs(files: list[str]) -> list[dict[str, str]]:
    """Every entry in Baldur's dead letter queue, read from Redis without Baldur."""
    out = compose("run", "--rm", "--no-deps", "-T", "check_worker", "python", "-c", DUMP_DLQ, files=files)
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def containers_clock() -> float:
    """The containers' clock as of now, good to about 0.1 s (half a `docker exec`)."""
    asked = time.time()
    seconds, micros = redis_cli("TIME").split()
    return int(seconds) + int(micros) / 1e6 + (time.time() - asked) / 2


def persistence() -> dict[str, str]:
    info = dict(line.split(":", 1) for line in redis_cli("INFO", "persistence").splitlines() if ":" in line)
    keep = ("rdb_last_save_time", "rdb_changes_since_last_save", "aof_enabled", "rdb_last_load_keys_loaded")
    return {k: info[k].strip() for k in keep if k in info}


def wait_for_snapshot(mode: str) -> float | None:
    """Default settings: until the first batch is in a snapshot. Returns its time."""
    if mode != "default":
        time.sleep(10)
        return None
    started = int(redis_cli("LASTSAVE"))
    log("waiting for Redis to save by itself (300 s after the last save)")
    return float(wait_for("a snapshot", lambda: (t := int(redis_cli("LASTSAVE"))) > started and t, 400, 1))


# --- E5: the shop's order jobs ----------------------------------------------


def drill_orders(mode: str, files: list[str], republish: bool = False) -> dict[str, Any]:
    first = create_orders([PRODUCT], FIRST_BATCH, PER_SECOND)
    snapshot = wait_for_snapshot(mode)
    second: list[dict[str, Any]] = []
    with orders([PRODUCT], 2000, PER_SECOND) as producer:
        lines = order_lines(producer)
        for made in lines:
            second.append(made)
            if len(second) == SECOND_BATCH_AT_LEAST:
                break
        before = persistence()
        at = cut_power()
        second += list(lines)
    queued = [o for o in first + second if o["queued"] and o["at"] <= at]
    not_queued = [o["order"] for o in first + second if not o["queued"]]
    after = restart_redis(files)
    left = set(waiting_orders())
    lost = [o for o in queued if o["order"] not in left]

    log(f"{len(queued)} jobs were accepted, {len(left)} are left; starting the rest")
    return counts(queued, lost, snapshot, at, before, after) | orders_outcome(queued, lost, files, republish, at) | {
        "orders_saved_but_never_queued": len(not_queued),
    }


def stock_left() -> int:
    return int(sql(f"SELECT stock FROM shopping_product WHERE id={PRODUCT}")[0][0])


def recover(first_order: int, lost: list[dict], stock_before: int, cut_at: float) -> dict[str, Any]:
    """Send the stalled orders again until none of this run waits, and check each was done once.

    Counts every order the database has from this run, also one whose line was not noted."""
    this_run = f"id >= {first_order}"
    deadline, asked = time.monotonic() + REPUBLISH_GIVE_UP_SECONDS, 0
    next_ask = time.monotonic()
    while waiting := int(sql(f"SELECT count(*) FROM shopping_orders WHERE {this_run} AND status='pending'")[0][0]):
        if time.monotonic() > deadline:
            log(f"gave up: {waiting} orders still wait")
            break
        if time.monotonic() >= next_ask:
            republish_stalled_orders()
            asked, next_ask = asked + 1, time.monotonic() + REPUBLISH_EVERY_SECONDS
        time.sleep(2)
    done_at = time.time()
    wait_for("the queue to drain", lambda: redis_cli("LLEN", "order_processing") == "0" and redis_cli("HLEN", "unacked") == "0", DRAIN_SECONDS, 2)
    states = {int(i): s for i, s in sql(f"SELECT id, status FROM shopping_orders WHERE {this_run}")}
    items = {int(o): int(n) for o, n in sql(f"SELECT order_id, sum(quantity) FROM shopping_order_items WHERE order_id >= {first_order} GROUP BY 1")}
    return {
        "orders_of_this_run_in_database": len(states),
        "order_status_in_the_end": dict(Counter(states.values())),
        "lost_jobs_whose_order_was_confirmed": sum(states.get(o["order"]) == "confirmed" for o in lost),
        "orders_not_with_exactly_one_item": sum(items.get(o) != 1 for o in states),
        "stock_taken": stock_before - stock_left(),
        "times_asked_to_republish": asked,
        "seconds_from_cut_to_last_order_done": None if waiting else round(done_at - cut_at, 1),
    }


def orders_outcome(queued: list[dict], lost: list[dict], files: list[str], republish: bool, cut_at: float) -> dict[str, Any]:
    """Start the workers, let them finish, and see what became of the orders."""
    compose("up", "-d", "--no-recreate", "db", files=files)
    wait_for("the database", lambda: compose("exec", "-T", "db", "pg_isready", "-U", "shopping_user", check=False).count("accepting"), 60)
    stock_before = stock_left()  # the workers have been off since before the first order
    compose("up", "-d", "--no-recreate", *server_services(), files=files)
    wait_for("the queue to drain", lambda: redis_cli("LLEN", "order_processing") == "0" and redis_cli("HLEN", "unacked") == "0", DRAIN_SECONDS, 2)
    ids = ",".join(str(o["order"]) for o in queued)
    states = {int(i): s for i, s in sql(f"SELECT id, status FROM shopping_orders WHERE id IN ({ids})")}
    outcome = {
        "orders_in_database": len(states),
        "order_status_after": dict(Counter(states.values())),
        "lost_jobs_whose_order_stays_pending": sum(states.get(o["order"]) == "pending" for o in lost),
    }
    if republish:
        outcome["recovery"] = recover(min(o["order"] for o in queued), lost, stock_before, cut_at)
    return outcome


# --- B3: Baldur's dead letter queue -----------------------------------------


async def fail_jobs(prefix: str, count: int, failed: list[dict[str, Any]]) -> None:
    """Send jobs at a steady rate; note those the app answered 503.

    Baldur writes them to Redis up to 0.1 s after the answer, so at the cut a job can be
    lost in the app's memory as well as on the disk; the count does not tell them apart."""

    async def one(client: httpx.AsyncClient, job: str) -> None:
        try:
            r = await client.post(f"{APP}/jobs/{job}")
        except httpx.HTTPError:
            return
        if r.status_code == 503:
            failed.append({"job": job, "at": time.time(), "error": r.json()["error"]})

    async with httpx.AsyncClient(timeout=5) as client:
        first = time.monotonic()
        async with asyncio.TaskGroup() as tasks:
            for i in range(count):
                tasks.create_task(one(client, f"{prefix}{i}"))
                await asyncio.sleep(max(0.0, first + (i + 1) / PER_SECOND - time.monotonic()))


async def fail_jobs_until_the_cut(failed: list[dict[str, Any]]) -> tuple[dict[str, str], float]:
    sending = asyncio.create_task(fail_jobs("b", 2000, failed))
    await asyncio.sleep(SECOND_BATCH_AT_LEAST / PER_SECOND)
    before = await asyncio.to_thread(persistence)
    at = await asyncio.to_thread(cut_power)
    await asyncio.sleep(0.5)
    sending.cancel()
    return before, at


def control(**mode: Any) -> None:
    urllib.request.urlopen(urllib.request.Request(f"{MOCK}/control", json.dumps(mode).encode(), method="POST"))


def accepted_jobs() -> dict[str, int]:
    return json.load(urllib.request.urlopen(f"{MOCK}/external/jobs"))["accepted"]


def drill_dlq(mode: str, files: list[str]) -> dict[str, Any]:
    compose("up", "-d", "--no-deps", *CHECK_SERVICES, files=files)
    wait_for("the check app", app_answers, 60)
    clock_offset = containers_clock() - time.time()
    control(external="down")
    failed: list[dict[str, Any]] = []
    asyncio.run(fail_jobs("a", FIRST_BATCH, failed))
    snapshot = wait_for_snapshot(mode)
    before, at = asyncio.run(fail_jobs_until_the_cut(failed))
    for job in failed:  # noted with this PC's clock, everything else with the containers'
        job["at"] += clock_offset
    after = restart_redis(files)
    parked = parked_jobs(files)
    left = {p["job"] for p in parked}
    lost = [j for j in failed if j["job"] not in left]
    log(f"{len(failed)} jobs had failed, {len(left)} are left; starting the rest, external API back up")

    return counts(failed, lost, snapshot, at, before, after) | dlq_outcome(failed, parked, files)


def dlq_outcome(failed: list[dict], parked: list[dict], files: list[str]) -> dict[str, Any]:
    """Bring the external API and the app back, and see which jobs are replayed."""
    left = {p["job"] for p in parked}
    control(external="up")
    up_at = time.monotonic()
    compose("up", "-d", "--no-recreate", *server_services(), files=files)
    compose("up", "-d", "--no-deps", "--no-recreate", "check", "check_worker", files=files)
    kept = [j["job"] for j in failed if j["job"] in left]
    try:
        wait_for("the replay", lambda: all(j in accepted_jobs() for j in kept), DRAIN_SECONDS, 2)
        replayed_after = round(time.monotonic() - up_at, 1)
    except TimeoutError:
        replayed_after = None
    done = accepted_jobs()
    return {
        "failed_by": dict(Counter(j["error"] for j in failed)),
        "status_after_restart": dict(Counter(p["status"] for p in parked)),
        "kept_jobs_replayed": sum(j in done for j in kept),
        "seconds_until_all_kept_were_replayed": replayed_after,
        "replayed_more_than_once": sum(done.get(j, 0) > 1 for j in kept),
        "never_sent": sum(j["job"] not in done for j in failed),
    }


# --- both -------------------------------------------------------------------


def app_answers() -> bool:
    try:
        return httpx.get(f"{APP}/state", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def server_services() -> list[str]:
    return compose("config", "--services").split()


def restart_redis(files: list[str]) -> dict[str, str]:
    """Only Redis, so that nothing takes a job out before it is counted."""
    compose("stop", "worker", "worker_external", "agent", "shop", "web", files=files)
    compose("up", "-d", "--no-deps", "--no-recreate", "redis", files=files)
    wait_for("Redis", lambda: "PONG" in compose("exec", "-T", "redis", "redis-cli", "ping", check=False), 60)
    return persistence()


def counts(put: list[dict], lost: list[dict], snapshot: float | None, at: float, before: dict, after: dict) -> dict[str, Any]:
    return {
        "put_in": len(put),
        "left_after_restart": len(put) - len(lost),
        "lost": len(lost),
        "lost_put_in_before_the_snapshot": sum(j["at"] < snapshot for j in lost) if snapshot else None,
        "put_in_after_the_snapshot": sum(j["at"] >= snapshot for j in put) if snapshot else None,
        "seconds_from_oldest_lost_to_cut": round(at - min(j["at"] for j in lost), 2) if lost else None,
        "seconds_from_newest_kept_to_cut": round(at - max((j["at"] for j in put if j not in lost), default=at), 2),
        "seconds_from_snapshot_to_cut": round(at - snapshot, 1) if snapshot else None,
        "redis_before_cut": before,
        "redis_after_restart": after,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("what", choices=("orders", "dlq"))
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--republish", action="store_true")
    args = parser.parse_args()
    if args.republish and args.what != "orders":
        parser.error("--republish is for orders")
    os.environ["REDIS_ARGS"] = MODES[args.mode]
    base = SERVER if args.what == "orders" else CHECK
    files = [*base, *CRASH]

    started = now_iso()
    try:
        compose("rm", "-sf", *CHECK_SERVICES, files=CHECK)
        compose("stop", "worker", "worker_external", "redis")
        set_up_disk()
        compose("up", "-d", "--no-deps", "--wait", "redis", files=files)
        log(f"Redis on an empty disk: {persistence()}")
        result = drill_orders(args.mode, files, args.republish) if args.what == "orders" else drill_dlq(args.mode, files)
        save(args.out, {"started": started, "what": args.what, "redis": args.mode, **result})
        print(json.dumps(result, ensure_ascii=False, indent=1))
    finally:
        # Back to the server's own Redis volume and settings.
        try:
            compose("rm", "-sf", *CHECK_SERVICES, files=CHECK)
            compose("rm", "-sf", "redis", files=files)
            tear_down_disk()
        finally:
            compose("up", "-d")


if __name__ == "__main__":
    main()
