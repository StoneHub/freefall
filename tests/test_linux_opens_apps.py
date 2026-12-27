"""The Linux client in drive mode opens apps itself (capability `open.apps`):
the planner prompt then lists `open` and no longer sends the model to an app
search that a plain desktop does not have. This fork's own: upstream refuses
drive mode on Linux. No TCP, no model calls, no OS input."""

import asyncio

import pytest

from freefall.brain.prompt import LINUX_OPEN_COMMAND_LINE, system_prompt
from freefall.config import Config
from freefall.server import Hub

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
