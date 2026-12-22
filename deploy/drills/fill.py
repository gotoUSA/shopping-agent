"""Use up the server's memory or disk, and watch what breaks and what comes back (002 E8).

    python deploy/drills/fill.py memory --out docs/drills/results/E8_server_memory_run1.json
    python deploy/drills/fill.py disk   --out docs/drills/results/E8_server_disk_run1.json

Once a second: GET /healthz. For ``disk`` also, every few seconds, a write to Redis and a
whole order through the shop's own code. Full for --hold-seconds, then released; watching
goes on until everything has been fine for a while, or GIVE_UP_SECONDS have passed.

``--hold-seconds`` keeps it full for longer, so that the alert of 003 has time to come.
``--limit-mb`` stops after that much, for trying the script on a PC.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from common import PROJECT, compose, create_orders, log, must_be_the_server, now_iso, redis_cli, run, save

HOLD_SECONDS = 60
GIVE_UP_SECONDS = 600
CALM_SECONDS = 15
STEP_MB = 50
PRODUCT = 140
FILLER = Path("/var/tmp/drill-filler")

EAT_MEMORY = f"""
import sys, time
if sys.platform == "linux":
    open("/proc/self/oom_score_adj", "w").write("0")  # not protected like its parent
kept, limit = [], int(sys.argv[1])
while not limit or len(kept) * {STEP_MB} < limit:
    kept.append(bytearray(b"x" * ({STEP_MB} << 20)))
    print(len(kept) * {STEP_MB}, flush=True)
    time.sleep(0.2)
