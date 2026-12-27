"""Drive key lines go only to the app the task types into.

The gate harness fault run (sim-noise-faults, 100 cases) found 49 key lines
that landed in another app. After another app took focus, a plain press or
type still went to the new front app (42 in TextEdit), and 7 went out while
the app just opened was still launching. Element presses were already
refused as stale. Now a press, type or key hold in Drive runs only when a
fresh front-app report names the task's app. A late report is waited for, up
to FOCUS_REPORT_LAG_S. Otherwise the line is refused as a stale target and
never posted, and the planner is told which app is in front.

Only clients that report the front app (the Mac app). Windows and Linux
send none, and their lines run as before. Background posts keys to the
target's process, so it is unchanged.

No TCP, model or OS input: real WebSocket frames against a fake planner.
"""

import asyncio
import json

import pytest

from brain_host import as_brain_host
from test_background_recovery import planner
from test_server import client, frame, send, until
from waits import at_once

from freefall.server import dispatch


async def ack(ws, c, **observed):
    result = dict(cmd_id=c["cmd_id"], at=1, ok=True)
    if observed:
        result["observed"] = observed
    await send(ws, "computer.command.results", results=[result])


async def front(ws, app):
    await asyncio.sleep(0.05)  # after the brain noted the line that moved focus
    await send(ws, "client.state", held=[], frontmost_app=app)


async def next_line(ws):
    return (await until(ws, "computer.commands"))["cmds"][0]


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_type_after_another_app_took_focus_is_refused_never_posted(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(
        monkeypatch,
        [["click 10 10", 'type "hello"'], ['open "Notes"', 'type "hello"', 'done "typed"']],
        seen,
    )

    async def run():
        lines = []
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 4
            await send(ws, "client.state", held=[], frontmost_app="Notes")
            await send(ws, "input.text.append", text="type hello in Notes")
            c = await next_line(ws)
            lines.append(c["line"])
            await ack(ws, c)
            await front(ws, "TextEdit")  # TextEdit takes focus
            await ws.send(frame(seq=18, color="gray"))
            await send(ws, "media.frame.meta", seq=18, display=7)
            c = await next_line(ws)
            lines.append(c["line"])
            await ack(ws, c, open="app", opened_app="Notes")
            await front(ws, "Notes")
            for _ in range(2):
                c = await next_line(ws)
                lines.append(c["line"])
                await ack(ws, c)
            await until(ws, "task.updated", state="done")
            return lines

    lines = asyncio.run(run())
    assert lines == ["click 10 10", 'open "Notes"', 'type "hello"', 'done "typed"'], lines
    feedback = seen[1][1]
    assert 'type "hello" did not run: TextEdit is in front, not Notes' in feedback
    assert 'Write open "Notes" to go back first' in feedback


@pytest.mark.parametrize(
    "named, arrives, sent",
    [
        ("Notes", 0.4, True),
        ("Notes", None, False),
        # A cold launch: the app is not in the running list yet, so the
        # client sends no opened_app. The name asked for is expected.
        (None, None, False),
        (None, 0.4, True),
    ],
)
def test_a_type_while_the_opened_app_is_still_launching_waits_for_it(monkeypatch, named, arrives, sent):
    # The app opened is still launching: the client still reports Finder in
    # front. A report naming it within the lag window lets the type go to it;
    # none, and the type is refused instead of landing in Finder.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "Notes"', 'type "hello"'], ['done "not yet"']], seen)

    async def run():
        lines = []
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 3
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="open Notes and type hello")
            c = await next_line(ws)
            lines.append(c["line"])
            await ack(ws, c, open="app", **({"opened_app": named} if named else {}))
            await front(ws, "Finder")  # fresh, but the launch is not done
            if arrives is not None:
                await asyncio.sleep(arrives)
                # Case-blind: "notes" is the Notes the line asked for.
                await send(ws, "client.state", held=[], frontmost_app="Notes" if named else "notes")
            else:
                await asyncio.sleep(0.3)
                await ws.send(frame(seq=18, color="gray"))
                await send(ws, "media.frame.meta", seq=18, display=7)
            c = await next_line(ws)
            lines.append(c["line"])
            await ack(ws, c)
            return lines

    lines = asyncio.run(run())
    if sent:
        assert lines == ['open "Notes"', 'type "hello"'], lines
    else:
        assert lines == ['open "Notes"', 'done "not yet"'], lines
        assert 'type "hello" did not run: Finder is in front, not Notes' in seen[1][1]


