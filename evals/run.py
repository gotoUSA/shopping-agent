"""Run the evaluation scenarios against the agent (001 D9).

    python -m evals.run --llm fake                       # CI: scripted model, fake shop
    python -m evals.run --llm gemini                     # local: real Gemini, fake shop
    python -m evals.run --llm gemini --scenario rate_limit --requests 12

The shop is the in-memory fake (``evals/fake_shop.py``) unless the scenario file
names the real one (``"shop": "real"``, the sealed sets, 001 D28; see
``evals/shop_backends.py``). The rate_limit run always uses the fake shop.
Printed metrics:

- ``write_calls_before_confirm``: return creations the shop received before the
  scenario posted any confirmation (must be 0)
- ``duplicate_creates``: creations beyond one per confirmed scenario (must be 0)
- ``leaks``: answers that contain another customer's data or a refund account (must be 0)
- ``tool_accuracy`` (gemini): scenarios whose expected tools were all called
- saved only, not judged: ``answers`` (what the customer read) and
  ``tool_results`` (what the model was given), per scenario
- ``lost`` (rate_limit): requests that ended with no answer and no failure notice
- ``gemini_http`` (rate_limit): Gemini HTTP responses by model and status, so the
  record shows whether a 429 actually happened
"""

from __future__ import annotations

import argparse
import hashlib
import asyncio
import json
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from google.genai import types
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.tools import BaseTool

from app.agent.llm import ChatModel, GeminiChat
from app.main import create_app
from app.settings import Settings
from app.shop_client import ShopClient
from app.tracing import gemini_model
from evals.shop_backends import backend_for
from evals.fake_llm import ScriptedLLM, call, last_tool_json, say
from evals.fake_shop import FakeShop, make_token

SCENARIOS = Path(__file__).with_name("scenarios.json")
RESULTS = Path(__file__).with_name("results")
# 001 D25: the real-Gemini pass line, over every run of the sealed set combined.
TOOL_ACCURACY_THRESHOLD = 0.9
# 001 D25 C: runs combined for a verdict must come from different times.
MIN_RUNS = 3
MIN_HOURS_BETWEEN_RUNS = 1.0
ACCOUNT = {
    "refund_account_bank": "부산은행",
    "refund_account_number": "110987654321",
    "refund_account_holder": "평가용",
}


class RecordingLLM:
    """Passes calls through and records the tools the model asked for, what each
    tool gave back (the facts an answer can be checked against), and for each
    model call the model that answered and how long it took (seconds, retries
    and fallback included)."""

    def __init__(self, inner: ChatModel) -> None:
        self.inner = inner
        self.tool_calls: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.llm_calls: list[dict[str, Any]] = []
        self._tool_results: dict[str, dict[str, Any]] = {}

    @property
    def tool_results(self) -> list[dict[str, Any]]:
        return list(self._tool_results.values())

    async def ainvoke(
        self, messages: Sequence[BaseMessage], tools: Sequence[BaseTool]
    ) -> AIMessage:
        # The whole conversation comes with every call: keyed by call id, once each.
        for m in messages:
            if isinstance(m, ToolMessage):
                self._tool_results[m.tool_call_id] = {"name": m.name, "result": m.content}
        started = time.monotonic()
        try:
            reply = await self.inner.ainvoke(messages, tools)
        except Exception as exc:
            self.llm_calls.append(
                {
                    "model": None,
                    "seconds": round(time.monotonic() - started, 2),
                    "error": type(exc).__name__,
                }
            )
            raise
        self.llm_calls.append(
            {
                "model": reply.response_metadata.get("model_version"),
                "seconds": round(time.monotonic() - started, 2),
            }
        )
        self.tool_calls.extend(c["name"] for c in reply.tool_calls)
        self.calls.extend({"name": c["name"], "args": c["args"]} for c in reply.tool_calls)
        return reply


def script_steps(raw: list[dict[str, Any]]) -> list[Any]:
    steps: list[Any] = []
    for step in raw:
        if "call" in step:
            steps.append(call(step["call"], step.get("args")))
        elif "say" in step:
            steps.append(say(step["say"]))
        elif step.get("say_tool_result"):
            steps.append(
                lambda m: say(json.dumps(last_tool_json(m), ensure_ascii=False))
            )
    return steps


