"""The planner reads the client's newest report every turn. It used to get the
one from the start of the task: "Freefall is in front, pointer at (909, 162)"
for ten turns, whatever had come forward since."""

import asyncio

from test_server import client, send


def test_the_app_in_front_is_read_again_each_turn():
    async def run():
        async with client() as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Freefall", pointer={"x": 909, "y": 162})
            await asyncio.sleep(0.05)
            b = s.brain(planning=True)
            b.hints.append("another hint")
            first = b.turn_hints()
            assert "Freefall" in first[0] and first[-1] == "another hint"
            await send(ws, "client.state", held=[], frontmost_app="TextEdit", pointer={"x": 400, "y": 300})
            await asyncio.sleep(0.05)
            second = b.turn_hints()
            assert "TextEdit" in second[0] and "Freefall" not in second[0] and '"x": 400' in second[0]
            assert len(second) == len(first)  # replaced, never piled up

    asyncio.run(run())


def test_no_frames_names_a_shared_app_without_a_window():
    async def run():
        async with client() as (ws, s):
            b = s.brain(planning=True)
            assert "Screen Recording permission?" in b.no_frames()
            await send(ws, "client.state", held=[], shared_app_hidden=True)
            await asyncio.sleep(0.05)
            assert "no visible window" in b.no_frames() and "permission" not in b.no_frames()
            await send(ws, "client.state", held=[])  # the window is back
            await asyncio.sleep(0.05)
            assert "Screen Recording permission?" in b.no_frames()

    asyncio.run(run())
