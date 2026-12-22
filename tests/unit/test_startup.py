"""What the agent's startup does with Baldur (002 D11)."""

from __future__ import annotations

from unittest.mock import patch

from app.settings import Settings
from evals.fake_llm import ScriptedLLM
from tests.helpers import running_app


async def test_startup_with_the_real_model_runs_baldur_init_once_before_building_it(tmp_path):
    order: list[str] = []
    with (
        patch("app.main.baldur.init", autospec=True, side_effect=lambda: order.append("init")) as init,
        patch("app.main.GeminiChat", autospec=True, side_effect=lambda settings: order.append("model")) as model,
    ):
        async with running_app(tmp_path, llm=None):
            pass
    assert order == ["init", "model"]
    init.assert_called_once_with()
    model.assert_called_once_with(Settings(data_dir=tmp_path))


async def test_startup_with_a_given_model_leaves_baldur_alone(tmp_path):
    with (
        patch("app.main.baldur.init", autospec=True) as init,
        patch("app.main.GeminiChat", autospec=True) as model,
    ):
        async with running_app(tmp_path, ScriptedLLM()):
            pass
    init.assert_not_called()
    model.assert_not_called()
