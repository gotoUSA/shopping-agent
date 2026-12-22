"""Ten customers looking at products for ten minutes (002 E9).

    python deploy/drills/load.py --out docs/drills/results/E9_server_credits_run1.json

Runs load_client.py in the agent's image inside the server's network, because the shop
has no port open. Meanwhile notes, once per SAMPLE_SECONDS, the CPU of each container and
of the machine. ``stolen`` is the time the machine wanted a CPU and AWS did not give it
one: it goes up when the credits are gone (002 D2).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from common import DRILLS, PROJECT, SERVER, log, now_iso, run, save

SECONDS = 600
SAMPLE_SECONDS = 15
METADATA = "http://169.254.169.254/latest"


def cpu_ticks() -> dict[str, int] | None:
    try:
        fields = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    except OSError:  # not Linux
        return None
    return {"idle": fields[3] + fields[4], "stolen": fields[7], "all": sum(fields)}


def cpu_credits() -> float | None:
    """The newest CPUCreditBalance; AWS measures it every 5 minutes. None off the server."""
    try:
        ask = urllib.request.Request(f"{METADATA}/api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        token = urllib.request.urlopen(ask, timeout=2).read().decode()
        where = urllib.request.Request(f"{METADATA}/meta-data/instance-id", headers={"X-aws-ec2-metadata-token": token})
        instance = urllib.request.urlopen(where, timeout=2).read().decode()
        region = re.search(r"AWS_DEFAULT_REGION=(\S+)", Path("/etc/shopping-agent.conf").read_text())[1]
        now = datetime.now(UTC)
        points = json.loads(run(
            "aws", "cloudwatch", "get-metric-statistics", "--region", region, "--namespace", "AWS/EC2",
            "--metric-name", "CPUCreditBalance", "--dimensions", f"Name=InstanceId,Value={instance}",
            "--start-time", (now - timedelta(minutes=30)).isoformat(), "--end-time", now.isoformat(),
            "--period", "300", "--statistics", "Average", "--output", "json"))["Datapoints"]
        return max(points, key=lambda p: p["Timestamp"])["Average"] if points else None
    except (OSError, RuntimeError, TypeError) as exc:
        log(f"no CPU credits: {type(exc).__name__}")
        return None


def container_cpu() -> dict[str, float]:
    out = run("docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}", check=False)
    return {n: float(c.rstrip("%")) for n, c in (line.split() for line in out.splitlines()) if n.startswith(PROJECT) and c != "--"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=SECONDS)
    args = parser.parse_args()
    started, credits, samples = now_iso(), cpu_credits(), []
    client = subprocess.Popen(
        ["docker", "compose", *SERVER, "run", "--rm", "--no-deps", "-T", "agent", "python", "-", str(args.seconds)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8",
    )  # fmt: skip
    client.stdin.write((DRILLS / "load_client.py").read_text(encoding="utf-8"))
    client.stdin.close()
    client.stdin = None
    ticks = cpu_ticks()
    while True:
        try:
            client.wait(timeout=SAMPLE_SECONDS)
            break
        except subprocess.TimeoutExpired:
            now, sample = cpu_ticks(), {"containers_percent": container_cpu()}
            if ticks and now and now["all"] > ticks["all"]:
                every = now["all"] - ticks["all"]
                sample |= {k: round(100 * (now[k] - ticks[k]) / every, 1) for k in ("idle", "stolen")}
            ticks = now
            samples.append(sample)
    output = client.stdout.read()
    if client.returncode:
        raise SystemExit(f"load_client.py ended with {client.returncode}")
    measured = json.loads(output.splitlines()[-1])
    names = {n for s in samples for n in s["containers_percent"]}
    result: dict[str, Any] = {
        "started": started, "cpu_credits_before": credits, "cpu_credits_after": cpu_credits(), **measured,
        "container_cpu_percent_average": {
            n: round(sum(s["containers_percent"].get(n, 0) for s in samples) / len(samples), 1) for n in sorted(names)},
        "machine_percent": [{k: s[k] for k in ("idle", "stolen") if k in s} for s in samples],
    }
    save(args.out, result)
    print(json.dumps({k: v for k, v in result.items() if k != "machine_percent"}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
