"""Runs in a container between the agent and Gemini (chats.py): passes every call on
unchanged and writes one line about its answer to CALLS_FILE.

Baldur waits out a 429 or moves to the fallback inside one model call, so the agent never
sees it. The line has the time, the model, the status and, for a 429, Gemini's own words
about it. Neither the key nor any text of the chat is written.
"""

import json
import os
import time
from contextlib import asynccontextmanager

import httpx
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route

UPSTREAM = os.environ["UPSTREAM"]
CALLS_FILE = "/tmp/calls.jsonl"
# Set again by the next hop, or true only for the bytes as they were on the wire.
DROPPED = {"host", "content-length", "content-encoding", "transfer-encoding", "connection", "accept-encoding"}


def kept(headers):
    return {k: v for k, v in headers.items() if k.lower() not in DROPPED}


def about_429(body):
    try:
        error = json.loads(body)["error"]
        details = error.get("details", [])
    except (ValueError, KeyError, TypeError, AttributeError):
        return {}
    out = {"message": error.get("message")}
    for d in details:
        if d.get("violations"):
            out["quotas"] = [f"{v.get('quotaId')}={v.get('quotaValue')}" for v in d["violations"]]
        if d.get("retryDelay"):
            out["retry_delay"] = d["retryDelay"]
    return out


async def forward(request):
    body = await request.body()
    row = {"at": time.time(), "model": request.url.path.rsplit("/", 1)[-1].split(":")[0]}
    try:
        r = await request.app.state.http.request(
            request.method, request.url.path, params=request.query_params, headers=kept(request.headers), content=body
        )
        row["status"] = r.status_code
        row["gemini_clock"] = r.headers.get("date")  # when Gemini answered, by its own clock
        if r.status_code == 429:
            row |= about_429(r.content)
        answer = Response(r.content, r.status_code, kept(r.headers))
    except httpx.HTTPError as exc:
        # Gemini did not answer. The agent gets a 502 instead of the network error.
        row["status"] = type(exc).__name__
        answer = Response(status_code=502)
    row["seconds"] = round(time.time() - row["at"], 2)
    with open(CALLS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return answer


@asynccontextmanager
async def lifespan(app):
    open(CALLS_FILE, "w").close()
    # Longer than the agent's own 60 s, so it is the agent that gives up first.
    async with httpx.AsyncClient(base_url=UPSTREAM, timeout=120, limits=httpx.Limits(max_connections=None)) as http:
        app.state.http = http
        yield


app = Starlette(routes=[Route("/{path:path}", forward, methods=["GET", "POST"])], lifespan=lifespan)