@pytest.mark.parametrize(
    "mode, platform, line",
    [
        ("background", "macos", 'type "hello"'),  # keys go to the target's process
        ("drive", "windows", 'type "hello"'),  # no front-app reports: as before
        ("drive", "linux", "press return"),
        ("drive", "macos", "release shift"),  # a release always runs
    ],
)
def test_where_the_check_does_not_apply(monkeypatch, mode, platform, line):
    from freefall.commands import parse_line

    as_brain_host(monkeypatch, platform)

    async def run():
        async with client(mode, platform=platform, drive_consent=True, target_app="FixtureApp") as (ws, s):
            s.platform = platform
            s.state["frontmost_app"] = "TextEdit"
            b = s.brain(planning=True)
            cmd = parse_line(line, width=128, height=96)
            return await b.keys_elsewhere(cmd)

    assert asyncio.run(run()) is False


def test_a_drive_type_with_the_task_app_in_front_runs_at_once(monkeypatch):
    from freefall.commands import parse_line

    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Notes")
            for _ in range(100):
                if s.state.get("frontmost_app") == "Notes":
                    break
                await asyncio.sleep(0.01)
            b = s.brain(planning=True)
            b._key_app = "Notes"
            # At once: it never waits for a later report. (A 50 ms bound on the
            # loop's clock, which ticks every 15.6 ms on Windows, could fail on
            # a busy runner.)
            return at_once(b.keys_elsewhere(parse_line('type "hello"', width=128, height=96)))

    assert asyncio.run(run()) is False


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_report_read_after_the_click_counts_even_before_its_result(monkeypatch):
    # The client read the screen after the click ran (after_cmd names it) and
    # its report came just before the click's result: fresh, so the type
    # goes at once instead of waiting out the lag window.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [["click 10 10", 'type "hello"', 'done "typed"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "client.state", held=[], frontmost_app="Notes")
            await send(ws, "input.text.append", text="type hello in Notes")
            c = await next_line(ws)
            focus = dict(role="AXTextArea", title="Body", after_cmd=c["cmd_id"])
            await send(ws, "client.state", held=[], frontmost_app="Notes", ax_focus=focus)
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            await ack(ws, c)
            c = await next_line(ws)
            took = loop.time() - t0
            await ack(ws, c)
            return c["line"], took

    line, took = asyncio.run(run())
    assert line == 'type "hello"'
    # Not the lag wait (FOCUS_REPORT_LAG_S, 1.2 s); a bound well under it,
    # with room for a busy runner.
    assert took < dispatch.FOCUS_REPORT_LAG_S - 0.2, f"the type waited {took:.2f} s"


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_refused_key_line_does_not_block_the_next_one(monkeypatch):
    # The refused type was never posted, so it moved no focus: a report the
    # client read after its last posted line (the click) is still fresh, and
    # the next type goes at once.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [["click 10 10", 'type "a"'], ['type "b"', 'done "typed"']], seen)

    async def run():
        lines = []
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 4
            await send(ws, "client.state", held=[], frontmost_app="Notes")
            await send(ws, "input.text.append", text="type in Notes")
            click = await next_line(ws)
            lines.append(click["line"])
            await ack(ws, click)
            await front(ws, "TextEdit")  # took focus: type "a" is refused
            await asyncio.sleep(1.4)
            focus = dict(role="AXTextArea", title="Body", after_cmd=click["cmd_id"])
            await send(ws, "client.state", held=[], frontmost_app="Notes", ax_focus=focus)
            await ws.send(frame(seq=18, color="gray"))
            await send(ws, "media.frame.meta", seq=18, display=7)
            for _ in range(2):
                c = await next_line(ws)
                lines.append(c["line"])
                await ack(ws, c)
            return lines

    lines = asyncio.run(run())
    assert lines == ["click 10 10", 'type "b"', 'done "typed"'], lines


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_task_sent_from_the_command_box_types_into_the_app_behind_it(monkeypatch):
    # The box is still in front when the task starts, so the first report names
    # Freefall. Freefall is never the app the task types into: the type after
    # the click waits for the app behind the box and then goes to it.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [["click 10 10", 'type "hello"', 'done "typed"']], seen)

    async def run():
        lines = []
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "client.state", held=[], frontmost_app="Freefall")
            await send(ws, "input.text.append", text="type hello in the document")
            c = await next_line(ws)
            lines.append(c["line"])
            await ack(ws, c)
            await front(ws, "Freefall")  # the box is still closing
            await asyncio.sleep(0.2)
            assert len(lines) == 1
            await front(ws, "TextEdit")
            for _ in range(2):
                c = await next_line(ws)
                lines.append(c["line"])
                await ack(ws, c)
            return lines

    assert asyncio.run(run()) == ["click 10 10", 'type "hello"', 'done "typed"']


