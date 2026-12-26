"""The on-screen countdown before an outside agent takes the mouse and keyboard.

A Drive task the user starts is no surprise. One an MCP client starts is: the
pointer moves by itself. So Freefall draws 5, 4, 3, 2, 1 by hand on its overlay
first, with a card that says what is about to happen. Esc twice stops it there.
Draw lines only: nothing here moves the pointer or types.
"""

from __future__ import annotations

SECONDS = 5
MAX_SECONDS = 9
MAX_WHAT = 160
GROUP = "headsup"

# Each digit as pen strokes in a box 100 wide and 160 high: a start, then points.
DIGITS: dict[int, list[list[tuple[int, int]]]] = {
    1: [[(22, 34), (56, 0), (56, 160)]],
    2: [[(6, 38), (22, 8), (54, 0), (86, 14), (92, 48), (66, 92), (4, 160), (98, 160)]],
    3: [[(8, 18), (46, 0), (88, 18), (84, 58), (44, 76), (90, 96), (94, 136), (50, 160), (4, 142)]],
    4: [[(70, 160), (70, 0), (0, 108), (100, 108)]],
    5: [[(90, 0), (18, 0), (10, 70), (52, 58), (92, 82), (92, 130), (52, 160), (4, 144)]],
    6: [[(80, 4), (34, 40), (8, 100), (24, 150), (62, 158), (92, 126), (76, 88), (38, 84), (10, 112)]],
    7: [[(4, 0), (96, 0), (36, 160)]],
    8: [[(50, 74), (14, 40), (50, 0), (86, 40), (50, 74), (6, 118), (50, 160), (94, 118), (50, 74)]],
    9: [[(88, 48), (52, 78), (12, 48), (46, 0), (88, 30), (88, 80), (62, 160)]],
}


def color(n: int) -> str:
    return "red" if n <= 1 else "orange" if n <= 3 else "teal"


def tick_lines(n: int, width: int, height: int) -> list[str]:
    """The draw lines for one second of the countdown, in frame pixels."""
    cx, cy, r = width // 2, round(height * 0.36), round(height * 0.2)
    scale = r * 1.05 / 160  # the digit fills about half of the ring's height
    ox, oy = cx - 50 * scale, cy - 80 * scale
    out = [f"erase group={GROUP}-digit", f"circle {cx} {cy} {r} @{GROUP}-ring color={color(n)} width=8 group={GROUP}"]
    for stroke in DIGITS[n]:
        pts = [(round(ox + x * scale), round(oy + y * scale)) for x, y in stroke]
        moves = [b - a for p, q in zip(pts, pts[1:]) for a, b in zip(p, q)]
        nums = " ".join(str(v) for v in (*pts[0], *moves))
        out.append(f"pen {nums} color={color(n)} width=16 speed=1600 group={GROUP}-digit")
    return out


def card_line(what: str, width: int, height: int) -> str:
    # One line of plain text: an agent's words never become a second draw line.
    what = " ".join(what.split()).replace("\\", "/").replace('"', "'")
    what = what if len(what) <= MAX_WHAT else what[: MAX_WHAT - 1] + "…"
    text = f"Hands off: Freefall is about to use your mouse and keyboard\\n{what}\\nEsc twice stops it"
    return f'card {round(width * 0.36)} {round(height * 0.62)} "{text}" @{GROUP}-card group={GROUP}'


def end_lines() -> list[str]:
    """Only its own drawings: the user's stay."""
    return [f"erase group={GROUP}-digit", f"erase group={GROUP}"]
