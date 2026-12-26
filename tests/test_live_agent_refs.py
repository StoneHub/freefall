"""Tests for LiveAgent target reference resolution in act() command lines."""

from __future__ import annotations

import asyncio
from io import BytesIO

from PIL import Image

from freefall.config import Config
from freefall.server.session import Session
from freefall.types import Frame

FIXTURE = [
    dict(role="AXTextField", placeholder="Search", id="search-field", x=907, y=558, w=259, h=20),
    dict(role="AXButton", label="Search", id="search-button", x=1172, y=558, w=57, h=20),
    dict(role="AXButton", title="Jev result 1", id="result-1", x=907, y=612, w=90, h=16),
]


def _jpeg(w: int = 1280, h: int = 831) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), "black").save(buf, "JPEG")
    return buf.getvalue()


def _session() -> Session:
    cfg = Config(provider="fake:scripted", decider="local", grounder="", live_provider="fake:fixture")
    s = Session(cfg)
    s.capabilities = {"ax.query"}
    s.ring.push(Frame(_jpeg(), 1280, 831, s.clock.now()))

    async def ax_query():
        return FIXTURE

    s.ax_query = ax_query
    return s


def test_text_commands_keep_at_refs_and_emails_verbatim():
    async def run():
        s = _session()
        await s.live_start()
        try:
            a = s.live
            found = await a.tool_find("Search button")
            assert found["ref"] == "t1"

            # Typing a word glued to @t1 (as in an address) or text mentioning @t1 / @"..." must not fail or substitute coordinates.
            for line in (
                'type "alice@t1"',
                'type "bob@t99, hi"',
                'type "ping @t1"',
                "type 'ask @\"Search button\"'",
                'say "Look at @t1"',
            ):
                resolved, err = await a._resolve_line(line)
                assert err is None, (line, err)
                assert resolved == line
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_drag_resolves_both_target_refs():
    async def run():
        s = _session()
        await s.live_start()
        try:
            a = s.live
            # Two inline @"..." descriptions in one drag line.
            resolved, err = await a._resolve_line('drag @"search field" @"Search button"')
            assert err is None, err
            assert resolved == "drag 1036 568 1200 568"

            # Two @tN refs in one drag line.
            resolved_refs, err_refs = await a._resolve_line("drag @t1 @t2")
            assert err_refs is None, err_refs
            assert resolved_refs == "drag 1036 568 1200 568"
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_point_resolves_target_refs():
    # point shows a place (Guide); its @tN and @"..." expand like a click's.
    async def run():
        s = _session()
        await s.live_start()
        try:
            a = s.live
            found = await a.tool_find("Search button")
            resolved, err = await a._resolve_line(f"point @{found['ref']}")
            assert err is None, err
            assert resolved == "point 1200 568"
            resolved, err = await a._resolve_line('point @"search field"')
            assert err is None, err
            assert resolved == "point 1036 568"
            resolved, err = await a._resolve_line('point @t1 "Press here, not @t2"')
            assert err is None, err
            assert resolved == 'point 1200 568 "Press here, not @t2"'
            # A point instruction is text: an @ inside it stays as written.
            resolved, err = await a._resolve_line('point "see @t1"')
            assert err is None, err
            assert resolved == 'point "see @t1"'
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_drag_rejects_ungrounded_destination_coordinates():
    async def run():
        s = _session()
        await s.live_start()
        try:
            a = s.live
            found = await a.tool_find("Search button")
            for bad in (f"drag @{found['ref']} 100 100", "drag 1200 568 100 100"):
                resolved, err = await a._resolve_line(bad)
                assert resolved is None, bad
                assert err is not None and "raw coordinates" in err, (bad, err)
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_live_prompt_and_act_tool_include_macos_guidance():
    import sys

    from freefall.live.agent import LIVE_PROMPT, TOOLS

    assert 'drag @"from" @"to"' in LIVE_PROMPT
    assert 'click @"target" right' in LIVE_PROMPT
    assert 'open "App Name"' in LIVE_PROMPT
    assert 'open "https://..."' in LIVE_PROMPT
    assert "Altimeter" in LIVE_PROMPT and "minimize" in LIVE_PROMPT and "drag" in LIVE_PROMPT
    act_tool = next(t for t in TOOLS if t.name == "act")
    assert 'open "App Name"' in act_tool.description
    assert 'drag @"from" @"to"' in act_tool.description
    assert 'click @"target" right' in act_tool.description
    if sys.platform != "win32":
        assert "Never press cmd+space or cmd+tab" in LIVE_PROMPT
        assert "menu bar" in LIVE_PROMPT and "cmd+shift+/" in LIVE_PROMPT


