"""Which Redis database each service of deploy/compose.yml uses (002 D11)."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import yaml  # comes with langchain-core

COMPOSE = Path(__file__).resolve().parents[2] / "deploy" / "compose.yml"


def redis_databases(service: dict) -> set[tuple[str | None, str]]:
    urls = [str(v) for v in service.get("environment", {}).values() if str(v).startswith("redis://")]
    return {(urlsplit(url).hostname, urlsplit(url).path) for url in urls}


def test_compose_agent_redis_database_is_not_one_of_the_shops():
    services = yaml.safe_load(COMPOSE.read_text("utf-8"))["services"]
    shop = set().union(*(redis_databases(services[name]) for name in ("shop", "worker", "worker_external")))
    assert shop == {("redis", "/0"), ("redis", "/1")}
    agent_url = urlsplit(services["agent"]["environment"]["BALDUR_REDIS_URL"])
    # the same server, a database of its own
    assert agent_url.hostname == "redis"
    assert agent_url.path not in ("", "/")  # both mean database 0
    assert (agent_url.hostname, agent_url.path) not in shop


def test_redis_writes_every_change_to_a_volume_that_outlives_the_container():
    # 002 D10: on Redis's defaults a power cut lost every job since the last snapshot
    redis = yaml.safe_load(COMPOSE.read_text("utf-8"))["services"]["redis"]
    assert redis["command"].split() == ["redis-server", "--appendonly", "yes"]
    assert "redis_data:/data" in redis["volumes"]
