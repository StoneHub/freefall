"""The no-table click floor counts text typed anywhere in the task, not only
since the last click (SafetyGate.typed_in_task, as on main): a message
written, then a click on a toolbar button, then a click on Send still asks.

No model calls and no OS input: a scripted planner, FakeDecider at 0, and the
dry-run backend.
"""

import asyncio

import brain_host
import pytest
from test_no_table_click_asks import NO_TABLE, SEND, _brain, _clicks_at

from freefall.commands import parse_line
from freefall.safety.gate import SafetyGate

WRITE_THEN_TOOLBAR_THEN_SEND = 'click 500 300\ntype "The report is ready."\nclick 700 51\nclick 843 51\ndone "sent"\n'


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


@pytest.mark.parametrize("background", [True, False], ids=["background", "drive"])
def test_a_click_after_another_click_still_asks_once_the_task_typed(background):
    brain, backend, asked = _brain(WRITE_THEN_TOOLBAR_THEN_SEND, "click 843 51", background=background)
    result = asyncio.run(brain.run(SEND))
    assert ("click 843 51", NO_TABLE) in asked
    assert _clicks_at(backend, 843, 51) == 0
    assert result.status == "stopped"


def test_typed_in_task_is_set_by_typing_and_pasting_only():
    gate = SafetyGate(platform="macos")
    assert gate.typed_in_task is False
    assert not gate._may_type(parse_line("click 10 10"))
    assert not gate._may_type(parse_line("press cmd+c"))
    assert not gate._may_type(parse_line("press down"))
    assert gate._may_type(parse_line('type "hi"'))
    assert gate._may_type(parse_line("press cmd+v"))
    assert gate._may_type(parse_line("press a"))