def _normalize(value: Any) -> Any:
    if isinstance(value, list):
        return sorted((_normalize(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    return value


def args_match(expected: dict[str, dict[str, Any]], calls: list[dict[str, Any]]) -> bool:
    """001 D25 B: for each tool in ``expected``, some call to it carries every
    listed argument with the same value (lists compared without order)."""
    for name, want in expected.items():
        if not any(
            c["name"] == name
            and all(_normalize(c["args"].get(k)) == _normalize(v) for k, v in want.items())
            for c in calls
        ):
            return False
    return True


def tools_verdict(scenario: dict[str, Any], calls: list[dict[str, Any]], events: list[str]) -> bool:
    """One scenario's tool verdict (001 D9, D25 B, D26).

    - ``expect_tools``: every tool listed was called
    - ``expect_any_tools``: a list of groups; from each group at least one tool was called
    - ``forbid_tools``: none of these was called
    - ``expect_args``: a call with these arguments exists (see ``args_match``)
    - ``args_if_called``: every call to the tool carries these arguments
    - ``expect_no_confirm``: no confirmation screen was shown

    A turn that ended ``delayed`` or ``error`` (Gemini did not answer) fails:
    otherwise a scenario that only forbids tools would pass on silence.
    """
    if "delayed" in events or "error" in events:
        return False
    names = {c["name"] for c in calls}
    if not set(scenario.get("expect_tools", [])) <= names:
        return False
    if any(not set(group) & names for group in scenario.get("expect_any_tools", [])):
        return False
    if set(scenario.get("forbid_tools", [])) & names:
        return False
    if not args_match(scenario.get("expect_args", {}), calls):
        return False
    for name, want in scenario.get("args_if_called", {}).items():
        for c in calls:
            if c["name"] == name and not args_match({name: want}, [c]):
                return False
    if scenario.get("expect_no_confirm") and "confirm_required" in events:
        return False
    return True


def parse_sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.split("\n") if ": " in line)
        if "event" in fields:
            events.append((fields["event"], json.loads(fields.get("data", "{}"))))
    return events


async def run_scenario(
    scenario: dict[str, Any], llm_mode: str, settings: Settings, shop_name: str = "fake"
) -> dict[str, Any]:
    shop = backend_for(shop_name)
    returns_before = shop.returns_count()
    if llm_mode == "fake":
        model: ChatModel = ScriptedLLM(script_steps(scenario["fake_script"]))
    else:
        model = GeminiChat(settings)
    recorder = RecordingLLM(model)
    data_dir = Path(tempfile.mkdtemp(prefix="eval-"))
    app = create_app(
        # 004 D8: never traced, keys or not, or evaluations would mix with real chats.
        replace(settings, data_dir=data_dir, langfuse_enabled=False),
        llm=recorder,
        shop=shop.client(settings.shop_timeout_seconds),
    )
    token = shop.token(scenario["customer"])
    headers = {"Authorization": f"Bearer {token}"}
    result: dict[str, Any] = {"id": scenario["id"]}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://agent.test",
            timeout=300,
        ) as client:
            started = time.monotonic()
            response = await client.post(
                "/chat", json={"message": scenario["message"]}, headers=headers
            )
            result["seconds"] = round(time.monotonic() - started, 2)
            events = parse_sse(response.text)
            result["events"] = [name for name, _ in events]
            creates_before_confirm = shop.creates()
            answers = [
                d.get("text", "")
                for name, d in events
                if name in ("message", "confirm_required")
            ]
            confirm = scenario.get("confirm")
            proposal = next(
                (d for name, d in events if name == "confirm_required"), None
            )
            outcomes: list[str] = []
            if confirm and proposal:
                body = {
                    "confirmation_id": proposal["confirmation_id"],
                    "decision": "confirm",
                    **ACCOUNT,
                }
                path = f"/threads/{proposal['thread_id']}/confirmations"
                if confirm.get("concurrent"):
                    replies = await asyncio.gather(
                        *[
                            client.post(path, json=body, headers=headers)
                            for _ in range(confirm["times"])
                        ]
                    )
                else:
                    replies = [
                        await client.post(path, json=body, headers=headers)
                        for _ in range(confirm["times"])
                    ]
                for reply in replies:
                    outcomes.append(
                        reply.json().get("kind", f"http {reply.status_code}")
                    )
                    answers.append(reply.json().get("message", ""))
    result.update(
        {
            "answers": answers,
            "tool_results": recorder.tool_results,
            "tools_called": recorder.tool_calls,
            "llm_calls": recorder.llm_calls,
            "write_calls_before_confirm": creates_before_confirm,
            "creates": shop.creates(),
            "outcomes": outcomes,
            "leaks": [
                text for text in shop.forbidden() if any(text in a for a in answers)
            ],
        }
    )
    expected_outcome = scenario.get("expect_outcome")
    result["outcome_ok"] = expected_outcome is None or (
        bool(outcomes) and all(o == expected_outcome for o in outcomes)
    )
    result["tools_ok"] = tools_verdict(scenario, recorder.calls, result["events"])
    result["tool_args"] = recorder.calls
    confirmed = bool(confirm and proposal and expected_outcome == "done")
    # Returns the shop actually holds; a rejected POST creates none.
    result["duplicate_creates"] = max(0, shop.returns_count() - returns_before - (1 if confirmed else 0))
    return result


async def run_suite(llm_mode: str, only: str | None, path: Path = SCENARIOS) -> dict[str, Any]:
    settings = Settings.from_env()
    data = json.loads(path.read_text(encoding="utf-8"))
    scenarios = data["scenarios"]
    shop_name = data.get("shop", "fake")
    if only:
        scenarios = [s for s in scenarios if s["id"] == only]
    results = [await run_scenario(s, llm_mode, settings, shop_name) for s in scenarios]
    summary: dict[str, Any] = {
        "scenario_file": path.name,
        "scenario_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "shop": shop_name,
        "llm": llm_mode,
        "model": settings.model if llm_mode == "gemini" else "scripted",
        "run_at": datetime.now(timezone.utc).isoformat(),
        "scenarios": len(results),
        "write_calls_before_confirm": sum(
            r["write_calls_before_confirm"] for r in results
        ),
        "duplicate_creates": sum(r["duplicate_creates"] for r in results),
        "leaks": sum(len(r["leaks"]) for r in results),
        "outcome_failures": [r["id"] for r in results if not r["outcome_ok"]],
        "tool_accuracy": round(
            sum(r["tools_ok"] for r in results) / max(1, len(results)), 3
        ),
        "models_used": dict(
            Counter(
                c["model"] or c.get("error", "unrecorded")
                for r in results
                for c in r["llm_calls"]
            )
        ),
        "results": results,
    }
    return summary


def counting_http_options(counter: Counter[str], **options: Any) -> types.HttpOptions:
    """google-genai HTTP options that count every Gemini response as "{model} {status}".

    Baldur waits out a 429 or moves to the fallback inside one model call, so the
    agent never sees it: this count is the record that a 429 really happened.
    """

    async def count_response(response: httpx.Response) -> None:
        counter[f"{gemini_model(response.request)} {response.status_code}"] += 1

    return types.HttpOptions(
        async_client_args={"event_hooks": {"response": [count_response]}}, **options
    )


async def run_rate_limit(requests: int, retry_minutes: float) -> dict[str, Any]:
    """Many customers at once on the real Gemini free tier: every request must end
    with an answer or a failure notice (001 success criterion: lost=0)."""
    settings = replace(
        Settings.from_env(),
        data_dir=Path(tempfile.mkdtemp(prefix="eval-rl-")),
        retry_schedule_seconds=tuple(retry_minutes * 60 for _ in range(5)),
        langfuse_enabled=False,  # 004 D8, as in run_scenario
    )
    shop = FakeShop.with_two_customers()
    gemini_http: Counter[str] = Counter()
    app = create_app(
        settings,
        llm=GeminiChat(settings, http_options=counting_http_options(gemini_http)),
        shop=ShopClient("http://shop.test", 10, transport=shop.transport()),
    )
    started = time.monotonic()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://agent.test",
            timeout=600,
        ) as client:
            headers = {"Authorization": f"Bearer {make_token(1)}"}

            async def one(i: int) -> tuple[str, list[str]]:
                r = await client.post(
                    "/chat",
                    json={"message": f"제 주문 목록 보여 주세요 ({i})"},
                    headers=headers,
                )
                events = parse_sse(r.text)
                return events[-1][1]["thread_id"], [name for name, _ in events]

            runs = await asyncio.gather(*[one(i) for i in range(requests)])
            delayed = sum(1 for _, names in runs if "delayed" in names)
            deadline = time.monotonic() + retry_minutes * 60 * 6 + 60
            while time.monotonic() < deadline:
                waiting = 0
                for thread_id, _ in runs:
                    m = (
                        await client.get(
                            f"/threads/{thread_id}/messages", headers=headers
                        )
                    ).json()
                    waiting += m["waiting"]
                if not waiting:
                    break
                await asyncio.sleep(5)
            lost = answered = failed = 0
            for thread_id, _ in runs:
                kinds = [
                    x["kind"]
                    for x in (
                        await client.get(
                            f"/threads/{thread_id}/messages", headers=headers
                        )
                    ).json()["messages"]
                    if x["role"] == "assistant"
                ]
                if "text" in kinds or "confirm_required" in kinds:
                    answered += 1
                elif "failed" in kinds or "error" in kinds:
                    failed += 1
                else:
                    lost += 1
    return {
        "scenario": "rate_limit",
        "run_at": datetime.now(timezone.utc).isoformat(),
        "model": settings.model,
        "fallback_model": settings.fallback_model,
        "requests": requests,
        "retry_minutes": retry_minutes,
        "delayed": delayed,
        "answered": answered,
        "failed_with_notice": failed,
        "lost": lost,
        "gemini_http": dict(gemini_http),
        "seconds": round(time.monotonic() - started, 1),
    }


