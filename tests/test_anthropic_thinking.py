"""Claude planners use low thinking effort with headroom; deciders keep default effort.

Offline: httpx mock transport only.
"""

import asyncio
import json

import httpx
import pytest

from freefall.config import Config
from freefall.decide import Question, get_decider
from freefall.providers import _http, get_provider
from freefall.providers.anthropic import THINKING_HEADROOM, build_payload
from freefall.providers.base import Message

ASK = [Message("user", "hello")]


@pytest.mark.parametrize(
    ("model", "effort", "expected_max"),
    [
        ("claude-haiku-5-5", {"effort": "low"}, 600 + THINKING_HEADROOM),
        ("claude-haiku-5-5-20261001", {"effort": "low"}, 600 + THINKING_HEADROOM),
        ("claude-sonnet-5", {"effort": "low"}, 600 + THINKING_HEADROOM),
        ("claude-opus-5", {"effort": "low"}, 600 + THINKING_HEADROOM),
        ("claude-sonnet-5-5", {"effort": "low"}, 600 + THINKING_HEADROOM),
        ("claude-opus-5-5", {"effort": "low"}, 600 + THINKING_HEADROOM),
        ("claude-fable-5-2", {"effort": "low"}, 600 + THINKING_HEADROOM),
        # Older or unknown models: keep payload unchanged.
        ("claude-haiku-4-5-20251001", None, 600),
        ("some-other-model", None, 600),
    ],
)
def test_claude_planners_use_low_effort_with_headroom(model, effort, expected_max):
    payload = build_payload(model, ASK, [], 600)
    assert payload.get("output_config") == effort
    assert payload["max_tokens"] == expected_max
    assert "thinking" not in payload


def test_only_the_planner_lowers_effort(monkeypatch):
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
    assert planner["output_config"] == {"effort": "low"}
    assert planner["max_tokens"] == 800 + THINKING_HEADROOM
    assert "output_config" not in decider
    assert decider["max_tokens"] == 800 + THINKING_HEADROOM
