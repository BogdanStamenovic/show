"""Cast sessions: one detached runner process per thing on the wall.

Why a detached runner: the receiver stops as soon as the sender's connection
closes, a transcode or a desktop capture has to keep running, and the media server
has to keep answering. So `show video X` spawns a runner, waits until the picture
is up, and returns; `show stop` signals the runner, which tells the receiver to
stop and tears down everything it started (ffmpeg, the capture, Chrome, its audio
sink, the show desktop). Only one session exists at a time: a projector shows one
thing.

The runner writes its progress to session.json; that file is the whole interface
between the runner and the CLI.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import ShowError
from .airplay import AirPlay, AirPlayError
from .state import cache_dir, read_json, session_file, state_dir, write_json

MODES = ("image", "video", "youtube", "window", "screen", "url")
START_TIMEOUT = 180.0
SINK_NAME = "show_cast"


@dataclass
class Spec:
    mode: str
    what: str = ""
    target: str | None = None
    desktop: str | None = None
    audio: str = "auto"            # auto | none | a pulse source name
    as_video: bool = False
    start: float = 0.0
    cursor: bool = True
    raise_window: bool = False
    fps: int = 50


@dataclass
class Session:
    pid: int
    spec: dict[str, Any]
    phase: str = "starting"        # starting | playing | ended | error | stopped
    detail: str = ""
    target: dict[str, Any] = field(default_factory=dict)
    url: str = ""
    title: str = ""
    started: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    position: float = 0.0
    duration: float = 0.0
    cleanup: dict[str, Any] = field(default_factory=dict)
    log: str = ""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"_session" in cmd


def current() -> dict[str, Any] | None:
    s = read_json(session_file())
    if s is None:
        return None
    s["alive"] = _pid_alive(int(s.get("pid", 0)))
    return s


# ---- control side (the CLI) ------------------------------------------------------

def start(spec: Spec, log: Callable[[str], None], wait: float = START_TIMEOUT) -> dict[str, Any]:
    stop(log=lambda _m: None)
    specfile = state_dir() / "spec.json"
    write_json(specfile, asdict(spec))
    logfile = state_dir() / "session.log"
    session_file().unlink(missing_ok=True)
    with open(logfile, "ab") as lf:
        lf.write(f"\n==== {time.strftime('%F %T')} {spec.mode} {spec.what}\n".encode())
        lf.flush()
        proc = subprocess.Popen([sys.executable, "-m", "show", "_session", str(specfile)],
                                stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
                                start_new_session=True)
    end = time.monotonic() + wait
    last = ""
    while time.monotonic() < end:
        s = read_json(session_file())
        if s and s.get("detail") and s["detail"] != last:
            last = s["detail"]
            log(last)
        if s and s.get("phase") in ("playing", "ended", "error", "stopped"):
            if s["phase"] == "error":
                raise ShowError(s.get("detail") or "cast failed")
            return s
        if proc.poll() is not None:
            tail = logfile.read_text(errors="replace").splitlines()[-8:]
            raise ShowError(f"cast runner exited (rc={proc.returncode}):\n" + "\n".join(tail))
        time.sleep(0.2)
    raise ShowError(f"nothing on the wall after {wait:.0f}s; still trying in the background "
                    f"(pid {proc.pid}); `show status` / `show stop`")


def stop(log: Callable[[str], None], target: str | None = None) -> bool:
    """Stop the current session. Returns True if something was stopped."""
    s = read_json(session_file())
    stopped = False
    if s is not None:
        pid = int(s.get("pid", 0))
        if _pid_alive(pid):
            os.kill(pid, signal.SIGTERM)
            end = time.monotonic() + 15
            while time.monotonic() < end and _pid_alive(pid):
                time.sleep(0.1)
            if _pid_alive(pid):
                log(f"runner {pid} did not exit; killing its process group")
                try:
                    os.killpg(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            stopped = True
        # Whatever the runner could not clean up (it was killed, or it crashed).
        s = read_json(session_file()) or s
        _cleanup(s.get("cleanup") or {}, log)
        if s.get("phase") in ("starting", "playing"):
            s["phase"] = "stopped"
            s["detail"] = "stopped"
            write_json(session_file(), s)
        tgt = (s.get("target") or {}).get("host")
        if tgt and not stopped:
            _send_stop(tgt, int((s.get("target") or {}).get("port") or 7000))
    elif target:
        from .discover import resolve
        t = resolve(target)
        _send_stop(t.host, t.port)
        stopped = True
    return stopped


def _send_stop(host: str, port: int) -> None:
    try:
        ap = AirPlay(host, port, timeout=3)
    except AirPlayError:
        return
    try:
        ap.stop()
    except (AirPlayError, OSError):
        pass
    finally:
        ap.close()


def _cleanup(c: dict[str, Any], log: Callable[[str], None]) -> None:
    from . import desktop
    if c.get("sink_module") is not None:
        desktop.remove_sink(int(c["sink_module"]))
    for pid in c.get("pids", []):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    if c.get("show_desktop"):
        log("stopping the show virtual desktop")
        desktop.stop_show_desktop()
    wd = c.get("workdir")
    if wd and Path(wd).is_dir() and Path(wd).parent == cache_dir():
        shutil.rmtree(wd, ignore_errors=True)


# ---- runner side -----------------------------------------------------------------

class Runner:
    def __init__(self, spec: Spec) -> None:
        self.spec = spec
        self.s = Session(pid=os.getpid(), spec=asdict(spec), log=str(state_dir() / "session.log"))
        self.stopping = False
        self.procs: list[subprocess.Popen[bytes]] = []
        self.producer: subprocess.Popen[bytes] | None = None
        self.cast: Any = None
        self.pipeline: Any = None
        self.ap: AirPlay | None = None
        self.server: Any = None
        self.live = False
        self.photo = False
        self.workdir = cache_dir() / f"session-{os.getpid()}"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.s.cleanup["workdir"] = str(self.workdir)

    # state
    def update(self, **kw: Any) -> None:
        for k, v in kw.items():
            setattr(self.s, k, v)
        self.s.updated = time.time()
        write_json(session_file(), asdict(self.s))
        if "detail" in kw:
            print(time.strftime("%T"), kw["detail"], flush=True)

    def _signal(self, *_a: object) -> None:
        self.stopping = True

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._signal)
        signal.signal(signal.SIGINT, self._signal)
        signal.signal(signal.SIGHUP, self._signal)
        try:
            self._run()
            return 0
        except Exception as exc:  # noqa: BLE001 -- the runner reports every failure via session.json
            self.update(phase="error", detail=f"{type(exc).__name__}: {exc}")
            return 1
        finally:
            self._teardown()

    def _run(self) -> None:
        from . import discover
        from .serve import MediaServer
        sp = self.spec
        self.update(detail="looking for the projector")
        tgt = discover.resolve(sp.target)
        self.update(target=asdict(tgt), detail=f"projector: {tgt.name} at {tgt.host}")
        self.server = MediaServer(self.workdir)
        self.server.start()
        base = f"http://{discover.local_ip_for(tgt.host)}:{self.server.port}"
        self.ap = AirPlay(tgt.host, tgt.port)
        url = getattr(self, f"_prepare_{sp.mode}")(base)
        if self.stopping:
            return
        if url:
            self.update(url=url, detail="asking the projector to play")
            self.ap.play(url, sp.start)
        self.update(phase="playing", detail=f"on the wall: {self.s.title or sp.what}")
        self._hold()

    # ---- preparing each kind of source

    def _prepare_image(self, base: str) -> str:
        from . import media
        src = self.spec.what
        self.s.title = Path(src.split("?")[0]).name or src
        local = (media.fetch(src, self.workdir / "download") if media.is_url(src)
                 else Path(src).expanduser())
        if not local.is_file():
            raise ShowError(f"no such image: {src}")
        jpeg = media.image_to_jpeg(local, self.workdir / "photo.jpg")
        if not self.spec.as_video:
            assert self.ap is not None
            try:
                self.ap.photo(jpeg.read_bytes())
                self.photo = True
                return ""
            except AirPlayError as exc:
                self.update(detail=f"/photo refused ({exc}); sending it as a still video")
        media.image_to_video(jpeg, self.workdir / "still.mp4")
        return f"{base}/still.mp4"

    def _prepare_video(self, base: str) -> str:
        from . import media
        src = self.spec.what
        if not media.is_url(src):
            p = Path(src).expanduser()
            if not p.is_file():
                raise ShowError(f"no such file: {src}")
            src = str(p.resolve())
        self.s.title = Path(src.split("?")[0]).name or src
        self.update(detail="checking the video")
        return self._play_plan(media.plan_video(src), base)

    def _prepare_youtube(self, base: str) -> str:
        from . import media
        self.update(detail="resolving the link with yt-dlp")
        title, plan = media.youtube(self.spec.what)
        self.s.title = title
        return self._play_plan(plan, base)

    def _play_plan(self, plan: Any, base: str) -> str:
        from . import media
        self.s.duration = plan.duration
        if plan.kind == "direct":
            self.server.add("media.mp4", plan.path)
            self.update(detail="playable as is; serving the file")
            return f"{base}/media.mp4"
        self.live = plan.kind == "live"
        if not self.live:
            (self.workdir / "vod.m3u8").write_text(media.vod_playlist(plan.duration))
        enc = "NVENC" if media.nvenc_available() else "libx264"
        self.update(detail=f"transcoding to H.264/AAC ({enc}) while it plays")
        self.producer = self._spawn(media.transcode_cmd(plan, self.workdir))
        self.server.producer_alive = lambda: self.producer is not None and \
            self.producer.poll() is None
        first = self.workdir / ("index.m3u8" if self.live else "seg00001.ts")
        self._wait_for(first, 90, "the transcode produced nothing")
        return f"{base}/{'index' if self.live else 'vod'}.m3u8"

    def _prepare_screen(self, base: str) -> str:
        from . import desktop
        d = desktop.find_desktop(self.spec.desktop)
        self.s.title = f"desktop {d.name}"
        return self._capture(d, None, self._audio_for(d, private=False), base)

    def _prepare_window(self, base: str) -> str:
        from . import desktop
        self.update(detail=f"looking for window {self.spec.what!r}")
        w = desktop.find_window(self.spec.what, self.spec.desktop)
        self.s.title = f"{w.title or w.app} (on {w.desktop.name})"
        self.update(detail=f"found {self.s.title}, box {w.box}")
        cover = desktop.covered_by(w)
        if cover and self.spec.raise_window:
            self.update(detail=f"raising it above {cover!r}")
            desktop.raise_window(w)
            self._sleep(1.0)
            w = desktop.find_window(self.spec.what, w.desktop.name)
        elif cover:
            self.update(detail=f"warning: it is covered by {cover!r}; the wall shows what is "
                        "on top (--raise brings it forward)")
        return self._capture(w.desktop, w.box, self._audio_for(w.desktop, private=False), base)

    def _prepare_url(self, base: str) -> str:
        from . import desktop
        self.update(detail="starting the show virtual desktop")
        d, started = desktop.ensure_show_desktop()
        if started:
            self.s.cleanup["show_desktop"] = True
        audio = "none"
        if self.spec.audio != "none":
            self.s.cleanup["sink_module"] = desktop.create_sink(SINK_NAME)
            audio = f"{SINK_NAME}.monitor"
        self.update(detail=f"opening {self.spec.what} in Chrome on desktop {d.name}")
        chrome = desktop.launch_browser(d, self.spec.what, SINK_NAME,
                                        state_dir() / "chrome-profile", self.workdir / "chrome.log")
        self.procs.append(chrome)
        self.s.cleanup.setdefault("pids", []).append(chrome.pid)
        self.s.title = self.spec.what
        # Chrome does not expose its window over AT-SPI unless accessibility is on,
        # so there is nothing to wait on: give it a moment, then close the overview
        # a fresh shell starts in.
        self._sleep(3)
        desktop.leave_overview(d)
        self._sleep(1.5)
        return self._capture(d, None, audio if self.spec.audio == "auto" else self.spec.audio,
                             base)

    def _audio_for(self, d: Any, private: bool) -> str:
        from . import desktop
        if self.spec.audio == "none":
            return ""
        if self.spec.audio != "auto":
            return self.spec.audio
        return desktop.default_monitor()

    def _capture(self, d: Any, crop: tuple[int, int, int, int] | None, audio: str,
                 base: str) -> str:
        from gi.repository import Gst

        from . import desktop, media
        Gst.init(None)
        self.live = True
        self.cast = desktop.ScreenCast(d)
        node = self.cast.start(cursor=self.spec.cursor)
        self.update(detail=f"capturing desktop {d.name} (PipeWire node {node})"
                    + (f", sound from {audio}" if audio else ", no sound"))
        self.producer = subprocess.Popen(media.live_hls_cmd(self.workdir), stdin=subprocess.PIPE)
        self.procs.append(self.producer)
        assert self.producer.stdin is not None
        fd = self.producer.stdin.fileno()
        desc = desktop.pipeline_description(
            node, fd, virtual=self.cast.virtual, size=d.size, crop=crop,
            audio_device="" if audio in ("", "none") else audio, fps=self.spec.fps)
        self.pipeline = Gst.parse_launch(desc)
        self.pipeline.set_state(Gst.State.PLAYING)
        self.server.producer_alive = lambda: self.producer is not None and \
            self.producer.poll() is None
        self._wait_for(self.workdir / "live000002.ts", 30, "the desktop stream produced nothing")
        return f"{base}/index.m3u8"

    # ---- helpers

    def _spawn(self, cmd: list[str]) -> subprocess.Popen[bytes]:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < end:
            if self.cast is not None:
                self.cast.pump(0.1)
            else:
                time.sleep(0.1)

    def _wait_for(self, path: Path, timeout: float, what: str) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.stopping:
            if path.exists():
                return
            if self.producer is not None and self.producer.poll() is not None:
                # A short video can finish before segment 1 exists.
                if any(self.workdir.glob("*.ts")):
                    return
                raise ShowError(f"{what} (ffmpeg exited {self.producer.returncode}; "
                                f"see {self.s.log})")
            self._sleep(0.2)
        if not self.stopping:
            raise ShowError(f"{what} within {timeout:.0f}s")

    def _bus_error(self) -> str:
        from gi.repository import Gst
        if self.pipeline is None:
            return ""
        msg = self.pipeline.get_bus().pop_filtered(Gst.MessageType.ERROR)
        if msg is None:
            return ""
        err, dbg = msg.parse_error()
        return f"{err.message} ({dbg})"

    def _hold(self) -> None:
        """Keep the connection busy, watch for the end, publish progress."""
        assert self.ap is not None
        seen_playing = False
        idle = 0
        while not self.stopping:
            self._sleep(2)
            if self.stopping:
                break
            err = self._bus_error() if self.pipeline is not None else ""
            if err:
                raise ShowError(f"capture failed: {err}")
            if self.live and self.producer is not None and self.producer.poll() is not None:
                raise ShowError(f"the stream producer exited ({self.producer.returncode})")
            try:
                info = self.ap.playback_info()
            except (AirPlayError, OSError) as exc:
                self.update(phase="ended", detail=f"projector closed the connection ({exc})")
                return
            if self.photo:
                continue
            pos = float(info.get("position") or 0.0)
            dur = float(info.get("duration") or 0.0)
            rate = float(info.get("rate") or 0.0)
            if info.get("readyToPlay") or rate > 0:
                seen_playing = True
            self.s.position, self.s.updated = pos, time.time()
            if dur > 0 and not self.live:
                self.s.duration = dur
            write_json(session_file(), asdict(self.s))
            if not seen_playing:
                continue
            if not self.live and self.s.duration > 0 and pos >= self.s.duration - 1.5:
                self.update(phase="ended", detail="finished")
                return
            idle = idle + 1 if (not info or (rate == 0 and pos == 0)) else 0
            if idle >= 3:
                self.update(phase="ended", detail="the projector is no longer playing")
                return

    def _teardown(self) -> None:
        if self.ap is not None:
            if self.stopping or self.s.phase in ("error",):
                try:
                    self.ap.stop()
                except (AirPlayError, OSError):
                    pass
            self.ap.close()
        if self.pipeline is not None:
            from gi.repository import Gst as G
            self.pipeline.set_state(G.State.NULL)
        if self.cast is not None:
            self.cast.stop()
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        if self.server is not None:
            self.server.close()
        c = dict(self.s.cleanup)
        c.pop("pids", None)
        _cleanup(c, lambda m: self.update(detail=m))
        self.s.cleanup = {}
        if self.s.phase in ("starting", "playing"):
            self.s.phase = "stopped"
            self.s.detail = "stopped"
        write_json(session_file(), asdict(self.s))


def run_session(specfile: str) -> int:
    data = read_json(Path(specfile))
    if data is None:
        print(f"show: cannot read {specfile}", file=sys.stderr)
        return 2
    return Runner(Spec(**data)).run()
