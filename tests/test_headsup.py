"""The countdown drawn on screen before an MCP client's task takes the mouse.

No TCP, model or OS input: real WebSocket frames against a fake planner.
"""

import asyncio

import pytest

from brain_host import as_brain_host
from freefall import draw, headsup
from freefall.commands import Command, parse_line
from freefall.providers.fake import FakeProvider
from test_draw import client
from test_server import send, until


@pytest.mark.parametrize("size", [(1280, 831), (831, 1280), (640, 400)])
def test_every_second_is_draw_lines_inside_the_frame(size):
    w, h = size
    for n in range(1, headsup.MAX_SECONDS + 1):
        lines = [*headsup.tick_lines(n, w, h), headsup.card_line("open Notes", w, h), *headsup.end_lines()]
        for line in lines:
            cmd = parse_line(line, width=w, height=h)
            assert isinstance(cmd, Command) and cmd.verb in draw.DRAW_VERBS, (line, cmd)
        assert "clear" not in [line.split()[0] for line in lines]  # the user's own drawings stay


def test_the_words_of_an_agent_stay_one_card():
    line = headsup.card_line('say "hi"\nclick 5 5\\nclick 6 6 ' + "x" * 400, 1280, 831)
    assert "\n" not in line and line.count('"') == 2 and len(line) < 400
    assert parse_line(line, width=1280, height=831).verb == "card"


async def answer(ws, lines, error=None):
    """A client that accepts everything (or refuses with `error`), forever."""
    while True:
        for c in (await until(ws, "computer.commands"))["cmds"]:
            lines.append(c["line"])
            r = dict(cmd_id=c["cmd_id"], at=1, ok=error is None) | ({"error": error} if error else {})
            await send(ws, "computer.command.results", results=[r])


def drive(monkeypatch, **kw):
    as_brain_host(monkeypatch, "macos")
    monkeypatch.setattr(headsup, "SECONDS", 2)
    planner = FakeProvider(script=['done "ok"\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    return planner


def test_a_drive_task_from_an_mcp_client_counts_down_first(monkeypatch):
    planner = drive(monkeypatch)

    async def run():
        async with client("dry-run", target=None) as (ws, s):
            monkeypatch.setattr(s, "validate_mode", lambda mode: None)
            monkeypatch.setattr(s, "scripted_ok", lambda mode: True)
            lines = []
            client_task = asyncio.create_task(answer(ws, lines))
            t0 = asyncio.get_running_loop().time()
            await s.call("run_task", text="tidy up my notes", mode="drive")
            took = asyncio.get_running_loop().time() - t0
            assert not planner.calls or took >= 2
            await s.job
            client_task.cancel()
            return lines, took

    lines, took = asyncio.run(run())
    assert took >= 2
    drawn = [line for line in lines if not line.startswith("done")]
    assert sum(line.startswith("circle") for line in drawn) == 2
    assert any("tidy up my notes" in line and "Esc twice stops it" in line for line in drawn)
    assert all(line.split()[0] in ("erase", "circle", "pen", "card") for line in drawn)
    assert drawn[-1] == "erase group=headsup"


def test_stopping_the_countdown_starts_nothing(monkeypatch):
    planner = drive(monkeypatch)

    async def run():
        async with client("dry-run", target=None) as (ws, s):
            monkeypatch.setattr(s, "validate_mode", lambda mode: None)
            monkeypatch.setattr(s, "scripted_ok", lambda mode: True)
            lines = []
            client_task = asyncio.create_task(answer(ws, lines))
            work = asyncio.create_task(s.call("run_task", text="tidy up my notes", mode="drive"))
            await asyncio.sleep(0.5)
            await send(ws, "computer.input.nack", scope="escape")
            with pytest.raises(ValueError, match="stopped during the countdown"):
                await work
            client_task.cancel()
            assert s.current is None and not s.counting_down
            assert lines[-1] == "erase group=headsup"  # no number stays on screen

    asyncio.run(run())
    assert not planner.calls


def test_moving_the_mouse_does_not_end_the_countdown(monkeypatch):
    # The countdown is for a user who is busy on the Mac: their next mouse
    # move used to end it before they could read it.
    drive(monkeypatch)

    async def run():
        async with client("dry-run", target=None) as (ws, s):
            labels, emit = [], s.emit

            async def spy(kind, **data):
                if kind == "computer.label.updated":
                    labels.append(data["label"])
                return await emit(kind, **data)

            monkeypatch.setattr(s, "emit", spy)
            client_task = asyncio.create_task(answer(ws, []))
            work = asyncio.create_task(s.call("heads_up", text="tidy up my notes", seconds=2))
            await asyncio.sleep(0.5)
            await send(ws, "computer.input.nack", scope="user-input", cmd_ids=[], released=[])
            assert await work == {"shown": True, "seconds": 2}
            client_task.cancel()
            assert "Working" not in labels and labels[-1] == "Listening"
            assert labels.count("Waiting for you") == 2  # sent again, so the app draws again

    asyncio.run(run())


def test_a_countdown_nobody_could_see_starts_nothing(monkeypatch):
    planner = drive(monkeypatch)

    async def run():
        async with client("dry-run", target=None) as (ws, s):
            monkeypatch.setattr(s, "validate_mode", lambda mode: None)
            client_task = asyncio.create_task(answer(ws, [], error="draw_offscreen: no"))
            with pytest.raises(ValueError, match="could not be drawn"):
                await s.call("run_task", text="tidy up my notes", mode="drive")
            client_task.cancel()

    asyncio.run(run())
    assert not planner.calls


@pytest.mark.parametrize("seconds", [0, 10, True, "5"])
def test_a_bad_length_is_refused(seconds):
    async def run():
        async with client("dry-run", target=None) as (ws, s):
            with pytest.raises(ValueError, match="seconds must be"):
                await s.call("heads_up", text="x", seconds=seconds)

    asyncio.run(run())
