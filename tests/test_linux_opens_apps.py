"""The Linux client in drive mode opens apps itself (capability `open.apps`):
the planner prompt then lists `open` and no longer sends the model to an app
search that a plain desktop does not have. It also names the app in front
(`focus.bundle`), as the Mac app does. This fork's own: upstream refuses
drive mode on Linux. No TCP, no model calls, no OS input."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from freefall.brain.prompt import LINUX_OPEN_COMMAND_LINE, system_prompt
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.local import LocalDecider
from freefall.safety.gate import SafetyGate
from freefall.server import Hub, dispatch

from brain_host import as_brain_host
from test_server import send, until
from ws_test_server import socket_dir, ws_connection

OPEN = 'open "Name"'
SEARCH = "open the app search"


def test_the_linux_prompt_lists_open_only_for_a_client_that_can():
    plain = system_prompt(platform="linux", app_client=True)
    assert OPEN not in plain and SEARCH in plain
    opens = system_prompt(platform="linux", app_client=True, opens_apps=True)
    assert LINUX_OPEN_COMMAND_LINE in opens and SEARCH not in opens
    assert "ctrl+l for the browser address bar" in opens and "cmd+v" not in opens
    for other in ({"platform": "windows"}, {"platform": "macos"}, {"platform": "linux", "guide": True}):
        assert system_prompt(app_client=True, opens_apps=True, **other) == system_prompt(app_client=True, **other)


@pytest.mark.parametrize(
    "mode, capabilities, opens",
    [
        ("drive", ["ax.elements", "open.apps"], True),
        ("drive", ["ax.elements"], False),
        ("dry-run", ["open.apps"], False),
    ],
)
def test_the_session_passes_it_on_in_drive_only(monkeypatch, mode, capabilities, opens):
    as_brain_host(monkeypatch, "linux")

    async def run():
        hub = Hub(Config(provider="fake", decider="local", stt="fake:search", drive_allowed=True))
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                create = dict(mode=mode, modes=["dry-run", "drive"], capabilities=capabilities, platform="linux")
                await send(ws, "session.create", drive_consent=True, **create)
                await until(ws, "session.created")
                (s,) = hub.sessions
                assert s.brain(planning=True).cfg.opens_apps is opens
                assert s.confirmations is True, "every question is asked: only the Mac app turns them off"

    asyncio.run(run())


@pytest.mark.parametrize("platform, waits", [("linux", True), ("macos", False)])
def test_a_line_waits_longer_for_the_focus_a_linux_client_reads(monkeypatch, platform, waits):
    """Its report comes after the whole window was read, later than the Mac's."""
    monkeypatch.setattr(dispatch, "FOCUS_SETTLED_S", 0.05)
    monkeypatch.setattr(dispatch, "FOCUS_SETTLED_PC_S", 2.0)
    t0, logged = time.monotonic(), []
    me = SimpleNamespace(
        executor=SimpleNamespace(s=SimpleNamespace(platform=platform, focus_moved_t=t0)),
        plan_app_now=lambda: "Thunar" if time.monotonic() > t0 + 0.4 else None,
        _stopping=lambda: False,
        _log=lambda name, **kw: logged.append(kw["fresh"]),
    )
    asyncio.run(dispatch.SessionBrain.await_moved_focus(me))
    assert logged == [waits]


@pytest.mark.parametrize("front", [None, "Xfce4-terminal", "firefox_firefox"])
def test_a_return_with_unknown_focus_always_asks_on_linux(monkeypatch, front):
    """The apps known to run no shell line are listed by their macOS ids: a
    Linux app with a name is no better known than one without."""
    as_brain_host(monkeypatch, "linux")
    asked = []

    async def confirm(cmd, v):
        asked.append(v.reason)
        return False

    async def go():
        gate = SafetyGate(LocalDecider(), live=True, confirm=confirm, platform="linux", confirmations=False)
        cmd = parse_line("press return")
        return await gate.finalize(cmd, await gate.assess(cmd, None, "", app=front))

    assert asyncio.run(go()).action == "deny" and len(asked) == 1


def test_a_control_without_a_press_action_is_no_reason_to_stop():
    hint = dispatch.recoverable("no_press_action: the element has no press action", "drive")
    assert "Click it by its position" in hint
    assert dispatch.recoverable("bad_command: the action was refused", "drive") is None
