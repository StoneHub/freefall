"""One bounded numeric series, rendered by the optional scene host rather than ink."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from ..types import ToolSpec
from .glint import OP_TIMEOUT_S, GlintError, GlintTools

STYLES = ("line", "bar", "area")


def chart_scene(*, title: str, labels: list[str], values: list[float], style: str = "line") -> dict[str, Any]:
    def text(value: object, length: int) -> bool:
        return isinstance(value, str) and bool(value.strip()) and len(value.encode("utf-8")) <= length

    if style not in STYLES or not text(title, 160):
        raise ValueError("Use line, bar or area and a nonempty title of at most 160 UTF-8 bytes.")
    if not isinstance(labels, list) or not isinstance(values, list) or not 1 <= len(labels) == len(values) <= 64:
        raise ValueError("Supply 1–64 matching labels and values.")
    if not all(text(label, 80) for label in labels):
        raise ValueError("Each label needs 1–80 UTF-8 bytes.")
    if not all(type(v) in (int, float) and -1e12 <= v <= 1e12 for v in values):
        raise ValueError("Use finite numeric values between -1e12 and 1e12.")
    return {
        "version": 1,
        "id": f"chart-{uuid.uuid4().hex}",
        "kind": "chart",
        "title": title,
        "chart": {"style": style, "labels": labels, "values": values},
        "nodes": [],
        "edges": [],
        "parts": [],
    }


class ChartTools:
    prompt = (
        "For a numeric series use chart(title, labels, values, style) instead of drawing axes or guessing pixels. "
        "Use bar for categories, line for trends or area for magnitude. Keep units in the title. "
        "Use only known values. If on_screen is false, do not claim it is visible."
    )
    tools = [
        ToolSpec(
            "chart",
            "Show one numeric series as a floating chart, with 1–64 ordered labels and matching values.",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "style": {"type": "string", "enum": list(STYLES)},
                    "labels": {"type": "array", "items": {"type": "string"}},
                    "values": {"type": "array", "items": {"type": "number"}},
                },
                "required": ["title", "labels", "values"],
            },
        )
    ]

    def __init__(self, host: GlintTools):
        self.host = host

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name != "chart" or self.host.problem or not self.host.mcp:
            return {"ok": False, "error": self.host.problem or "Chart tool unavailable"}
        try:
            data = chart_scene(**args)
            async with asyncio.timeout(OP_TIMEOUT_S):
                state = await self.host.glint("scene_replace", {"scene": data})
                shown = await self.host.glint("overlay_set", {"visible": True, "expectedRevision": state["revision"]})
                return self.host.report(shown)
        except (GlintError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        except (TypeError, KeyError):
            return {"ok": False, "error": "Invalid chart arguments or scene response."}
        except TimeoutError:
            return {"ok": False, "error": "Chart host did not answer in time."}

    async def close(self) -> None:
        # GlintTools owns the one shared MCP process.
        pass
