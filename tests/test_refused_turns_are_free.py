"""A turn the app refused whole is not one of the task's turns.

The client refuses a click when the screen changed around it while the model
thought (`stale_target`): nothing is posted and the model looks again. Real
Drive runs lost two to four of their ten turns to it, and all of those ended as
out of turns with the work half done.
"""

import asyncio

import pytest

from freefall.brain.loop import REFUSED_TURNS_FREE
from freefall.commands import parse_line
from freefall.server.dispatch import never_posted
from test_server import client, until
from test_window_out_of_sight import answer, picture, planner


async def refuse(ws, i, line="click 10 10"):
    command = (await until(ws, "computer.commands"))["cmds"][0]
    assert command["line"] == line
    await answer(ws, command, "stale_target")
    await picture(ws, 18 + i, "black" if i % 2 else "white")


def test_refused_turns_leave_the_task_its_own_turns():
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            asked = []
            b = planner(s, asked=asked)
            b.cfg.max_turns = 1
            b.provider.scripts = ["click 10 10\n"] * 3 + ['click 10 10\ndone "ok"\n']
            work = asyncio.create_task(b.run("press the button"))
            for i in range(3):
                await refuse(ws, i)
            command = (await until(ws, "computer.commands"))["cmds"][0]
            await answer(ws, command)
            await picture(ws, 30, "black")
            await answer(ws, (await until(ws, "computer.commands"))["cmds"][0])
            result = await asyncio.wait_for(work, 5)
            assert result.status == "done" and result.turns == 4
            assert "Turn 4 of 4." in asked[3]  # the model is told the turns it really has

    asyncio.run(run())


def test_a_place_that_never_holds_still_still_ends_the_task():
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            asked = []
            b = planner(s, asked=asked)
            b.cfg.max_turns = 1
            b.provider.scripts = ["click 10 10\n"] * (REFUSED_TURNS_FREE + 5)
            work = asyncio.create_task(b.run("press the button"))
            for i in range(REFUSED_TURNS_FREE + 1):
                await refuse(ws, i)
            result = await asyncio.wait_for(work, 5)
            assert result.status == "max_turns" and len(asked) == REFUSED_TURNS_FREE + 1

    asyncio.run(run())


@pytest.mark.parametrize("before", ["press down", "move 40 40"])
def test_a_turn_that_did_something_before_the_refusal_counts(before):
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            asked = []
            b = planner(s, asked=asked)
            b.cfg.max_turns = 1
            b.provider.scripts = [before + "\nclick 10 10\n"] * 3
            work = asyncio.create_task(b.run("press the button"))
            await answer(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await refuse(ws, 0)
            result = await asyncio.wait_for(work, 5)
            assert result.status == "max_turns" and len(asked) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "line, error, free",
    [
        ("click 10 10", "stale_target", True),
        ("press return", "stale_target", True),
        ("drag 10 10 40 40", "stale_target", True),
        # It may have clicked the field, then found the focus elsewhere.
        ('type #1 "test"', "stale_target", False),
        ("press #1", "stale_target", False),
        ('type "a long text"', "stale_target", False),
        # The brain kept it back: the client sends no pictures.
        ('type "test"', "held: the app is not sending the screen (away); wait until it does", True),
        ("click 10 10", "off_target_window", False),
        ("click 10 10", None, False),
    ],
)
def test_only_a_line_that_was_surely_not_posted_is_free(line, error, free):
    field = {1: {"role": "AXTextField", "title": "Name"}}
    assert never_posted(error, parse_line(line, width=128, height=96, elements=field)) is free