def test_tool_act_resolves_open_drag_and_right_click():
    async def run():
        s = _session()
        sent: list[str] = []

        async def live_act(lines):
            sent.extend(lines)
            return [f"{line} (ok)" for line in lines]

        s.live_act = live_act
        await s.live_start()
        try:
            a = s.live
            res = await a.tool_act(
                [
                    'open "Google Chrome"',
                    'drag @"search field" @"Search button"',
                    'click @"Search button" right',
                ]
            )
            assert res["ok"] is True, res
            assert sent == [
                'open "Google Chrome"',
                "drag 1036 568 1200 568",
                "click 1200 568 right",
            ]
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_live_session_writes_jsonl_events(tmp_path):
    from freefall.live.base import LiveEvent, Usage
    from freefall.telemetry import read_run

    async def run():
        cfg = Config(
            provider="fake:scripted",
            decider="local",
            grounder="",
            live_provider="fake:fixture",
            log_sessions=True,
            runs_dir=str(tmp_path),
        )
        s = Session(cfg)
        s.capabilities = {"ax.query"}
        s.ring.push(Frame(_jpeg(), 1280, 831, s.clock.now()))

        async def ax_query():
            return FIXTURE

        s.ax_query = ax_query
        log_path = s.telemetry.path
        await s.live_start()
        try:
            a = s.live
            a.backend.model = "gemini-4-live"
            await a._on_event(LiveEvent("transcript_in", text="search using sk-testsecret123456", final=True))
            await a._on_event(
                LiveEvent("tool_call", call_id="c1", name="act", args={"lines": ['open "Google Chrome"']})
            )
            await asyncio.gather(*list(a.tasks))
            await a._on_event(LiveEvent("transcript_out", text="Opening Chrome."))
            await a._on_event(LiveEvent("turn_complete"))
            await a._on_event(LiveEvent("usage", usage=Usage(in_text=1000, out_text=200)))
            # Flush check: events are readable before close.
            mid_types = [r["type"] for r in read_run(log_path)]
            assert "live_start" in mid_types
            assert "live_tool" in mid_types
            assert "live_transcript" in mid_types
            assert "live_usage" in mid_types
        finally:
            await s.close()
        return read_run(log_path)

    records = asyncio.run(run())
    types = [r["type"] for r in records]
    for expected in ("live_start", "live_transcript", "live_tool", "live_usage", "live_end"):
        assert expected in types, types
    start = next(r for r in records if r["type"] == "live_start")
    assert "model" in start and "fps" in start
    tool = next(r for r in records if r["type"] == "live_tool")
    assert tool["name"] == "act" and "ms" in tool and isinstance(tool["ok"], bool)
    usage = next(r for r in records if r["type"] == "live_usage")
    assert usage["tokens"] == 1200 and usage["cost_usd"] > 0
    end = next(r for r in records if r["type"] == "live_end")
    assert end["tool_calls"] == 1 and end["cost_usd"] > 0
    raw = "\n".join(str(r) for r in records)
    assert "sk-testsecret123456" not in raw


