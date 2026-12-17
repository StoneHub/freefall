"""Esc twice, or a takeover, while the app holds the screen.

While the client holds screen frames the run waits for frames to flow again,
and that wait read only the hold's own deadline and the kill switch's flag. A
takeover was not read at all, and the caller turned whatever ended the wait
into a capture error, so a run the user had stopped reported "the app stopped
sending the screen" instead of stopping, and a run the user had taken over
burned its next turn on lines that were skipped as interrupted before the
takeover was ever handled.

Offline: scripted planner, fake decider, synthetic frames, dry-run backend.
"""

import asyncio

from test_brain import make

HELD = "frame held: focused password field has no bounds"


class Hold:
    """The client's hold on the screen, as the app reports it. `since` is the
    client's own clock: -1 is a hold that began before the frame the run has."""

    def __init__(self, since=-1.0):
        self.since = since
        self.on = True
        self.reads = 0

    def __call__(self):
        self.reads += 1
        return (HELD, self.since) if self.on else None


def planner(script, hold, **cfg):
    brain, provider, backend, _ = make(script, **{"max_turns": 2, "frames_held_max_s": 5.0, **cfg})
    brain.frames_held = hold
    return brain, provider, backend


async def started(brain, hold):
    """The run is in its wait for the screen."""
    job = asyncio.create_task(brain.run("click the Save button"))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if hold.reads:
            return job
    raise AssertionError("the run never waited for the screen")


def test_esc_twice_while_the_app_holds_the_screen_stops_the_run():
    hold = Hold()
    brain, provider, backend = planner("click 10 10\n", hold)

    async def run():
        job = await started(brain, hold)
        brain.killswitch.trigger("Esc pressed twice")
        return await asyncio.wait_for(job, 3)

    result = asyncio.run(run())
    assert (result.status, result.summary) == ("stopped", "Esc pressed twice")
    assert result.error is None  # not "the app stopped sending the screen"
    assert not backend.posted and result.commands == 0


def test_a_takeover_while_the_app_holds_the_screen_is_handled_before_the_next_turn():
    hold = Hold()
    brain, provider, backend = planner('click 10 10\ndone "saved"\n', hold, verify_done=False)

    async def run():
        job = await started(brain, hold)
        brain.interrupt("user key_down")
        await asyncio.sleep(0.2)  # the recovery runs while the hold is still on
        hold.on = False
        return await asyncio.wait_for(job, 3)

    result = asyncio.run(run())
    # The first turn planned after the hold is the one that acts: the takeover
    # was handled before it, so nothing is skipped as interrupted.
    assert result.status == "done" and result.turns == 1
    assert "The user interrupted" in provider.calls[0]["messages"][1].content
    assert [e.kind for e in backend.posted] == ["mouse_move", "mouse_down", "mouse_up"]