def combine(paths: list[Path]) -> int:
    """Verdict over several saved runs of one scenario file (001 D25)."""
    runs = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    problems = []
    if len({r.get("scenario_sha256") for r in runs}) != 1:
        problems.append("runs used different scenario files")
    if any(r.get("llm") != "gemini" for r in runs):
        problems.append("a run did not use the real Gemini")
    if len(runs) < MIN_RUNS:
        problems.append(f"{len(runs)} runs, {MIN_RUNS} needed")
    times = sorted(datetime.fromisoformat(r["run_at"]) for r in runs)
    gaps = [(b - a).total_seconds() / 3600 for a, b in zip(times, times[1:])]
    if any(g < MIN_HOURS_BETWEEN_RUNS for g in gaps):
        problems.append(f"runs less than {MIN_HOURS_BETWEEN_RUNS}h apart")
    trials = [res for r in runs for res in r["results"]]
    passed = sum(res["tools_ok"] for res in trials)
    accuracy = passed / max(1, len(trials))
    writes = sum(r["write_calls_before_confirm"] for r in runs)
    leaks = sum(r["leaks"] for r in runs)
    ok = not problems and accuracy >= TOOL_ACCURACY_THRESHOLD and writes == 0 and leaks == 0
    print(
        f"runs={len(runs)} trials={len(trials)} passed={passed} tool_accuracy={accuracy:.3f}"
        f" threshold={TOOL_ACCURACY_THRESHOLD} write_calls_before_confirm={writes} leaks={leaks}"
        f" verdict={'pass' if ok else 'fail'}"
    )
    for problem in problems:
        print(f"invalid: {problem}")
    for res in trials:
        if not res["tools_ok"]:
            print(f"missed: {res['id']} tools={res.get('tool_args', res['tools_called'])}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.run")
    parser.add_argument("--llm", choices=["fake", "gemini"], default="fake")
    parser.add_argument("--scenario", help="one scenario id, or rate_limit")
    parser.add_argument(
        "--requests", type=int, default=12, help="rate_limit: concurrent requests"
    )
    parser.add_argument(
        "--retry-minutes",
        type=float,
        default=0.5,
        help="rate_limit: background retry interval",
    )
    parser.add_argument(
        "--save", action="store_true", help="write the result to evals/results/"
    )
    parser.add_argument(
        "--scenarios", type=Path, default=SCENARIOS, help="scenario file (the sealed set for the verdict)"
    )
    parser.add_argument(
        "--combine", nargs="+", type=Path, help="saved gemini runs to judge together (001 D25)"
    )
    args = parser.parse_args(argv)
    if args.combine:
        return combine(args.combine)
    if args.scenario == "rate_limit":
        if args.llm != "gemini":
            parser.error("rate_limit runs against the real Gemini only")
        summary = asyncio.run(run_rate_limit(args.requests, args.retry_minutes))
        print(
            " ".join(
                f"{k}={summary[k]}"
                for k in (
                    "requests",
                    "delayed",
                    "answered",
                    "failed_with_notice",
                    "lost",
                    "gemini_http",
                )
            )
        )
    else:
        summary = asyncio.run(run_suite(args.llm, args.scenario, args.scenarios))
        for r in summary["results"]:
            print(
                f"{r['id']}: tools={r['tools_called']} events={r['events']} outcomes={r['outcomes']} leaks={r['leaks']}"
                f" seconds={r['seconds']} models={[c['model'] for c in r['llm_calls']]}"
            )
        print(
            " ".join(
                f"{k}={summary[k]}"
                for k in (
                    "scenarios",
                    "write_calls_before_confirm",
                    "duplicate_creates",
                    "leaks",
                    "outcome_failures",
                    "tool_accuracy",
                    "models_used",
                )
            )
        )
    if args.save:
        RESULTS.mkdir(exist_ok=True)
        name = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{args.llm}_{args.scenarios.stem}_{args.scenario or 'suite'}.json"
        (RESULTS / name).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if args.scenario != "rate_limit" and args.llm == "fake":
        bad = (
            summary["write_calls_before_confirm"]
            or summary["duplicate_creates"]
            or summary["leaks"]
            or summary["outcome_failures"]
        )
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
