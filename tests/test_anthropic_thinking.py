"""Claude plans without thinking first; as a structured decider it keeps its default.

Offline: httpx mock transport only.
"""

import asyncio
import json

import httpx
import pytest

from freefall.config import Config
from freefall.decide import Question, get_decider
from freefall.providers import _http, get_provider
from freefall.providers.anthropic import build_payload
from freefall.providers.base import Message

ASK = [Message("user", "hello")]


@pytest.mark.parametrize(
    ("model", "thinking"),
    [
        ("claude-haiku-5-5", {"type": "disabled"}),
        ("claude-haiku-5-5-20261001", {"type": "disabled"}),
        ("claude-sonnet-5", {"type": "disabled"}),
        ("claude-opus-5", {"type": "disabled"}),
        # Rejects "disabled" with a 400; this is its lowest setting.
        ("claude-sonnet-5-5", {"type": "between_tools"}),
        # Thinking cannot be turned off: any value but adaptive is a 400.
        ("claude-opus-5-5", None),
        ("claude-fable-5-2", None),
        # Off unless asked for, or unknown: the request stays as it was.
        ("claude-haiku-4-5-20251001", None),
        ("some-other-model", None),
    ],
)
def test_claude_answers_without_thinking_first_where_it_can(model, thinking):
    assert build_payload(model, ASK, [], 600).get("thinking") == thinking


def test_only_the_planner_turns_thinking_down(monkeypatch):
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        text = '{"answers": [{"name": "risk", "score": 2}]}'
        events = [
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
            {"type": "message_stop"},
        ]
        return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events))

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    cfg = Config()

    async def work():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            monkeypatch.setattr(_http, "client", lambda base_url="": client)
            async for _ in get_provider("anthropic:claude-haiku-5-5", cfg).stream(ASK):
                pass
            await get_decider("structured:anthropic:claude-haiku-5-5", cfg).decide(
                [Question("risk", "score", "Risk?", levels=3)], text="delete the account"
            )

    asyncio.run(work())
    planner, decider = bodies
    assert planner["thinking"] == {"type": "disabled"}
    assert "thinking" not in decider
