"""Helpers for tests against the shop's local stack (``requires_shop``).

Reuses the 2026-12-20 probe helpers: the ``probe_buyer`` accounts made by the
12-19 API run, a points-paid order moved to "delivered" in the local DB.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import httpx

PROBES = Path(__file__).resolve().parents[2] / "probes"
sys.path.insert(0, str(PROBES))

import shop_duplicate_return as probe  # noqa: E402

SHOP_URL = os.environ.get("AGENT_SHOP_BASE_URL", probe.BASE)


def login(username: str) -> str:
    with httpx.Client(base_url=SHOP_URL, timeout=30) as client:
        r = client.post("/api/auth/login/", json={"username": username, "password": probe.PASSWORD})
        r.raise_for_status()
        return r.json()["token"]["access"]


def top_up_points(username: str, points: int = 100_000) -> None:
    code = (
        "from django.contrib.auth import get_user_model; "
        f"u=get_user_model().objects.get(username='{username}'); u.points={points}; "
        "u.save(update_fields=['points'])"
    )
    subprocess.run(
        [f"{probe.SHOP_DIR}/.venv/Scripts/python", "manage.py", "shell", "-c", code],
        cwd=probe.SHOP_DIR,
        check=True,
        capture_output=True,
        env={**os.environ, "DATABASE_HOST": "localhost"},
    )


def delivered_order(token: str) -> tuple[int, int]:
    with httpx.Client(base_url=SHOP_URL, timeout=30) as client:
        return probe.delivered_order(client, {"Authorization": f"Bearer {token}"})
