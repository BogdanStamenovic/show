from __future__ import annotations

import re

from show.desktop import pipeline_description


def _desc(crop: tuple[int, int, int, int] | None) -> str:
    return pipeline_description(7, 3, virtual=True, size=(1920, 1080), crop=crop,
                                audio_device="", fps=50)


def test_window_is_letterboxed_not_stretched() -> None:
    d = _desc((594, 292, 732, 528))   # the 6a test window, ~1.39:1
    w, h = map(int, re.search(r"videoscale ! video/x-raw,width=(\d+),height=(\d+)", d).groups())
    assert h == 720 and abs(w / h - 732 / 528) < 0.01
    box = dict(re.findall(r"(left|right|top|bottom)=(-?\d+)", d.split("videobox")[1]))
    assert -int(box["left"]) + w + -int(box["right"]) == 1280


def test_crop_stays_inside_screen() -> None:
    d = _desc((1800, 1000, 400, 300))
    crop = dict(re.findall(r"(left|right|top|bottom)=(-?\d+)", d.split("videocrop")[1].split("!")[0]))
    assert all(int(v) >= 0 for v in crop.values())


def test_whole_screen_has_no_crop() -> None:
    d = _desc(None)
    assert "videocrop" not in d and "framerate=50/1" in d and "gop-size=50" in d
