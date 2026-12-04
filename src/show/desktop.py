"""Live desktops: capture a GNOME screen (real or use-computer virtual) as H.264+AAC.

Capture is Mutter's own ScreenCast D-Bus API, the same one use-computer and
gnome-remote-desktop use: no consent dialog, frames arrive as a PipeWire node.
A standalone ScreenCast session (no RemoteDesktop) is enough because show only
watches, it never injects input.

Virtual desktops are use-computer's (`use-computer vd ...`); show talks to them
only through that CLI and the bus address it reports, never through its internals.

Why windows are cropped instead of recorded: Mutter's RecordWindow needs a window
id, and the only source of ids (org.gnome.Shell.Introspect.GetWindows) answers
AccessDenied to anything but the desktop portal. use-computer's accessibility
listing gives each window's title and box, so show crops the desktop to that box.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SC = "org.gnome.Mutter.ScreenCast"
REAL_BUS = f"unix:path=/run/user/{os.getuid()}/bus"
SHOW_DESKTOP = "show"
# Frame rate must divide 50: the HY350 panel runs at 50 Hz. Measured on the wall
# 2026-12-05: 30 fps stutters most, 60 has frequent tiny stutters, 25 none, 50
# "clearly better" than 25. 50 fps costs ~58% of one core (openh264), 25 ~30%.
OUT_W, OUT_H, FPS = 1280, 720, 50


class DesktopError(Exception):
    pass


def _uc(*args: str, desktop: str | None = None, timeout: float = 60,
        env: dict[str, str] | None = None) -> Any:
    cmd = ["use-computer"]
    if desktop is not None:
        cmd += ["--real"] if desktop == "real" else ["--desktop", desktop]
    try:
        proc = subprocess.run(cmd + list(args), capture_output=True, text=True,
                              timeout=timeout, check=False, env={**os.environ, **(env or {})})
    except FileNotFoundError as exc:
        raise DesktopError("use-computer is not installed (ownbox install use-computer)") from exc
    if proc.returncode != 0:
        raise DesktopError(f"use-computer {' '.join(args)} failed: "
                           f"{(proc.stderr or proc.stdout).strip()[-300:]}")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return proc.stdout


@dataclass
class Desktop:
    name: str
    bus: str
    size: tuple[int, int]


def real_desktop() -> Desktop | None:
    if not _has_mutter(REAL_BUS):
        return None
    return Desktop("real", REAL_BUS, (0, 0))


def _has_mutter(bus: str) -> bool:
    proc = subprocess.run(
        ["gdbus", "call", "--session", "--dest", SC, "--object-path", "/org/gnome/Mutter/ScreenCast",
         "--method", "org.freedesktop.DBus.Properties.Get", SC, "Version"],
        env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": bus},
        capture_output=True, timeout=5, check=False)
    return proc.returncode == 0


def virtual_desktops() -> list[Desktop]:
    out = []
    for d in _uc("vd", "list") or []:
        if not d.get("alive"):
            continue
        w, _, h = str(d.get("size", "1920x1080")).partition("x")
        out.append(Desktop(d["name"], d["bus"], (int(w), int(h))))
    return out


def all_desktops() -> list[Desktop]:
    real = real_desktop()
    return ([real] if real else []) + virtual_desktops()


def find_desktop(name: str | None) -> Desktop:
    desktops = all_desktops()
    if name is None:
        if desktops and desktops[0].name == "real":
            return desktops[0]
        names = ", ".join(d.name for d in desktops) or "none running"
        raise DesktopError("the real desktop is not running (archserver boots headless); "
                           f"name a virtual desktop: {names}")
    for d in desktops:
        if d.name == name:
            return d
    names = ", ".join(d.name for d in desktops) or "none running"
    raise DesktopError(f"no desktop named {name!r} (running: {names})")


def ensure_show_desktop() -> tuple[Desktop, bool]:
    """show's own virtual desktop. Returns (desktop, started_by_us)."""
    for d in virtual_desktops():
        if d.name == SHOW_DESKTOP:
            return d, False
    # No keyring daemon: it comes up locked and puts an unlock dialog over the
    # wall. show's Chrome uses its own profile with --password-store=basic.
    _uc("vd", "start", SHOW_DESKTOP, timeout=90, env={"UC_VD_KEYRING": "0"})
    for d in virtual_desktops():
        if d.name == SHOW_DESKTOP:
            return d, True
    raise DesktopError("use-computer started the show desktop but does not list it")