def test_keys_never_go_to_freefall_itself(monkeypatch):
    from freefall.commands import parse_line

    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Freefall")
            await asyncio.sleep(0.05)
            b = s.brain(planning=True)
            return await b.keys_elsewhere(parse_line('type "hello"', width=128, height=96))

    assert asyncio.run(run()) is True


async def show(ws, seq, color):
    await ws.send(frame(seq=seq, color=color))
    await send(ws, "media.frame.meta", seq=seq, display=7)


async def next_line_answering(ws, app):
    """The next line, with every `ax.query` before it answered as the Mac app
    does: `app` is in front."""
    while (m := json.loads(await ws.recv()))["type"] != "computer.commands":
        if m["type"] == "ax.query":
            await send(ws, "ax.result", query_id=m["data"]["query_id"], app=app, elements=[])
    return m["data"]["cmds"][0]["line"]


@pytest.mark.usefixtures("unnamed_points_run")
@pytest.mark.parametrize("refused_by", ["client", "brain"])
@pytest.mark.parametrize(
    "answer, line",
    [
        ("Notes", 'type "hello"'),
        ("Mail", 'done "end"'),  # it came forward and made the click stale: the type is refused
        (None, 'done "end"'),  # no app in front, or Freefall's own box
    ],
)
def test_a_type_after_a_stale_click_asks_which_app_is_in_front(monkeypatch, refused_by, answer, line):
    # Nothing was posted, so the client has nothing new to report, and it never
    # saw a click refused in the brain. No report comes: the brain asks.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [["click 10 10"], ['type "hello"'], ['done "end"']], seen)
    if refused_by == "brain":
        monkeypatch.setattr(dispatch, "stale", lambda cmd, *a: cmd.verb == "click")

    async def run():
        create = dict(platform="macos", drive_consent=True, capabilities=["ax.query"])
        async with client("drive", **create) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 3
            await send(ws, "client.state", held=[], frontmost_app="Notes")
            await send(ws, "input.text.append", text="type hello in Notes")
            if refused_by == "client":
                c = await next_line(ws)
                assert c["line"] == "click 10 10"
                refused = dict(cmd_id=c["cmd_id"], at=1, ok=False, error="stale_target")
                await send(ws, "computer.command.results", results=[refused])
            following = asyncio.create_task(next_line_answering(ws, answer))
            for seq, color in ((18, "gray"), (19, "white"), (20, "black")):
                await asyncio.sleep(0.4)
                await show(ws, seq, color)
            return await asyncio.wait_for(following, 5)

    assert asyncio.run(run()) == line
    if answer == "Mail":
        assert 'type "hello" did not run: Mail is in front, not Notes' in seen[2][1]


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_type_after_a_click_that_ran_waits_for_the_front_app_report(monkeypatch):
    # The click may bring another app forward a moment later: only a report
    # from after it counts, and the brain does not ask instead.
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [["click 10 10"], ['type "hello"'], ['done "end"']], [])

    async def run():
        create = dict(platform="macos", drive_consent=True, capabilities=["ax.query"])
        async with client("drive", **create) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 3
            await send(ws, "client.state", held=[], frontmost_app="Notes")
            await send(ws, "input.text.append", text="type hello in Notes")
            await ack(ws, await next_line(ws))
            following = asyncio.create_task(next_line_answering(ws, "Notes"))
            for seq, color in ((18, "gray"), (19, "white")):
                await asyncio.sleep(0.2)
                await show(ws, seq, color)
            await asyncio.wait({following}, timeout=0.4)
            assert not following.done()
            await front(ws, "Notes")
            return await asyncio.wait_for(following, 5)

    assert asyncio.run(run()) == 'type "hello"'
