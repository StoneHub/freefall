"""A drag line is stale when either end changed on screen, however small that
change is next to the whole path (a dialog that opened over the drop point)."""

from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from freefall.commands import parse_line
from freefall.server.dispatch import stale


def frame(t, *boxes, size=(1280, 800)):
    im = Image.new("RGB", size, (240, 240, 240))
    for b in boxes:
        ImageDraw.Draw(im).rectangle(b, fill=(30, 30, 30))
    out = BytesIO()
    im.save(out, "JPEG", quality=80)
    return SimpleNamespace(jpeg=out.getvalue(), width=size[0], height=size[1], t=t, meta={"display": 1})


def drag(x, y, x2, y2):
    return parse_line(f"drag {x} {y} {x2} {y2}", width=1280, height=800)


END = (900, 550, 1100, 650)  # a 200x100 dialog over the drop point
START = (60, 50, 260, 150)
MIDDLE = (500, 300, 560, 340)  # something small half way


@pytest.mark.parametrize("box,want", [(END, True), (START, True), (MIDDLE, False)])
def test_a_change_at_either_end_is_stale(box, want):
    assert stale(drag(100, 100, 1000, 600), frame(0), frame(3, box), 3) is want


def test_an_unchanged_or_fresh_drag_runs():
    assert not stale(drag(100, 100, 1000, 600), frame(0), frame(3), 3)
    assert not stale(drag(100, 100, 1000, 600), frame(0), frame(1, END), 1)
