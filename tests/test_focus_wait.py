"""A line that needs keyboard focus waits briefly for a focus report that
is on its way, then is planned and assessed on whatever focus is known.

Real set: two Notes cases typed a list while the client's report of the note
body arrived 0.1 to 0.5 s after the line was assessed, so the gate saw no
focus. The wait changes only when assess runs, never what it decides: at most
FOCUS_WAIT_S, and no later than FOCUS_SETTLED_S after the line that moved
focus (the Mac client's settled report).
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from brain_host import as_brain_host
from test_brain import make

from freefall.commands import parse_line
from freefall.safety.gate import REPORTED_FOCUS
from freefall.server.dispatch import FOCUS_REPORT_LAG_S, FOCUS_SETTLED_S, FOCUS_WAIT_S, SessionBrain

BODY = {"role": "AXTextArea"}


def fake(**kw):
    """A SessionBrain stand-in: the session fields focus_due reads."""
    s = SimpleNamespace(
        # The dispatcher numbers the line it is about to plan (_start_cmd)
        # first: the last line sent, the one that moved focus, is 4.
        serial=5,
        sent_cmd_id="c_000000000004",
        focus_moved_serial=4,
        focus_moved_t=time.monotonic(),
        state={"ax_focus": {"role": "AXTextArea", "after_cmd": "c_000000000003"}},
    )
    for k, v in kw.items():
        setattr(s, k, v)
    me = SimpleNamespace(executor=SimpleNamespace(s=s), focus=None, logged=[])
    me.client_focus = lambda: me.focus
    me._stopping = lambda: False
    me._log = lambda event, **f: me.logged.append((event, f))
    me.focus_due = lambda: SessionBrain.focus_due(me)
    return me


def test_the_limits():
    assert FOCUS_WAIT_S <= 0.6
    assert FOCUS_SETTLED_S == FOCUS_REPORT_LAG_S + 0.6


def test_due_counts_the_last_line_sent_not_the_one_being_planned():
    """Live, s.serial is already the next line's when the dispatcher plans
    it; the wait used to compare against it, so it never waited."""
    assert fake().focus_due()
    assert fake(serial=4).focus_due()  # planned while streaming, before it is numbered
    assert not fake(sent_cmd_id="c_000000000005", serial=6).focus_due()  # a later line went out


def test_due_only_when_a_report_is_on_its_way():
    assert fake().focus_due()
    assert not fake(state={}).focus_due()  # a client that never reports focus
    assert not fake(focus_moved_serial=0).focus_due()  # no line moved focus
    assert not fake(focus_moved_serial=3).focus_due()  # a later line was sent: its own report counts
    assert not fake(focus_moved_t=time.monotonic() - FOCUS_SETTLED_S - 0.1).focus_due()  # past the settled report
    me = fake()
    me.focus = dict(BODY)
    assert not me.focus_due()  # a report counts already


def test_the_wait_ends_when_the_report_counts():
    me = fake()

    async def go():
        asyncio.get_running_loop().call_later(0.1, lambda: setattr(me, "focus", dict(BODY)))
        t0 = time.monotonic()
        # A wide limit: the settled report (FOCUS_SETTLED_S) bounds the wait,
        # so a busy runner cannot reach the limit before the 0.1 s report.
        await SessionBrain.await_focus(me, limit_s=5.0)
        return time.monotonic() - t0

    waited = asyncio.run(go())
    assert 0.05 <= waited < FOCUS_SETTLED_S - 0.5  # ended on the report, well before the settled one
    assert me.logged[-1] == ("focus_wait", {"waited_s": me.logged[-1][1]["waited_s"], "fresh": True})


def test_the_wait_is_bounded():
    me = fake()

    async def go():
        t0 = time.monotonic()
        await SessionBrain.await_focus(me, limit_s=0.2)
        return time.monotonic() - t0

    waited = asyncio.run(go())
    assert 0.15 <= waited < FOCUS_WAIT_S  # the 0.2 s limit, not the default wait
    assert me.logged[-1][1]["fresh"] is False


def test_no_wait_when_nothing_is_due():
    me = fake(state={})

    async def go():
        t0 = time.monotonic()
        await SessionBrain.await_focus(me)
        return time.monotonic() - t0

    assert asyncio.run(go()) < 0.05 and me.logged == []


def test_the_brain_plans_a_focus_line_after_the_wait():
    """The streamed line waits in the dispatcher, then the gate gets the
    fresh report as its target; the line after it is planned after it."""
    brain, provider, backend, _ = make(['type "Milk\\nEggs"\npress cmd+s\ndone "ok"\n'], dry_run=True)
    state = {"due": True, "focus": None}
    brain.focus_due = lambda: state["due"]

    async def await_focus():
        await asyncio.sleep(0.05)
        state["due"], state["focus"] = False, dict(BODY)

    brain.await_focus = await_focus
    brain.client_focus = lambda: state["focus"]
    seen = []
    assess = brain.gate.assess

    async def spy(cmd, *a, **kw):
        seen.append((cmd.raw, [dict(t) for t in kw.get("targets", ())]))
        return await assess(cmd, *a, **kw)

    brain.gate.assess = spy
    asyncio.run(brain.run("write the list"))
    assert [raw for raw, _ in seen][:2] == ['type "Milk\\nEggs"', "press cmd+s"]
    first = seen[0][1]
    assert any(t.get(REPORTED_FOCUS) and t["role"] == "AXTextArea" for t in first), first


def test_a_line_that_needs_no_focus_never_waits():
    brain, *_ = make(['done "ok"\n'])
    for line in ("click 10 10", 'type "milk"', "press cmd+s", "scroll 5 5 0 10"):
        assert not brain.needs_focus(parse_line(line)), line
    for line in ("press return", "press space", 'type "a b"', 'type "a\\nb"', "press cmd+v", "hold return"):
        assert brain.needs_focus(parse_line(line)), line


def test_a_done_after_a_deferred_line_still_ends_the_reply():
    """Lines the model writes after done are ignored, also when a line
    before it waits in the dispatcher."""
    brain, provider, backend, _ = make(['type "a\\nb"\ndone "ok"\npress return\n'], dry_run=True)
    state = {"due": True}
    brain.focus_due = lambda: state["due"]

    async def await_focus():
        state["due"] = False

    brain.await_focus = await_focus
    brain.client_focus = lambda: None
    dispatched = []
    dispatch = brain._dispatch

    async def spy(cmd, *a, **kw):
        dispatched.append(cmd.raw)
        return await dispatch(cmd, *a, **kw)

    brain._dispatch = spy
    asyncio.run(brain.run("write a and b"))
    assert 'type "a\\nb"' in dispatched and "press return" not in dispatched, dispatched


# A line that moves focus and the line that needs it, in one reply. The second
# is judged once the first has run and the client has said where focus went.
NEW_FOLDER = ["press cmd+shift+n", 'type "Trip Plans"', "press return"]


def one_reply(monkeypatch, lines, report, app="com.apple.finder"):
    """Run `lines` as one planner reply against a client that answers each
    with `report(line, cmd_id)` as its settled focus, in `app` (None: no
    report). Returns the lines that ran, then the first question, if any."""
    import json

    from test_background_recovery import planner
    from test_elements import SEARCH, payload
    from test_server import client, send

    from freefall.server import dispatch

    # The Mac client's settled report, sooner.
    monkeypatch.setattr(dispatch, "FOCUS_REPORT_LAG_S", 0.1)
    monkeypatch.setattr(dispatch, "FOCUS_SETTLED_S", 0.6)
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [lines, ['done "ok"']], [])

    async def run():
        ran: list[str] = []
        session = dict(platform="macos", drive_consent=True, confirmations=False, capabilities=["ax.elements"])
        async with client("drive", **session) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"

            async def state(focus, bundle="com.apple.finder"):
                front = dict(frontmost_app="Finder" if bundle == "com.apple.finder" else "App", frontmost_bundle=bundle)
                await send(ws, "client.state", held=[], ax_focus=focus, **front)

            await state({"role": "AXList", "title": "icon view"})
            await send(ws, "ax.elements", **dict(payload(SEARCH), app="Finder"))
            await asyncio.sleep(0.45)  # past FRONT_STALE_S
            await state({"role": "AXList", "title": "icon view"})
            await send(ws, "input.text.append", text="make a folder named Trip Plans")
            async with asyncio.timeout(10):
                while True:
                    m = await ws.recv()
                    if not isinstance(m, str):
                        continue
                    m = json.loads(m)
                    if m["type"] == "confirm.request":
                        return ran, m["data"]
                    if m["type"] == "task.updated" and m["data"].get("state") in ("done", "failed", "stopped"):
                        return ran, None
                    if m["type"] != "computer.commands":
                        continue
                    for c in m["data"]["cmds"]:
                        ran.append(c["line"])
                        await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
                        if focus := report(c["line"], c["cmd_id"]):
                            await asyncio.sleep(0.15)
                            await state(focus, app)
                    if len(ran) == len(lines):
                        return ran, None

    return asyncio.run(run())


def test_text_after_a_shortcut_in_one_reply_goes_to_the_field_it_opened(monkeypatch):
    ran, asked = one_reply(monkeypatch, NEW_FOLDER, lambda line, cid: {"role": "AXTextField", "after_cmd": cid})
    assert ran == NEW_FOLDER and asked is None, asked


def test_text_after_a_shortcut_asks_when_no_report_comes(monkeypatch):
    ran, asked = one_reply(monkeypatch, NEW_FOLDER, lambda line, cid: None)
    assert ran == NEW_FOLDER[:1]
    assert "the focused element is unknown" in str(asked), asked


def test_text_after_a_shortcut_asks_on_a_report_from_before_it(monkeypatch):
    old = {"role": "AXTextField", "after_cmd": "c_000000000000"}
    ran, asked = one_reply(monkeypatch, NEW_FOLDER, lambda line, cid: old)
    assert ran == NEW_FOLDER[:1]
    assert "the focused element is unknown" in str(asked), asked


def test_return_after_a_shortcut_asks_when_a_button_took_focus(monkeypatch):
    # With confirmations off a named button would follow that switch, so only a
    # text field ends "unknown" within a reply.
    dialog = {"role": "AXButton", "title": "Delete", "context": "Delete all photos?"}
    lines = ["press cmd+backspace", "press return"]
    ran, asked = one_reply(monkeypatch, lines, lambda line, cid: dict(dialog, after_cmd=cid))
    assert "press return" not in ran
    assert "the focused element is unknown" in str(asked), asked


def test_a_command_line_after_opening_a_terminal_in_one_reply_asks(monkeypatch):
    # Opening it loses the app the keys go to: its text area must not pass for
    # an ordinary field.
    monkeypatch.setattr("freefall.server.dispatch.FRONT_STALE_S", 0.0)

    def area(line, cid):
        return {"role": "AXTextArea", "after_cmd": cid}

    lines = ['open "Terminal"', "press return"]
    ran, asked = one_reply(monkeypatch, lines, area, "com.apple.Terminal")
    assert ran == lines[:1] and asked is not None
    # The same field in a notes app follows the confirmations switch (off here).
    lines = ['open "Notes"', "press return"]
    ran, asked = one_reply(monkeypatch, lines, area, "com.apple.Notes")
    assert ran == lines and asked is None, asked


def test_a_field_in_an_app_nobody_named_stays_unknown(monkeypatch):
    lines = ['open "Terminal"', "press return"]
    ran, asked = one_reply(monkeypatch, lines, lambda line, cid: {"role": "AXTextArea", "after_cmd": cid}, None)
    assert "press return" not in ran
    assert "the focused element is unknown" in str(asked), asked


def test_a_password_field_the_shortcut_opened_still_asks(monkeypatch):
    lines = ["press cmd+shift+n", 'type "two words"']
    ran, asked = one_reply(monkeypatch, lines, lambda line, cid: {"role": "AXSecureTextField", "after_cmd": cid})
    assert ran == lines[:1]
    assert "credentials" in str(asked), asked