def stop_show_desktop() -> None:
    try:
        _uc("vd", "stop", SHOW_DESKTOP, timeout=60)
    except DesktopError:
        pass


# ---- windows -------------------------------------------------------------------

@dataclass
class Window:
    desktop: Desktop
    app: str
    title: str
    box: tuple[int, int, int, int]   # x, y, w, h in desktop pixels
    active: bool = False


def _shot_scale(size: tuple[int, int]) -> float:
    # use-computer reports boxes in screenshot pixels: the screen scaled to fit
    # USE_COMPUTER_MAX_W x USE_COMPUTER_MAX_H (geometry.Screen.shot_scale).
    mw = int(os.environ.get("USE_COMPUTER_MAX_W", "1280"))
    mh = int(os.environ.get("USE_COMPUTER_MAX_H", "800"))
    w, h = size
    return min(1.0, mw / w, mh / h) if w and h else 1.0


def list_windows(desktop: Desktop) -> list[Window]:
    data = _uc("windows", "--positions", desktop=desktop.name)
    scale = _shot_scale(desktop.size)
    out = []
    for w in (data or {}).get("windows", []) if isinstance(data, dict) else []:
        box = w.get("box")
        if not box or not w.get("showing", True) or box[2] < 50 or box[3] < 50:
            continue
        x, y, bw, bh = (round(v / scale) for v in box)
        out.append(Window(desktop, str(w.get("app", "")), str(w.get("title", "")),
                          (x, y, bw, bh), bool(w.get("active"))))
    return out


def covered_by(win: Window) -> str:
    """Title of the active window overlapping win, if win is not on top ("" if clear)."""
    if win.active:
        return ""
    x, y, w, h = win.box
    for o in list_windows(win.desktop):
        ox, oy, ow, oh = o.box
        if o.active and ox < x + w and x < ox + ow and oy < y + h and y < oy + oh:
            return o.title or o.app
    return ""


def leave_overview(desktop: Desktop) -> None:
    """A fresh GNOME Shell starts in the Activities overview; Escape closes it."""
    try:
        _uc("key", "Escape", desktop=desktop.name, timeout=30)
    except DesktopError:
        pass


def raise_window(win: Window) -> None:
    """Bring win's app to the front. Moves focus on that desktop, hence opt-in."""
    _uc("open-app", win.app or win.title, desktop=win.desktop.name, timeout=60)


def find_window(name: str, desktop_name: str | None = None) -> Window:
    desktops = [find_desktop(desktop_name)] if desktop_name else all_desktops()
    needle = name.casefold()
    seen: list[str] = []
    for d in desktops:
        try:
            wins = list_windows(d)
        except DesktopError:
            continue
        seen += [f"{d.name}: {w.title or w.app}" for w in wins]
        exact = [w for w in wins if needle in (w.title.casefold(), w.app.casefold())]
        part = [w for w in wins if needle in w.title.casefold() or needle in w.app.casefold()]
        if exact or part:
            return (exact or part)[0]
    listing = "\n  ".join(seen) or "(no windows found)"
    raise DesktopError(f"no window matching {name!r}. Windows:\n  {listing}")


# ---- audio -----------------------------------------------------------------------

def default_monitor() -> str:
    sink = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True,
                          check=False).stdout.strip()
    return f"{sink}.monitor" if sink and not sink.startswith("@") else ""


