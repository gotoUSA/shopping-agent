"""The agent in a process of its own, started the way the server starts it.

``python -m tests.integration.agent_process PORT`` serves the real app with the real
model class: ``create_app`` gets no model, so its startup runs ``baldur.init()``
(002 D11). Only the shop is the in-memory fake. Gemini is wherever
``GOOGLE_GEMINI_BASE_URL`` points; ``running_agent`` always points it at a fake.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
START_LIMIT_SECONDS = 90


@contextmanager
def running_agent(
    folder: Path, port: int, gemini_url: str, redis_url: str, models: dict[str, str]
) -> Iterator[httpx.Client]:
    """One agent process. ``folder`` must be new for each process: Baldur also keeps
    state in ``logs/`` under the working directory, and a shared one would let a
    breaker pass from process to process without Redis."""
    folder.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BALDUR_", "AGENT_"))}
    env |= {
        "PYTHONPATH": str(ROOT),
        "PYTHONUTF8": "1",
        "GEMINI_API_KEY": "fake-key",
        "GOOGLE_GEMINI_BASE_URL": gemini_url,
        "BALDUR_REDIS_URL": redis_url,
        "AGENT_DATA_DIR": str(folder / "data"),
        "AGENT_MODEL": models["model"],
        "AGENT_FALLBACK_MODEL": models["fallback_model"],
    }
    log_path = folder / "agent.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "tests.integration.agent_process", str(port)],
            cwd=folder,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60) as client:
                _wait_until_started(process, client, log_path)
                yield client
        finally:
            process.kill()
            process.wait()


def _wait_until_started(process: subprocess.Popen, client: httpx.Client, log_path: Path) -> None:
    deadline = time.monotonic() + START_LIMIT_SECONDS
    while time.monotonic() < deadline and process.poll() is None:
        try:
            client.get("/healthz", timeout=2)
            return
        except httpx.TransportError:
            # Bounded wait on another process, so there is no clock to inject.
            try:
                process.wait(0.2)
            except subprocess.TimeoutExpired:
                pass
    raise AssertionError(f"the agent did not start:\n{log_path.read_text('utf-8', 'replace')[-4000:]}")


if __name__ == "__main__":
    import uvicorn

    from app.main import create_app
    from app.shop_client import ShopClient
    from evals.fake_shop import FakeShop

    shop = ShopClient("http://shop.test", 10.0, transport=FakeShop.with_two_customers().transport())
    uvicorn.run(create_app(shop=shop), host="127.0.0.1", port=int(sys.argv[1]))
