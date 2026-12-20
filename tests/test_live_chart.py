import asyncio
import os

import pytest

from freefall.config import Config
from freefall.live.chart import ChartTools, chart_scene
from freefall.live.glint import from_config

DATA = {"title": "Weekly output", "labels": ["Mon", "Tue", "Wed", "Thu", "Fri"], "values": [14, 22, 19, 31, 36]}


@pytest.mark.parametrize("style", ["line", "bar", "area"])
def test_chart_uses_series_order_not_unique_categories(style):
    result = chart_scene(title="Output", labels=["A", "A"], values=[-1, 0.5], style=style)
    assert result["chart"] == {"style": style, "labels": ["A", "A"], "values": [-1, 0.5]}


@pytest.mark.parametrize(
    "bad",
    [
        {"title": " "},
        {"labels": ["Mon"]},
        {"style": "svg"},
        {"labels": ["界" * 27] * 5},
        {"values": [False] * 5},
        {"values": [float("nan")] * 5},
        {"values": ["1"] * 5},
        {"values": [float("inf")] * 5},
        {"values": [0] * 65, "labels": ["a"] * 65},
    ],
)
def test_invalid_series_rejected_before_host(bad):
    with pytest.raises(ValueError):
        chart_scene(**(DATA | bad))


@pytest.mark.skipif(not os.environ.get("FREEFALL_TEST_GLINT_MCP"), reason="set FREEFALL_TEST_GLINT_MCP")
def test_chart_headless():
    async def run():
        host = from_config(Config(glint_mcp_bin=os.environ["FREEFALL_TEST_GLINT_MCP"]))
        chart = ChartTools(host)
        try:
            result = await chart.call("chart", DATA)
            assert result["ok"] and not result["on_screen"] and result["kind"] == "chart", result
            before = await host.glint("workspace_get")
            assert before["scene"]["chart"]["values"] == DATA["values"]
            assert not (await chart.call("chart", DATA | {"labels": []}))["ok"]
            await chart.close()
            assert await host.glint("workspace_get") == before
        finally:
            await host.close()

    asyncio.run(run())


def test_gemini_setup_has_one_structure_for_each_task():
    from freefall.live import TOOLS
    from freefall.live.glint import GlintTools
    from freefall.providers.gemini_live import LiveSessionConfig, build_setup_message

    tools = [*TOOLS, *GlintTools.tools, *ChartTools.tools]
    setup = build_setup_message("gemini-live-1", LiveSessionConfig(), tools=tools)["setup"]
    specs = setup["tools"][0]["functionDeclarations"]
    names = [spec["name"] for spec in specs]
    assert len(names) == len(set(names))
    assert {"scene", "scene_view", "chart", "draw"} <= set(names)
    chart = next(spec for spec in specs if spec["name"] == "chart")
    assert chart["parameters"]["properties"]["values"]["items"] == {"type": "number"}


@pytest.mark.skipif(not os.environ.get("FREEFALL_TEST_GLINT_MCP"), reason="set FREEFALL_TEST_GLINT_MCP")
def test_live_event_loop_chart_then_diagram():
    from test_live import local_session
    from test_live_glint import live_call

    async def run():
        s, _ = local_session()
        s.cfg.glint_mcp_bin = os.environ["FREEFALL_TEST_GLINT_MCP"]
        s.mode = "guide"
        await s.live_start()
        try:
            assert "chart" in s.live.backend.tools
            result = await live_call(s, "chart", DATA, "chart-1")
            assert result["ok"] and result["kind"] == "chart" and not result["on_screen"]
            diagram = {"op": "diagram", "title": "Flow", "nodes": [{"id": "a", "label": "First"}]}
            result = await live_call(s, "scene", diagram, "flow-1")
            assert result["ok"] and result["kind"] == "diagram"
            assert not s.acted
        finally:
            await s.live_stop()

    asyncio.run(run())