def create_sink(name: str) -> int:
    proc = subprocess.run(
        ["pactl", "load-module", "module-null-sink", f"sink_name={name}",
         f"sink_properties=device.description={name}"],
        capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise DesktopError(f"cannot create audio sink: {proc.stderr.strip()}")
    return int(proc.stdout.strip())


def remove_sink(module_id: int) -> None:
    subprocess.run(["pactl", "unload-module", str(module_id)], capture_output=True, check=False)


def pulse_server() -> str:
    return f"unix:/run/user/{os.getuid()}/pulse/native"


# ---- browser on the show desktop ------------------------------------------------

def chrome_binary() -> str:
    import shutil
    for b in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        p = shutil.which(b)
        if p:
            return p
    raise DesktopError("no Chrome/Chromium installed for `show url`")


def launch_browser(desktop: Desktop, url: str, sink: str, profile: Path,
                   log: Path) -> subprocess.Popen[bytes]:
    vd = next(d for d in _uc("vd", "list") if d["name"] == desktop.name)
    env_file = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / \
        "use-computer" / "desktops" / f"{desktop.name}.json"
    info = json.loads(env_file.read_text()) if env_file.exists() else {}
    env = {**os.environ,
           "DBUS_SESSION_BUS_ADDRESS": vd["bus"],
           "XDG_RUNTIME_DIR": info.get("runtime", os.environ.get("XDG_RUNTIME_DIR", "")),
           "WAYLAND_DISPLAY": info.get("wayland", ""),
           "XDG_SESSION_TYPE": "wayland",
           # The virtual desktop's runtime dir has no pulse socket; point at the
           # real one, and at show's private sink so only the page is captured.
           "PULSE_SERVER": pulse_server(), "PULSE_SINK": sink}
    env.pop("DISPLAY", None)
    profile.mkdir(parents=True, exist_ok=True)
    args = [chrome_binary(), "--ozone-platform=wayland", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check", "--password-store=basic", "--disable-session-crashed-bubble",
            "--autoplay-policy=no-user-gesture-required", "--kiosk", "--start-fullscreen",
            f"--window-size={desktop.size[0] or 1920},{desktop.size[1] or 1080}", url]
    with open(log, "ab") as lf:
        return subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=lf, stderr=lf)


# ---- capture -----------------------------------------------------------------------