time.sleep(3600)
"""


def healthy(site: str) -> tuple[bool, str]:
    context = ssl._create_unverified_context() if site == "localhost" else None
    try:
        return urllib.request.urlopen(f"https://{site}/healthz", timeout=10, context=context).status == 200, "200"
    except Exception as exc:  # any way of not answering is a result here
        return False, str(getattr(exc, "code", type(exc).__name__))


def redis_writes() -> tuple[bool, str]:
    answer = redis_cli("SET", "drill:fill", "1", "EX", "60", db=5)
    return answer == "OK", answer[:80]


def order_goes_through() -> tuple[bool, str]:
    try:
        create_orders([PRODUCT], 1)
        return True, "ok"
    except Exception as exc:
        return False, str(exc).strip().splitlines()[-1][:200]


class Watch:
    """Asks each question again and again in its own thread."""

    def __init__(self, questions: dict[str, tuple[float, Any]]) -> None:
        self.started, self.rows, self.stop = time.monotonic(), {name: [] for name in questions}, threading.Event()
        self.threads = [threading.Thread(target=self.ask, args=(n, *q), daemon=True) for n, q in questions.items()]
        for thread in self.threads:
            thread.start()

    def now(self) -> float:
        return round(time.monotonic() - self.started, 1)

    def ask(self, name: str, every: float, question: Any) -> None:
        while not self.stop.is_set():
            at = self.now()
            try:
                ok, answer = question()
            except Exception as exc:
                ok, answer = False, f"{type(exc).__name__}"
            self.rows[name].append({"at": at, "seconds": round(self.now() - at, 1), "ok": ok, "answer": answer})
            self.stop.wait(every)

    def fine_since(self, moment: float) -> bool:
        """Every question was answered well, at least twice, over the last CALM_SECONDS."""
        since = max(moment, self.now() - CALM_SECONDS)
        recent = {n: [r for r in rows if r["at"] >= since] for n, rows in self.rows.items()}
        return self.now() - moment >= CALM_SECONDS and all(r and all(x["ok"] for x in r) for r in recent.values())

    def summary(self, released: float) -> dict[str, Any]:
        out = {}
        for name, rows in self.rows.items():
            bad = [r for r in rows if not r["ok"]]
            out[name] = {
                "asked": len(rows), "failed": len(bad),
                "first_failure_at": bad[0]["at"] if bad else None, "last_failure_at": bad[-1]["at"] if bad else None,
                "seconds_from_release_to_fine": max(0.0, round(bad[-1]["at"] - released, 1)) if bad else 0.0,
                "slowest_seconds": max((r["seconds"] for r in rows), default=None), "failures": bad[:40],
            }
        return out


def containers() -> dict[str, dict[str, Any]]:
    ids = run("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}",
              "--filter", "label=com.docker.compose.oneoff=False").split()
    found = json.loads(run("docker", "inspect", *ids))
    return {c["Name"]: {"restarts": c["RestartCount"], "started": c["State"]["StartedAt"], "running": c["State"]["Running"],
                        "out_of_memory": c["State"]["OOMKilled"]} for c in found}


def fill_memory(limit: int, hold: float, watch: Watch) -> dict[str, Any]:
    eater = subprocess.Popen([sys.executable, "-c", EAT_MEMORY, str(limit)], stdout=subprocess.PIPE, text=True)
    try:
        eaten = 0
        for line in eater.stdout:
            eaten = int(line)
            if limit and eaten >= limit:
                break
        full_at = watch.now()
        log(f"{eaten} MB taken")
        try:
            code = eater.wait(timeout=hold)
        except subprocess.TimeoutExpired:
            code = None
        return {"taken_mb": eaten, "full_at": full_at, "filler_killed_by_the_kernel": code == -9}
    finally:
        eater.kill()
        eater.wait()


def fill_disk(limit: int, hold: float, watch: Watch) -> dict[str, Any]:
    free = shutil.disk_usage(FILLER.parent).free
    size = min(free, limit << 20) if limit else free
    with FILLER.open("wb") as filler:
        # Some is used up meanwhile, so ask for less until it fits, then add small pieces.
        while size > 0:
            try:
                os.posix_fallocate(filler.fileno(), 0, size)
                break
            except OSError:
                size -= STEP_MB << 20
        piece = 1 << 20
        while not limit and piece >= 4096:
            try:
                os.posix_fallocate(filler.fileno(), size, piece)
                size += piece
            except OSError:
                piece //= 2
    full_at = watch.now()
    log(f"{size >> 20} MB taken, {shutil.disk_usage(FILLER.parent).free >> 10} KB free")
    time.sleep(hold)
    return {"taken_mb": size >> 20, "full_at": full_at, "free_kb_after_hold": shutil.disk_usage(FILLER.parent).free >> 10}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("what", choices=("memory", "disk"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--limit-mb", type=int, default=0)
    parser.add_argument("--hold-seconds", type=float, default=HOLD_SECONDS)
    args = parser.parse_args()
    if not args.limit_mb:
        must_be_the_server()
    if sys.platform == "linux" and os.geteuid() == 0:
        # The kernel must not pick this script: it has to give the disk back.
        Path("/proc/self/oom_score_adj").write_text("-1000")

    site = next(line.split("=", 1)[1].strip("'\"") for line in
                (Path(__file__).resolve().parents[1] / ".env").read_text("utf-8").splitlines() if line.startswith("SITE_ADDRESS="))
    questions = {"healthz": (1.0, lambda: healthy(site))}
    if args.what == "disk":
        questions |= {"redis_write": (3.0, redis_writes), "order": (5.0, order_goes_through)}
    started, since, before = now_iso(), time.time(), containers()
    watch = Watch(questions)
    time.sleep(10)
    try:
        fill = fill_memory if args.what == "memory" else fill_disk
        filled = fill(args.limit_mb, args.hold_seconds, watch)
    finally:
        if args.what == "disk":
            FILLER.unlink(missing_ok=True)
        released = watch.now()
    log("released")
    while not watch.fine_since(released) and watch.now() < released + GIVE_UP_SECONDS:
        time.sleep(1)
    fine = watch.fine_since(released)
    watch.stop.set()
    for thread in watch.threads:
        thread.join(timeout=30)
    after = containers()
    kernel = ""
    if sys.platform == "linux" and shutil.which("journalctl"):
        kernel = run("journalctl", "-k", "--no-pager", "--since", f"@{int(since)}", check=False)
    result = {
        "started": started, "what": args.what, "limit_mb": args.limit_mb or None,
        "hold_seconds": args.hold_seconds, **filled, "released_at": released,
        "all_fine_again": fine, **watch.summary(released),
        "containers_that_restarted": {n: after[n] for n in after if after[n]["started"] != before.get(n, {}).get("started")},
        "kernel_kills": [line[-200:] for line in kernel.splitlines() if "Killed process" in line],
        "database_log": [line[-200:] for line in compose("logs", "--no-log-prefix", "--since", started, "db").splitlines()
                         if "PANIC" in line or "FATAL" in line or "No space" in line][:20],
    }
    save(args.out, result)
    print(json.dumps({k: v for k, v in result.items()}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
