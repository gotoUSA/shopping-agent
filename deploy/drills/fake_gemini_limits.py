"""Runs in a container (chats.py --gemini fake): a fake Gemini with limits per minute.

Asks for the order list, then answers with the order ids it was given, so an answer made
from another customer's orders shows. Past a model's limit it answers 429 with the time
left, as the real one does. The limits are round numbers to check the script with, not
Gemini's. For the first FAKE_DOWN_SECONDS every model answers that the day's quota is
used up.
"""

import json
import os
import re
import sys
import time
from collections import defaultdict, deque

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

sys.path.insert(0, "/fake")
from fake_gemini import DAILY_QUOTA, call_reply, text_reply  # noqa: E402

WINDOW = float(os.environ["FAKE_WINDOW_SECONDS"])
DOWN = float(os.environ["FAKE_DOWN_SECONDS"])
LIMITS = defaultdict(lambda: 5, {"gemini-3.5-flash-lite": 15})
taken = defaultdict(deque)
first_call = None


def per_minute(limit, wait):
    details = [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
            {"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "quotaValue": str(limit)}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": f"{wait:.1f}s"},
    ]
    return 429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED", "details": details}}


def reply(model, body):
    global first_call
    now = time.monotonic()
    first_call = first_call or now
    if now - first_call < DOWN:
        return DAILY_QUOTA
    recent = taken[model]
    while recent and now - recent[0] >= WINDOW:
        recent.popleft()
    if len(recent) >= LIMITS[model]:
        return per_minute(LIMITS[model], WINDOW - (now - recent[0]))
    recent.append(now)
    results = [p["functionResponse"] for p in body["contents"][-1]["parts"] if "functionResponse" in p]
    if not results:
        return call_reply("list_orders")
    ids = re.findall(r'"id": (\d+)', results[0]["response"]["result"])
    return text_reply(f"주문 번호는 {', '.join(ids)}번입니다.")


async def generate(request):
    model = request.url.path.rsplit("/", 1)[-1].split(":")[0]
    status, payload = reply(model, json.loads(await request.body()))
    return JSONResponse(payload, status)


app = Starlette(routes=[Route("/{path:path}", generate, methods=["POST"])])
