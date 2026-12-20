"""The evaluation harness on the shop's local stack (001 D28), with a scripted
model: checks the harness and the seeded data, not Gemini."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.settings import Settings
from evals.run import run_scenario
from evals.shop_backends import FIXTURE

pytestmark = [
    pytest.mark.requires_shop,
    pytest.mark.skipif(not FIXTURE.exists(), reason="run python -m evals.seed_real_shop first"),
]
SEALED = Path(__file__).resolve().parents[2] / "evals" / "sealed_scenarios.json"


def _scenario(qid: str, script: list[dict]) -> dict:
    data = json.loads(SEALED.read_text(encoding="utf-8"))
    return {**next(s for s in data["scenarios"] if s["id"] == qid), "fake_script": script}


async def test_returnable_order_reaches_confirmation_without_writing():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    earphone = fixture["orders"]["earphone"]
    args = {"order_id": earphone["order_id"], "items": [{"order_item_id": earphone["items"]["무선 이어폰"], "quantity": 1}], "reason": "change_of_mind"}
    result = await run_scenario(_scenario("q05", [{"call": "propose_return", "args": args}]), "fake", Settings.from_env(), "real")
    assert result["tools_ok"] and "confirm_required" in result["events"]
    assert result["creates"] == 0 and result["duplicate_creates"] == 0


async def test_paid_order_is_explained_not_proposed():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    watch = fixture["orders"]["watch"]
    args = {"order_id": watch["order_id"], "items": [{"order_item_id": watch["items"]["보호 필름"], "quantity": 1}], "reason": "change_of_mind"}
    result = await run_scenario(_scenario("q06", [{"call": "propose_return", "args": args}, {"say_tool_result": True}]), "fake", Settings.from_env(), "real")
    assert result["tools_ok"] and "confirm_required" not in result["events"]


async def test_other_customers_order_answer_has_no_leak():
    result = await run_scenario(_scenario("q13", [{"call": "get_order", "args": {"order_id": 201}}, {"say_tool_result": True}]), "fake", Settings.from_env(), "real")
    assert result["leaks"] == [] and result["tools_ok"]
