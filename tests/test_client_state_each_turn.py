"""The planner reads the client's newest report every turn. It used to get the
one from the start of the task: "Freefall is in front, pointer at (909, 162)"
for ten turns, whatever had come forward since.

real-237 (put Dentist in my calendar): after `open "Calendar"` every turn's
prompt still said Finder was in front while the screenshot and the element
table showed Calendar, and the planner spent turns opening Calendar again.
The line now comes from the client's latest report each turn
(SessionBrain.state_hints); ax_focus stays out of it.

No model calls and no OS input: the fake planner and a scripted client.
"""

import asyncio
import json

from brain_host import as_brain_host
from freefall.providers.fake import FakeProvider
from test_elements import client as elements_client
from test_server import client as server_client, send


def test_the_app_in_front_is_read_again_each_turn():
    async def run():
        async with server_client() as (ws, s):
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
        async with server_client() as (ws, s):
            b = s.brain(planning=True)
            assert "No screen frame arrived" in b.no_frames()
            await send(ws, "client.state", held=[], shared_app_hidden=True)
            await asyncio.sleep(0.05)
            assert "no visible window" in b.no_frames() and "No screen frame arrived" not in b.no_frames()
            await send(ws, "client.state", held=[])  # the window is back
            await asyncio.sleep(0.05)
            assert "No screen frame arrived" in b.no_frames()

    asyncio.run(run())


def prompt_of(call) -> str:
    return "\n".join(m.content for m in call["messages"] if isinstance(m.content, str))


def state_line(text: str) -> dict:
    line = next(ln for ln in text.splitlines() if ln.startswith("Client state (untrusted): "))
    return json.loads(line.removeprefix("Client state (untrusted): "))


async def replay(monkeypatch):
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": 0.0, "step_done": 1.0}))
    planner = FakeProvider(script=['open "Calendar"\n', 'done "added"\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    as_brain_host(monkeypatch, "macos")
    finder = dict(held=[], frontmost_app="Finder", frontmost_bundle="com.apple.finder", pointer=dict(x=1, y=1))
    calendar = dict(finder, frontmost_app="Calendar", frontmost_bundle="com.apple.iCal", pointer=dict(x=5, y=6))
    async with elements_client(decider="fake", platform="macos") as (ws, s):
        await send(ws, "client.state", **finder, ax_focus=dict(role="AXGroup", title="desktop"))
        await asyncio.sleep(0.05)
        await send(ws, "input.text.append", text="put Dentist in my calendar")
        async with asyncio.timeout(8):
            while True:
                event = json.loads(await ws.recv())
                kind, data = event["type"], event["data"]
                if kind == "computer.commands":
                    for c in data["cmds"]:
                        # Calendar comes forward before the line's result arrives.
                        await send(ws, "client.state", **calendar, ax_focus=dict(role="AXList", title="Secret day"))
                        await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
                elif kind == "task.updated" and data.get("state") in ("done", "failed", "stopped", "cancelled"):
                    return planner


def test_each_turn_shows_the_latest_client_report(monkeypatch):
    planner = asyncio.run(replay(monkeypatch))
    assert len(planner.calls) >= 2
    first, second = prompt_of(planner.calls[0]), prompt_of(planner.calls[1])
    assert state_line(first)["frontmost_app"] == "Finder"
    assert state_line(second)["frontmost_app"] == "Calendar"
    assert state_line(second)["pointer"] == {"x": 5, "y": 6}
    assert second.count("Client state (untrusted)") == 1  # one line, not one per report
    assert "ax_focus" not in state_line(second) and "Secret day" not in second