def test_live_draw_smiley_face_and_spend_chart_with_stats():
    """Live draw accepts freehand raw-pixel shapes (smiley face, spend chart) and stats() returns spend series."""
    from freefall.live.agent import LIVE_PROMPT, TOOLS
    from freefall.live.base import LiveEvent, Usage

    assert "stroke X1 Y1 X2 Y2" in LIVE_PROMPT
    assert "stats()" in LIVE_PROMPT
    tool_names = {t.name for t in TOOLS}
    assert "stats" in tool_names

    async def run():
        s = _session()
        s.capabilities = {"ax.query", "draw"}
        await s.live_start()
        try:
            a = s.live
            a.backend.model = "gemini-live-1"

            async def fake_live_act(lines):
                return [f"{line} (ok)" for line in lines]

            s.live_act = fake_live_act

            # Smiley face using raw pixel coordinates (4 lines)
            smiley = await a.tool_draw(
                [
                    "circle 640 420 90 color=yellow width=5",
                    "circle 608 395 10 color=yellow width=5",
                    "circle 672 395 10 color=yellow width=5",
                    "stroke 598 445 618 468 640 475 662 468 682 445 color=yellow width=5",
                ]
            )
            assert smiley["ok"], smiley

            # Record live usage and query stats()
            await a._on_event(
                LiveEvent("usage", usage=Usage(in_audio=10_000, in_image=5_000, in_text=1_000, out_audio=2_000))
            )
            stats = await a.tool_stats()
            assert stats["ok"]
            assert stats["screen"] == {"width": 1280, "height": 831}
            assert stats["total_usd"] > 0
            assert stats["by_modality_usd"]["audio"] > 0
            assert stats["by_modality_usd"]["screen"] > 0
            assert len(stats["series"]) >= 2

            # Draw an 8-line kept spend chart using draw()
            chart = await a.tool_draw(
                [
                    "box 860 90 360 220 color=gray keep",
                    'text 880 112 "Live Spend" color=orange keep',
                    "line 900 140 900 265 color=gray width=2 keep",
                    "line 900 265 1190 265 color=gray width=2 keep",
                    "stroke 900 265 1000 230 1100 190 1190 155 color=orange width=4 keep",
                    'text 868 148 "$0.10" color=white keep',
                    'text 868 265 "$0.00" color=white keep',
                    'text 900 290 "Audio · Screen · Text" color=cyan keep',
                ]
            )
            assert chart["ok"], chart
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_copy_screen_takes_the_whole_frame():
    # Live may not write pixel coordinates, so `copy X Y W H` was out of its
    # reach and it told the user it cannot take screenshots.
    async def run():
        s = _session()
        sent: list[str] = []

        async def live_act(lines):
            sent.extend(lines)
            return [f"{line} (ok)" for line in lines]

        s.live_act = live_act
        await s.live_start()
        try:
            res = await s.live.tool_act(["copy screen", "Copy the whole screen", 'type "copy screen"'])
            assert res["ok"] is True, res
            assert sent == ["copy 0 0 1280 831", "copy 0 0 1280 831", 'type "copy screen"']
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_live_prompt_says_it_can_take_screenshots():
    from freefall.live.agent import LIVE_PROMPT, TOOLS

    assert "copy screen" in LIVE_PROMPT
    assert "Never tell the user you cannot" in LIVE_PROMPT
    assert "copy screen" in next(t for t in TOOLS if t.name == "act").description


def test_log_keeps_words_never_marked_final_and_cut_off_replies():
    from freefall.live.base import LiveEvent

    async def run():
        s = _session()
        logged: list[dict] = []
        await s.live_start()
        a = s.live
        a._log = lambda type_, **f: logged.append(dict(f, type=type_))
        try:
            for ev in (
                LiveEvent("activity", active=True),
                LiveEvent("transcript_in", text="my key is sk-test"),
                LiveEvent("transcript_out", text="I can't"),
                LiveEvent("interrupted"),
                LiveEvent("transcript_in", text="secret123456"),
                LiveEvent("activity", active=True),
                LiveEvent("transcript_in", text="open mail", final=True),
                LiveEvent("activity", active=True),
                LiveEvent("transcript_in", text="thanks"),
            ):
                await a._on_event(ev)
        finally:
            await s.live_stop()
        return [r for r in logged if r["type"] == "live_transcript"]

    said = asyncio.run(run())
    assert [r["role"] for r in said] == ["agent", "user", "user", "user"]
    assert said[0]["text"] == "I can't" and said[0]["interrupted"] is True
    assert "sk-test" not in said[1]["text"] and "secret123456" not in said[1]["text"]
    assert [r["text"] for r in said[2:]] == ["open mail", "thanks"]


def test_the_same_type_call_right_after_it_ran_does_not_type_twice():
    from freefall.live.agent import REPEAT_S
    from freefall.live.base import LiveEvent

    async def run():
        s = _session()
        sent: list[str] = []

        async def live_act(lines):
            sent.extend(lines)
            return [f"{line} ({'denied: no' if 'bad' in line else 'ok'})" for line in lines]

        s.live_act = live_act
        await s.live_start()
        a = s.live
        try:
            both = await asyncio.gather(a.tool_act(['type "hi"']), a.tool_act(['type "hi"']))
            assert [r["ok"] for r in both] == [True, True]
            assert "already done" in both[1]["note"]
            assert sent == ['type "hi"']

            await a.tool_act(["press tab"])  # another field: the same text is meant
            await a.tool_act(['type "hi"'])
            assert sent == ['type "hi"', "press tab", 'type "hi"']

            await a._on_event(LiveEvent("activity", active=True))  # "again"
            await a.tool_act(['type "hi"'])
            assert sent.count('type "hi"') == 3

            a.last_act_t -= REPEAT_S
            await a.tool_act(['type "hi"'])
            assert sent.count('type "hi"') == 4

            sent.clear()
            for _ in range(2):  # keys repeat on purpose; a line that failed may be tried again
                await a.tool_act(["press down"])
                await a.tool_act(["press down"])
                await a.tool_act(['type "bad"'])
                await a.tool_act(['type "bad"'])
            assert sent.count("press down") == 4 and sent.count('type "bad"') == 4
        finally:
            await s.live_stop()

    asyncio.run(run())