class ScreenCast:
    """A Mutter ScreenCast session on one desktop's bus, yielding a PipeWire node."""

    def __init__(self, desktop: Desktop) -> None:
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gio, GLib
        self.Gio, self.GLib = Gio, GLib
        self.desktop = desktop
        self.bus = Gio.DBusConnection.new_for_address_sync(
            desktop.bus,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        self.ctx = GLib.MainContext.default()
        self.session = ""
        self.node_id: int | None = None
        self.virtual = False
        self.closed = False

    def _call(self, path: str, iface: str, method: str, args: Any = None) -> tuple[Any, ...]:
        try:
            ret = self.bus.call_sync(SC, path, iface, method, args, None,
                                     self.Gio.DBusCallFlags.NONE, 5000, None)
        except self.GLib.Error as exc:
            raise DesktopError(f"{iface}.{method}: {exc.message}") from exc
        return tuple(ret.unpack()) if ret is not None else ()

    def pump(self, seconds: float = 0.0) -> None:
        end = time.monotonic() + seconds
        while True:
            while self.ctx.iteration(False):
                pass
            if time.monotonic() >= end:
                return
            time.sleep(0.01)

    def start(self, cursor: bool = True) -> int:
        GLib = self.GLib
        self.session = self._call("/org/gnome/Mutter/ScreenCast", SC, "CreateSession",
                                  GLib.Variant("(a{sv})", ({},)))[0]
        opts = {"cursor-mode": GLib.Variant("u", 1 if cursor else 0)}
        try:
            stream = self._call(self.session, SC + ".Session", "RecordMonitor",
                                GLib.Variant("(sa{sv})", ("", opts)))[0]
        except DesktopError as exc:
            if "Unknown monitor" not in str(exc):
                raise
            self.virtual = True
            stream = self._call(self.session, SC + ".Session", "RecordVirtual",
                                GLib.Variant("(a{sv})", (opts,)))[0]

        def on_added(_c, _s, _p, _i, _sig, params):  # type: ignore[no-untyped-def]
            self.node_id = int(params.unpack()[0])

        def on_closed(*_a):  # type: ignore[no-untyped-def]
            self.closed = True

        self.bus.signal_subscribe(None, SC + ".Stream", "PipeWireStreamAdded", stream, None,
                                  self.Gio.DBusSignalFlags.NONE, on_added)
        self.bus.signal_subscribe(None, SC + ".Session", "Closed", self.session, None,
                                  self.Gio.DBusSignalFlags.NONE, on_closed)
        self._call(self.session, SC + ".Session", "Start")
        end = time.monotonic() + 5
        while self.node_id is None and time.monotonic() < end:
            self.pump(0.05)
        if self.node_id is None:
            raise DesktopError(f"no PipeWire stream from desktop {self.desktop.name!r}")
        return self.node_id

    def stop(self) -> None:
        if self.session and not self.closed:
            try:
                self._call(self.session, SC + ".Session", "Stop")
            except DesktopError:
                pass
        self.closed = True


def pipeline_description(node_id: int, fd: int, *, virtual: bool, size: tuple[int, int],
                         crop: tuple[int, int, int, int] | None, audio_device: str,
                         fps: int = FPS) -> str:
    """GStreamer: PipeWire frames -> openh264 (+ AAC from a pulse monitor) -> MPEG-TS on fd.

    openh264enc rather than x264enc: gstreamer here has no x264 plugin.
    """
    caps = (f",width={size[0] or 1920},height={size[1] or 1080}" if virtual else "")
    fit = f"videoscale ! video/x-raw,width={OUT_W},height={OUT_H} ! "
    if crop is not None:
        x, y, w, h = crop
        sw, sh = size if size[0] else (1920, 1080)
        x, y = max(0, x), max(0, y)
        w, h = min(w, sw - x), min(h, sh - y)
        # Letterbox by hand: videoscale add-borders stretched a 732x528 window to
        # 16:9 on the wall (2026-12-05), PipeWire caps carry no usable PAR.
        scale = min(OUT_W / w, OUT_H / h)
        fw, fh = (round(w * scale) // 2 * 2), (round(h * scale) // 2 * 2)
        px, py = (OUT_W - fw) // 2, (OUT_H - fh) // 2
        fit = (f"videocrop left={x} top={y} right={sw - x - w} bottom={sh - y - h} ! "
               f"videoscale ! video/x-raw,width={fw},height={fh} ! "
               f"videobox left={-px} right={-(OUT_W - fw - px)} top={-py} "
               f"bottom={-(OUT_H - fh - py)} fill=black ! ")
    video = (f"pipewiresrc path={node_id} always-copy=true do-timestamp=true keepalive-time=100 ! "
             f"video/x-raw{caps} ! videorate ! video/x-raw,framerate={fps}/1 ! videoconvert ! "
             f"{fit}videoconvert ! "
             f"video/x-raw,format=I420,width={OUT_W},height={OUT_H},pixel-aspect-ratio=1/1 ! "
             f"openh264enc complexity=low gop-size={fps} bitrate={4000000 * fps // 25} "
             "rate-control=bitrate ! "
             "h264parse config-interval=-1 ! queue max-size-time=2000000000 ! mux. ")
    if audio_device:
        audio = (f"pulsesrc device={audio_device} do-timestamp=true provide-clock=false ! "
                 "audioconvert ! audioresample ! audio/x-raw,rate=48000,channels=2 ! "
                 "fdkaacenc bitrate=160000 ! aacparse ! queue max-size-time=2000000000 ! mux. ")
    else:
        audio = ("audiotestsrc wave=silence is-live=true ! audioconvert ! "
                 "audio/x-raw,rate=48000,channels=2 ! fdkaacenc bitrate=64000 ! aacparse ! "
                 "queue ! mux. ")
    return video + audio + f"mpegtsmux name=mux alignment=7 ! fdsink fd={fd} sync=false"
