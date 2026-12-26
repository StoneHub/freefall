"""A turn the app refused whole is not one of the task's turns.

The client refuses a click when the screen changed around it while the model
thought (`stale_target`): nothing is posted and the model looks again. Real
Drive runs lost two to four of their ten turns to it, and all of those ended as
out of turns with the work half done.
"""

import asyncio

from freefall.brain.loop import REFUSED_TURNS_FREE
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


def test_a_turn_that_did_something_before_the_refusal_counts():
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            asked = []
            b = planner(s, asked=asked)
            b.cfg.max_turns = 1
            b.provider.scripts = ["press down\nclick 10 10\n"] * 3
            work = asyncio.create_task(b.run("press the button"))
            await answer(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await refuse(ws, 0)
            result = await asyncio.wait_for(work, 5)
            assert result.status == "max_turns" and len(asked) == 1

    asyncio.run(run())
