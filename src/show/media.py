"""Turn files, URLs and YouTube links into something the receiver will play.

The receiver plays H.264 (8-bit 4:2:0) with AAC audio, as an MP4 served with Range
support or as HLS. Anything else is transcoded.

A transcode is served as a VOD HLS playlist written up front from the known
duration, with keyframes forced every SEG seconds so the segments ffmpeg cuts
match the playlist exactly. Why not let ffmpeg write a growing EVENT playlist: a
player treats a playlist without ENDLIST as live and may start at the live edge,
skipping the beginning, and it cannot seek. The server waits for segments that do
not exist yet (serve.py).
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SEG = 4.0
MAX_H = 1080


class MediaError(Exception):
    pass


def need(tool: str) -> str:
    path = shutil.which(tool)
    if path is None:
        raise MediaError(f"{tool} is required but not installed")
    return path


def is_url(src: str) -> bool:
    return src.startswith(("http://", "https://"))


def probe(src: str, headers: str = "") -> dict[str, Any]:
    cmd = [need("ffprobe"), "-v", "error", "-show_format", "-show_streams", "-of", "json"]
    if headers:
        cmd += ["-headers", headers]
    proc = subprocess.run(cmd + [src], capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise MediaError(f"cannot read {src}: {proc.stderr.strip()[-300:]}")
    data: dict[str, Any] = json.loads(proc.stdout or "{}")
    return data


def _streams(info: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [s for s in info.get("streams", []) if s.get("codec_type") == kind
            and not s.get("disposition", {}).get("attached_pic")]


def duration(info: dict[str, Any]) -> float:
    try:
        return float(info.get("format", {}).get("duration") or 0.0)
    except ValueError:
        return 0.0


def direct_ok(info: dict[str, Any]) -> bool:
    """Can the receiver play this file exactly as it is?"""
    fmt = info.get("format", {}).get("format_name", "")
    if "mp4" not in fmt and "mov" not in fmt:
        return False
    video = _streams(info, "video")
    audio = _streams(info, "audio")
    if len(video) != 1 or video[0].get("codec_name") != "h264":
        return False
    if video[0].get("pix_fmt") not in ("yuv420p", "yuvj420p"):
        return False
    if int(video[0].get("height") or 0) > MAX_H:
        return False
    return all(a.get("codec_name") == "aac" for a in audio)


_nvenc_ok: bool | None = None


def nvenc_available() -> bool:
    global _nvenc_ok
    if _nvenc_ok is None:
        proc = subprocess.run(
            [need("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "color=black:s=256x144:d=0.2",
             "-c:v", "h264_nvenc", "-f", "null", "-"],
            capture_output=True, timeout=30, check=False)
        _nvenc_ok = proc.returncode == 0
    return _nvenc_ok


def video_encoder_args() -> list[str]:
    # NVENC is a separate engine from the CUDA cores other tools use and costs
    # ~100 MB of VRAM; libx264 is the fallback when the GPU is unavailable.
    if nvenc_available():
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "23",
                "-b:v", "8M", "-maxrate", "12M", "-bufsize", "16M", "-profile:v", "high",
                "-forced-idr", "1"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-profile:v", "high",
            "-maxrate", "12M", "-bufsize", "16M"]


@dataclass
class Input:
    """One ffmpeg input: a path or URL plus optional HTTP headers."""
    src: str
    headers: str = ""

    def args(self) -> list[str]:
        out = ["-headers", self.headers] if self.headers else []
        if is_url(self.src):
            out += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        return out + ["-i", self.src]


@dataclass
class Plan:
    """How a video will reach the receiver."""
    kind: str                       # "direct" | "vod" | "live"
    duration: float = 0.0
    inputs: list[Input] = field(default_factory=list)
    has_audio: bool = True
    path: Path | None = None        # direct: the file to serve


def plan_video(src: str, headers: str = "", inputs: list[Input] | None = None,
               known_duration: float = 0.0) -> Plan:
    if inputs:
        return Plan("vod" if known_duration > 0 else "live", known_duration, inputs, True)
    info = probe(src, headers)
    if not _streams(info, "video"):
        raise MediaError(f"{src} has no video stream")
    dur = duration(info)
    has_audio = bool(_streams(info, "audio"))
    if not is_url(src) and direct_ok(info):
        return Plan("direct", dur, [], has_audio, Path(src))
    return Plan("vod" if dur > 0 else "live", dur, [Input(src, headers)], has_audio)


def vod_playlist(dur: float, seg: float = SEG) -> str:
    n = max(1, math.ceil(dur / seg - 1e-6))
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{math.ceil(seg)}",
             "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for i in range(n):
        length = min(seg, dur - i * seg) if i == n - 1 else seg
        lines += [f"#EXTINF:{max(length, 0.1):.3f},", f"seg{i:05d}.ts"]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def transcode_cmd(plan: Plan, outdir: Path) -> list[str]:
    """ffmpeg writing HLS segments seg00000.ts... into outdir."""
    cmd = [need("ffmpeg"), "-hide_banner", "-loglevel", "warning", "-nostdin", "-y"]
    for inp in plan.inputs:
        cmd += inp.args()
    cmd += ["-map", "0:v:0"]
    if plan.has_audio:
        cmd += ["-map", f"{len(plan.inputs) - 1}:a:0?"]
    cmd += ["-vf", f"scale=-2:'min({MAX_H},ih)',format=yuv420p", *video_encoder_args(),
            "-force_key_frames", f"expr:gte(t,n_forced*{SEG:g})",
            "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
            "-f", "hls", "-hls_time", f"{SEG:g}", "-hls_list_size", "0",
            "-hls_flags", "temp_file+independent_segments", "-start_number", "0",
            "-hls_segment_filename", str(outdir / "seg%05d.ts"), str(outdir / "ffmpeg.m3u8")]
    if plan.kind == "live":
        # Unknown duration: let ffmpeg own the playlist (an EVENT playlist).
        cmd[cmd.index("-hls_list_size"):cmd.index("-hls_list_size")] = [
            "-hls_playlist_type", "event"]
        cmd[-1] = str(outdir / "index.m3u8")
    return cmd


def live_hls_cmd(outdir: Path) -> list[str]:
    """ffmpeg repackaging an MPEG-TS on stdin as a sliding live HLS playlist."""
    # loglevel fatal: until the first IDR arrives the parser logs "non-existing PPS"
    # once per packet, which is expected and would flood the log.
    return [need("ffmpeg"), "-hide_banner", "-loglevel", "fatal", "-nostdin", "-y",
            "-fflags", "+genpts", "-f", "mpegts", "-i", "pipe:0", "-c", "copy",
            "-f", "hls", "-hls_time", "1", "-hls_list_size", "6",
            "-hls_flags", "delete_segments+temp_file+independent_segments",
            "-hls_segment_filename", str(outdir / "live%06d.ts"), str(outdir / "index.m3u8")]


# ---- YouTube -----------------------------------------------------------------

YT_FORMAT = ("bv*[height<=1080][vcodec^=avc1]+ba[acodec^=mp4a]/"
             "bv*[height<=1080]+ba/b[height<=1080]/b")


def _headers(h: dict[str, str] | None) -> str:
    return "".join(f"{k}: {v}\r\n" for k, v in (h or {}).items())


def youtube(link: str) -> tuple[str, Plan]:
    """Resolve a YouTube (or any yt-dlp site) link to stream URLs. Returns (title, plan)."""
    proc = subprocess.run([need("yt-dlp"), "-J", "--no-playlist", "--no-warnings",
                           "-f", YT_FORMAT, link],
                          capture_output=True, text=True, timeout=120, check=False)
    if proc.returncode != 0:
        raise MediaError(f"yt-dlp could not resolve {link}: {proc.stderr.strip()[-400:]}")
    info = json.loads(proc.stdout)
    fmts = info.get("requested_formats") or [info]
    inputs = [Input(f["url"], _headers(f.get("http_headers"))) for f in fmts if f.get("url")]
    if not inputs:
        raise MediaError(f"yt-dlp returned no stream URL for {link}")
    if info.get("is_live"):
        dur = 0.0
    else:
        dur = float(info.get("duration") or 0.0)
    plan = Plan("vod" if dur > 0 else "live", dur, inputs, True)
    return str(info.get("title") or link), plan


# ---- images ------------------------------------------------------------------


def fetch(url: str, dest: Path) -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": "show/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
    except OSError as exc:
        raise MediaError(f"cannot download {url}: {exc}") from exc
    return dest


def image_to_jpeg(src: Path, dest: Path) -> Path:
    """Fit into 1920x1080 and encode as baseline JPEG (what /photo accepts)."""
    proc = subprocess.run(
        [need("ffmpeg"), "-v", "error", "-y", "-i", str(src), "-frames:v", "1",
         "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,format=yuvj420p",
         "-q:v", "2", str(dest)],
        capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0 or not dest.exists():
        raise MediaError(f"cannot read image {src}: {proc.stderr.strip()[-300:]}")
    return dest


def image_to_video(src: Path, dest: Path, seconds: int = 600) -> Path:
    """An image as a still H.264 MP4, for receivers whose /photo does not work.

    1 fps keeps ten minutes of still picture tiny and quick to encode; on the HY350 it
    shows after a few seconds of buffering (the AirPlay photo is instant).
    """
    proc = subprocess.run(
        [need("ffmpeg"), "-v", "error", "-y", "-loop", "1", "-framerate", "1", "-i", str(src),
         "-t", str(seconds),
         "-vf", ("scale=1920:1080:force_original_aspect_ratio=decrease,"
                 "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,format=yuv420p"),
         "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage", "-g", "10",
         "-r", "1", "-movflags", "+faststart", str(dest)],
        capture_output=True, text=True, timeout=300, check=False)
    if proc.returncode != 0:
        raise MediaError(f"cannot make a video from {src}: {proc.stderr.strip()[-300:]}")
    return dest
