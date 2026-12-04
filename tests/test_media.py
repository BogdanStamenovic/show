from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from show import media

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def _info(fmt: str, vcodec: str, acodec: str | None, pix: str = "yuv420p", h: int = 720) -> dict:
    streams = [{"codec_type": "video", "codec_name": vcodec, "pix_fmt": pix, "height": h}]
    if acodec:
        streams.append({"codec_type": "audio", "codec_name": acodec})
    return {"format": {"format_name": fmt, "duration": "10"}, "streams": streams}


@pytest.mark.parametrize("info, ok", [
    (_info("mov,mp4,m4a", "h264", "aac"), True),
    (_info("mov,mp4,m4a", "h264", None), True),
    (_info("mov,mp4,m4a", "h264", "opus"), False),
    (_info("mov,mp4,m4a", "hevc", "aac"), False),
    (_info("matroska,webm", "h264", "aac"), False),
    (_info("mov,mp4,m4a", "h264", "aac", pix="yuv420p10le"), False),
    (_info("mov,mp4,m4a", "h264", "aac", h=2160), False),
])
def test_direct_ok(info: dict, ok: bool) -> None:
    assert media.direct_ok(info) is ok


def test_vod_playlist_segments_cover_duration() -> None:
    text = media.vod_playlist(10.0, 4.0)
    assert text.count("#EXTINF") == 3
    assert "#EXTINF:2.000," in text
    assert text.rstrip().endswith("#EXT-X-ENDLIST")
    assert "seg00002.ts" in text and "seg00003.ts" not in text


def test_vod_playlist_exact_multiple() -> None:
    assert media.vod_playlist(8.0, 4.0).count("#EXTINF") == 2


def test_live_transcode_uses_event_playlist(tmp_path: Path) -> None:
    plan = media.Plan("live", 0.0, [media.Input("http://x/y")], True)
    cmd = media.transcode_cmd(plan, tmp_path)
    assert "event" in cmd and cmd[-1].endswith("index.m3u8")


def test_two_inputs_map_audio_from_second(tmp_path: Path) -> None:
    plan = media.Plan("vod", 5.0, [media.Input("v"), media.Input("a")], True)
    cmd = media.transcode_cmd(plan, tmp_path)
    assert "1:a:0?" in cmd


@needs_ffmpeg
def test_transcode_segments_match_playlist(tmp_path: Path) -> None:
    src = tmp_path / "in.webm"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x240:r=25:d=10",
                    "-f", "lavfi", "-i", "sine=d=10", "-c:v", "libvpx", "-c:a", "libopus",
                    "-shortest", str(src)], check=True)
    plan = media.plan_video(str(src))
    assert plan.kind == "vod"
    out = tmp_path / "out"
    out.mkdir()
    subprocess.run(media.transcode_cmd(plan, out), check=True)
    produced = sorted(p.name for p in out.glob("seg*.ts"))
    expected = [ln for ln in media.vod_playlist(plan.duration).splitlines() if ln.endswith(".ts")]
    assert produced == expected
