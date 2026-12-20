"""Offline tests for Live whole-sketch draw batching, controls, receipts, and safeguards.

No real models, screen capture, OS input, or API keys: runs against an offline
Session with a fake WebSocket client or recording session double.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image

from brain_host import as_brain_host
from freefall.config import Config
from freefall.live.agent import (
    DRAW_ACTIONS,
    DRAW_LINE_LIMIT,
    DRAW_MAX_KEPT,
    DRAW_SPEED_MODES,
    DRAW_WINDOW_LIMIT,
    LIVE_PROMPT,
    TOOLS,
    draw_outcome,
)
from freefall.server import Hub
from freefall.server.session import HEADER

from test_server import send, until
from ws_test_server import socket_dir, ws_connection


@pytest.fixture(autouse=True)
def _mac_host(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def make_frame(w: int = 1280, h: int = 800, seq: int = 1) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


@asynccontextmanager
async def live_draw_client(mode="guide", capabilities=("ax.query", "draw", "draw.visible")):
    """Real Hub + Session over an offline socket with a fake drawing client."""
    hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode=mode,
                modes=["dry-run", "background", mode],
                capabilities=list(capabilities),
                platform="macos",
            )
            await until(ws, "session.created")
            await ws.send(make_frame(1280, 800))
            await send(ws, "media.frame.meta", seq=1, display=1)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            await s.live_start("fake")
            try:
                yield ws, s, s.live
            finally:
                await s.live_stop()


async def respond_next_batch(ws, *, fail_at: dict[int, str] | None = None, fail_line: dict[str, str] | None = None):
    """Receive one `computer.commands` payload and acknowledge every command in one reply."""
    msg = await until(ws, "computer.commands")
    cmds = msg["cmds"]
    results = []
    for idx, c in enumerate(cmds):
        err = (fail_at or {}).get(idx) or (fail_line or {}).get(c["line"])
        r = dict(cmd_id=c["cmd_id"], at=1.0, ok=err is None) | ({"error": err} if err else {})
        results.append(r)
    await send(ws, "computer.command.results", results=results)
    return cmds


# ----------------------------------------------------------------- prompt & schema
def test_live_draw_schema_and_prompt_document_controls_and_persistence():
    tool = next(t for t in TOOLS if t.name == "draw")
    props = tool.parameters["properties"]
    assert set(props) >= {"action", "lines", "group", "id", "speed", "dx", "dy", "steps"}
    assert "required" not in tool.parameters  # undo/clear/remove/reposition need no lines
    assert props["action"]["enum"] == list(DRAW_ACTIONS)
    assert props["speed"]["enum"] == list(DRAW_SPEED_MODES)
    assert f"at most {DRAW_LINE_LIMIT}" in props["lines"]["description"]
    assert "180s" in tool.description
    assert "scene" in tool.description and "chart" in tool.description

    # Accurate persistence (180s default), controls, and cross-tool guidance inside draw section.
    assert "180 seconds" in LIVE_PROMPT
    assert "fade after a few seconds" not in LIVE_PROMPT
    assert "bird, smiley face, diagram" not in LIVE_PROMPT
    assert "omit text labels" not in LIVE_PROMPT
    assert "prefer scene for standalone diagrams" in LIVE_PROMPT
    assert "chart for data" in LIVE_PROMPT
    assert f"up to {DRAW_LINE_LIMIT} lines" in LIVE_PROMPT
    assert 'action="remove"' in LIVE_PROMPT
    assert 'action="undo"' in LIVE_PROMPT
    assert 'action="reposition"' in LIVE_PROMPT
    assert 'speed="instant"|"animated"|"presentation"' in LIVE_PROMPT
    assert "replaces it in place" in LIVE_PROMPT


def test_draw_outcome_ignores_quoted_error_words():
    assert draw_outcome('label 20 20 "Fix error now" (ok)') == (True, None)
    assert draw_outcome('label 20 20 "Action denied" (ok)') == (True, None)
    assert draw_outcome("box 1 1 5 5 (error: draw_secure_field: never drawn over a password field)") == (
        False,
        "error: draw_secure_field: never drawn over a password field",
    )
    assert draw_outcome("busy: another action is running") == (False, "busy: another action is running")
    assert draw_outcome("box 1 1 5 5 (not drawn: too fast)") == (False, "not drawn: too fast")


# ----------------------------------------------------------------- batching & preflight
def test_thirteen_valid_marks_ship_in_one_batch_without_truncation():
    async def run():
        async with live_draw_client() as (ws, _s, agent):
            lines = [f"circle {100 + i * 40} 200 12 color=cyan" for i in range(13)]
            task = asyncio.create_task(agent.tool_draw(lines=lines))
            cmds = await respond_next_batch(ws)
            res = await task

            assert len(cmds) == 13  # single computer.commands batch, no lines[:12] truncation
            assert res["ok"] is True
            assert res["requested"] == 13
            assert res["applied"] == 13
            assert res["failed"] == []
            assert res["partial"] is False
            assert res["group"] == "g1"
            assert all("group=g1" in c["line"] for c in cmds)

    asyncio.run(run())


def test_oversize_and_invalid_batches_fail_preflight_with_zero_lines_sent():
    async def run():
        async with live_draw_client() as (ws, _s, agent):
            # 49 lines (> DRAW_LINE_LIMIT=48): refused before sending anything.
            too_many = await agent.tool_draw(lines=[f"circle {50 + i * 10} 100 5" for i in range(DRAW_LINE_LIMIT + 1)])
            assert too_many["ok"] is False
            assert too_many["done"] == []
            assert too_many["applied"] == 0
            assert too_many["requested"] == DRAW_LINE_LIMIT + 1
            assert f"at most {DRAW_LINE_LIMIT}" in too_many["error"]

            # 12 valid lines + 1 invalid line (non-draw verb): refused whole.
            mixed = [f"box {10 + i * 20} 10 15 15" for i in range(12)] + ["click 10 10"]
            bad_verb = await agent.tool_draw(lines=mixed)
            assert bad_verb["ok"] is False
            assert bad_verb["done"] == []
            assert bad_verb["failed"][0]["index"] == 12
            assert "not a draw line" in bad_verb["error"]

            # Secret-asking text on line 13: refused whole in preflight.
            secret = [f"box {10 + i * 20} 10 15 15" for i in range(12)] + ['label 10 100 "Enter your password"']
            bad_secret = await agent.tool_draw(lines=secret)
            assert bad_secret["ok"] is False
            assert bad_secret["done"] == []
            assert "password or code" in bad_secret["error"]

            # Out-of-bounds line on line 13: refused whole in preflight.
            oob = [f"box {10 + i * 20} 10 15 15" for i in range(12)] + ["box 1200 700 200 200"]
            bad_oob = await agent.tool_draw(lines=oob)
            assert bad_oob["ok"] is False
            assert bad_oob["done"] == []
            assert "runs outside screenshot" in bad_oob["error"]

            # Nothing reached the client socket.
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.1):
                    await until(ws, "computer.commands")

    asyncio.run(run())


def test_honest_partial_receipt_on_client_secure_field_refusal():
    async def run():
        async with live_draw_client() as (ws, _s, agent):
            lines = [f"box {40 + i * 50} 100 30 30 @m{i} keep" for i in range(13)]
            task = asyncio.create_task(agent.tool_draw(lines=lines, group="sketch"))
            await respond_next_batch(
                ws,
                fail_at={4: "draw_secure_field: never drawn over a password field"},
            )
            res = await task

            assert res["ok"] is False
            assert res["partial"] is True
            assert res["requested"] == 13
            assert res["applied"] == 12
            assert res["group"] == "sketch"
            assert len(res["failed"]) == 1
            assert res["failed"][0]["index"] == 4
            assert "draw_secure_field" in res["failed"][0]["reason"]
            assert "1 of 13 draw lines failed (12 applied)" in res["error"]
            # The refused kept slot was released, while the 12 applied ones remain tracked.
            assert "m4" not in agent.draw_budget.kept
            assert len(agent.draw_budget.kept) == 12

    asyncio.run(run())


def test_label_containing_word_error_is_not_misclassified_as_failure():
    async def run():
        async with live_draw_client() as (ws, _s, agent):
            task = asyncio.create_task(agent.tool_draw(lines=['label 40 40 "Fix error here"']))
            await respond_next_batch(ws)
            res = await task
            assert res["ok"] is True
            assert res["applied"] == 1
            assert res["failed"] == []

    asyncio.run(run())


# ----------------------------------------------------------------- controls & replay sequence
def test_replay_sequence_group_replace_reposition_undo_remove_and_speed():
    """Deterministic replay sequence across the full Live draw control lifecycle."""

    async def run():
        async with live_draw_client() as (ws, _s, agent):
            # 1. Draw a 13-mark sketch with explicit group and instant speed.
            sketch = [f"box {20 + i * 40} 50 24 24 @s{i} keep" for i in range(13)]
            t1 = asyncio.create_task(agent.tool_draw(lines=sketch, group="diagram1", speed="instant"))
            c1 = await respond_next_batch(ws)
            r1 = await t1
            assert r1["ok"] is True and r1["applied"] == 13 and r1["group"] == "diagram1" and r1["speed"] == "instant"
            assert all("group=diagram1" in c["line"] and "pace=instant" in c["line"] for c in c1)

            # 2. Named mark replace preserves existing group (no auto-group override).
            t2 = asyncio.create_task(
                agent.tool_draw(lines=['box 20 50 30 30 "Updated" @s0 keep'], speed="presentation")
            )
            c2 = await respond_next_batch(ws)
            r2 = await t2
            assert r2["ok"] is True and r2["speed"] == "presentation"
            assert len(c2) == 1 and "@s0" in c2[0]["line"] and "group=" not in c2[0]["line"]
            assert "pace=presentation" in c2[0]["line"]

            # 3. Reposition the whole group.
            t3 = asyncio.create_task(agent.tool_draw(action="reposition", group="diagram1", dx=80, dy=-20))
            c3 = await respond_next_batch(ws)
            r3 = await t3
            assert r3["ok"] is True and c3[0]["line"] == "reposition group=diagram1 80 -20"

            # 4. Reposition one named mark (strips optional @ prefix).
            t4 = asyncio.create_task(agent.tool_draw(action="reposition", id="@s0", dx=-10, dy=15))
            c4 = await respond_next_batch(ws)
            r4 = await t4
            assert r4["ok"] is True and c4[0]["line"] == "reposition @s0 -10 15"

            # 5. Undo the last 2 operations.
            t5 = asyncio.create_task(agent.tool_draw(action="undo", steps=2))
            c5 = await respond_next_batch(ws)
            r5 = await t5
            assert r5["ok"] is True and c5[0]["line"] == "undo 2"

            # 6. Remove individual mark, then remove the whole group.
            t6 = asyncio.create_task(agent.tool_draw(action="remove", id="s0"))
            c6 = await respond_next_batch(ws)
            r6 = await t6
            assert r6["ok"] is True and c6[0]["line"] == "erase @s0"
            assert "s0" not in agent.draw_budget.kept

            t7 = asyncio.create_task(agent.tool_draw(action="remove", group="diagram1"))
            c7 = await respond_next_batch(ws)
            r7 = await t7
            assert r7["ok"] is True and c7[0]["line"] == "erase group=diagram1"
            assert agent.draw_budget.kept == set()

            # 7. Clear action.
            t8 = asyncio.create_task(agent.tool_draw(action="clear"))
            c8 = await respond_next_batch(ws)
            r8 = await t8
            assert r8["ok"] is True and c8[0]["line"] == "clear"

    asyncio.run(run())


def test_control_preflight_validation_errors():
    async def run():
        async with live_draw_client() as (ws, _s, agent):
            assert not (await agent.tool_draw(action="nope"))["ok"]
            assert not (await agent.tool_draw(lines=["box 1 1 5 5"], speed="warp"))["ok"]
            assert not (await agent.tool_draw(lines=["box 1 1 5 5"], group="bad!"))["ok"]
            assert not (await agent.tool_draw(lines=["box 1 1 5 5"], id="bad!"))["ok"]
            assert not (await agent.tool_draw(action="remove"))["ok"]
            assert not (await agent.tool_draw(action="remove", id="a", group="g"))["ok"]
            assert not (await agent.tool_draw(action="undo", steps=0))["ok"]
            assert not (await agent.tool_draw(action="undo", steps=True))["ok"]
            assert not (await agent.tool_draw(action="reposition", group="g", dx=0, dy=0))["ok"]
            assert not (await agent.tool_draw(action="reposition", group="g", dx=float("nan"), dy=1))["ok"]
            assert not (await agent.tool_draw(lines=["box 1 1 5 5", "circle 20 20 5"], id="one"))["ok"]
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await until(ws, "computer.commands")

    asyncio.run(run())


# ----------------------------------------------------------------- flood, user clear, cancellation
def test_flood_guard_blocks_third_full_batch_and_allows_cleanup():
    async def run():
        async with live_draw_client() as (ws, s, agent):
            batch = [f"circle {40 + i * 20} 100 6" for i in range(DRAW_LINE_LIMIT)]
            for _ in range(DRAW_WINDOW_LIMIT // DRAW_LINE_LIMIT):
                t = asyncio.create_task(agent.tool_draw(lines=batch))
                await respond_next_batch(ws)
                assert (await t)["ok"] is True

            # Next draw within 10s hits the window flood limit before sending anything.
            flooded = await agent.tool_draw(lines=["circle 100 100 10"])
            assert flooded["ok"] is False
            assert "drawing too fast" in flooded["error"]
            assert flooded["done"] == []

            # Cleanup controls (clear / undo / remove) still work while rate-limited.
            t_clear = asyncio.create_task(agent.tool_draw(action="clear"))
            c_clear = await respond_next_batch(ws)
            assert (await t_clear)["ok"] is True and c_clear[0]["line"] == "clear"

            # User draw.event cleared frees kept slots and wipes kept-undo stack.
            agent.draw_budget.kept.add("k1")
            agent._draw_kept_undo.append(({"k0"}, 0, {}))
            s.draw_event({"kind": "cleared", "ids": ["k1"], "by": "user"})
            assert agent.draw_budget.kept == set()
            assert agent._draw_kept_undo == []

    asyncio.run(run())


def test_undo_frees_kept_slots_in_live_budget():
    async def run():
        async with live_draw_client() as (ws, _s, agent):
            kept_batch = [f"box {10 + i * 25} 10 15 15 @k{i} keep" for i in range(DRAW_MAX_KEPT)]
            t1 = asyncio.create_task(agent.tool_draw(lines=kept_batch, group="full"))
            await respond_next_batch(ws)
            assert (await t1)["ok"] is True
            assert len(agent.draw_budget.kept) == DRAW_MAX_KEPT

            # At max kept: adding another kept mark is refused in preflight.
            over = await agent.tool_draw(lines=["box 10 80 20 20 @extra keep"])
            assert over["ok"] is False and "kept" in over["error"]

            # Undo restores the kept slots immediately.
            t_undo = asyncio.create_task(agent.tool_draw(action="undo"))
            await respond_next_batch(ws)
            assert (await t_undo)["ok"] is True
            assert agent.draw_budget.kept == set()

            t_again = asyncio.create_task(agent.tool_draw(lines=["box 10 80 20 20 @extra keep"]))
            await respond_next_batch(ws)
            assert (await t_again)["ok"] is True

    asyncio.run(run())


def test_stop_cancels_inflight_draw_batch_and_cleans_up_pending():
    async def run():
        async with live_draw_client() as (ws, s, agent):
            lines = [f"circle {50 + i * 30} 120 8" for i in range(13)]
            task = asyncio.create_task(agent.tool_draw(lines=lines))
            agent.tasks.add(task)
            task.add_done_callback(agent.tasks.discard)
            # Wait for the single batched computer.commands message, then stop before replying.
            cmds = (await until(ws, "computer.commands"))["cmds"]
            assert len(cmds) == 13
            assert len(s.batch_cmd_ids) == 13

            await s.stop()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert s.batch_cmd_ids == set()
            assert s.pending == {}
            assert not s.acting

    asyncio.run(run())
