"""A small service that sends jobs to an external API under Baldur (002 D11, B2~B4).

    uvicorn app:app --workers 2                      two web processes
    celery -A app:celery worker -Q ...               runs the replays

- ``POST /jobs/{job_id}`` calls the external API once. 200 when it answered, 503
  when the call failed or the breaker refused it; Baldur then keeps the job.
- ``GET /state``: version, process id and this process's view of the breaker.

A Celery worker is needed because Baldur queues its on-recovery replay as a Celery
task. Which failures replay by themselves is set in compose.yml.
"""

from __future__ import annotations

import os

import baldur
import requests
from baldur.adapters.celery import configure_baldur_celery
from baldur.adapters.fastapi import fastapi_lifespan
from celery import Celery
from fastapi import FastAPI
from fastapi.responses import JSONResponse

NAME = "external_api"
EXTERNAL_TIMEOUT_SECONDS = 2.0
EXTERNAL_URL = os.environ["EXTERNAL_URL"]
VERSION = os.environ.get("CHECK_VERSION", "dev")

celery = Celery("baldur_check", broker=os.environ["CELERY_BROKER_URL"])
celery.set_default()  # Baldur's shared tasks publish through the default app
configure_baldur_celery(celery)


@baldur.protected(NAME, replay=True)
def send_job(job_id: str) -> str:
    response = requests.post(
        f"{EXTERNAL_URL}/external/jobs/{job_id}",
        headers={"X-Sender": f"{VERSION}/{os.getpid()}"},
        timeout=EXTERNAL_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return "sent"


app = FastAPI(lifespan=fastapi_lifespan)


@app.post("/jobs/{job_id}")
def jobs(job_id: str) -> JSONResponse:
    try:
        return JSONResponse({"result": send_job(job_id)})
    except Exception as exc:  # the drill counts every failure by its type
        return JSONResponse({"result": "failed", "error": type(exc).__name__}, status_code=503)


@app.get("/state")
def state() -> dict:
    return {
        "version": VERSION,
        "pid": os.getpid(),
        "breaker": baldur.get_circuit_breaker_service().get_state(NAME),
    }
