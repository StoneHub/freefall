"""On-demand capture wake and stale-frame freshness in Session.

Synthetic frames and fake WebSocket/models only: no real capture or OS input.
"""

import asyncio
import json

import pytest

from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server.session import IDLE_FRAME_STALE_S, Session
from test_server import ack, client, frame, send, until


class FakeWS:
    def __init__(self):
        self.events: list[dict] = []
        self.queue: asyncio.Queue[dict] = asyncio.Queue()

    async def send(self, msg):
        if isinstance(msg, str):
            ev = json.loads(msg)
            self.events.append(ev)
            await self.queue.put(ev)


async def wait_event(ws: FakeWS, kind: str, **want):
    async with asyncio.timeout(3):
        while True:
            ev = await ws.queue.get()
            if ev["type"] == kind and all(ev["data"].get(k) == v for k, v in want.items()):
                return ev["data"]


def test_observe_wakes_idle_client_when_ring_is_empty():
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake", decider="fake"), ws)
        try:
            await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
            await wait_event(ws, "computer.label.updated", label="Listening")
            assert s.ring.newest() is None

            obs = asyncio.create_task(s.call("observe"))
            await wait_event(ws, "computer.label.updated", label="Thinking")
            assert not obs.done()

            s.media(frame(1))
            result = await asyncio.wait_for(obs, 2)
            assert result["seq"] == 1
            assert result["label"] == "Listening"
            await wait_event(ws, "computer.label.updated", label="Listening")
        finally:
            await s.close()

    asyncio.run(run())


def test_observe_rejects_stale_pre_idle_frame_and_waits_for_fresh_one():
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake", decider="fake"), ws)
        try:
            await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
            await wait_event(ws, "computer.label.updated", label="Listening")

            # Push a frame from "10 minutes ago" before capture paused for idle.
            s.media(frame(1))
            old = s.ring.newest()
            old.t = s.clock.now() - (IDLE_FRAME_STALE_S + 600.0)

            obs = asyncio.create_task(s.call("observe"))
            await wait_event(ws, "computer.label.updated", label="Thinking")
            await asyncio.sleep(0.05)
            assert not obs.done(), "observe must not return a 10-minute-old pre-idle frame"

            s.media(frame(2))
            result = await asyncio.wait_for(obs, 2)
            assert result["seq"] == 2
            await wait_event(ws, "computer.label.updated", label="Listening")
        finally:
            await s.close()

    asyncio.run(run())


def test_input_text_append_waits_for_fresh_frame_instead_of_stale_pre_idle_frame(monkeypatch):
    seen_seqs: list[int] = []

    class RecordingProvider(FakeProvider):
        async def stream(self, *args, **kwargs):
            seen_seqs.append(s_ref[0].ring.newest().seq)
            yield 'done "ok"\n'

    s_ref: list[Session] = []
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: RecordingProvider())

    async def run():
        async with client("dry-run", decider="fake") as (ws, s):
            s_ref.append(s)
            old = s.ring.newest()
            old.t = s.clock.now() - (IDLE_FRAME_STALE_S + 600.0)

            await send(ws, "input.text.append", text="check the screen")
            await until(ws, "computer.label.updated", label="Thinking")
            await asyncio.sleep(0.05)
            assert seen_seqs == [], "planner must wait for a fresh frame after idle"

            await ws.send(frame(18))
            cmd = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, cmd)
            await until(ws, "task.updated", state="done")
            assert seen_seqs == [18]

    asyncio.run(run())


@pytest.mark.usefixtures("unnamed_points_run")
def test_act_and_decide_wake_idle_client_when_ring_is_empty():
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake", decider="fake"), ws)
        try:
            await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
            await wait_event(ws, "computer.label.updated", label="Listening")

            # decide with empty ring wakes client and runs on fresh frame.
            dec = asyncio.create_task(
                s.call("decide", questions=[{"name": "q", "kind": "predicate", "instructions": "Ready?"}])
            )
            await wait_event(ws, "computer.label.updated", label="Thinking")
            assert not dec.done()
            s.media(frame(1))
            answers = await asyncio.wait_for(dec, 2)
            assert answers and answers[0]["name"] == "q"
            await wait_event(ws, "computer.label.updated", label="Listening")

            # Age frame 1 past idle staleness, then call act.
            s.ring.newest().t = s.clock.now() - (IDLE_FRAME_STALE_S + 60.0)
            act_task = asyncio.create_task(s.call("act", lines=["click 10 10"]))
            await wait_event(ws, "computer.label.updated", label="Thinking")
            await asyncio.sleep(0.05)
            assert not act_task.done()

            s.media(frame(2))
            cmds = await wait_event(ws, "computer.commands")
            assert cmds["cmds"][0]["frame_seq"] == 2
            await s.receive(
                json.dumps(
                    {
                        "type": "computer.command.results",
                        "data": {"results": [{"cmd_id": cmds["cmds"][0]["cmd_id"], "ok": True, "at": 1.0}]},
                    }
                )
            )
            out = await asyncio.wait_for(act_task, 2)
            assert out == ["click 10 10 (ok)"]
        finally:
            await s.close()

    asyncio.run(run())


def test_run_task_instant_command_wakes_the_capture_before_waiting_for_a_frame():
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake", decider="fake"), ws)
        try:
            await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
            await wait_event(ws, "computer.label.updated", label="Listening")
            assert s.ring.newest() is None

            await s.call("run_task", text="scroll down")
            await wait_event(ws, "computer.label.updated", label="Thinking")

            # The client wakes on that label and delivers frame 1.
            s.media(frame(1))
            cmds = await wait_event(ws, "computer.commands")
            await s.receive(
                json.dumps(
                    {
                        "type": "computer.command.results",
                        "data": {"results": [{"cmd_id": cmds["cmds"][0]["cmd_id"], "ok": True, "at": 1.0}]},
                    }
                )
            )
            await wait_event(ws, "task.updated", state="done")
        finally:
            await s.close()

    asyncio.run(run())
