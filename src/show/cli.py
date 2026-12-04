"""Command-line interface for show.

stdout carries only real output (status, targets); progress, warnings and
errors go to stderr.
Exit codes: 0 success, 1 the cast or command failed, 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from typing import Any, NoReturn

from . import ShowError, __version__


class _UsageError(Exception):
    pass


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _UsageError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="show",
        description="Put a picture, a video, a YouTube link, a window, a screen or a web page "
                    "on the projector (an AirPlay receiver).")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="print detailed progress")
    parser.add_argument("-q", "--quiet", action="store_true", help="suppress non-error output")
    parser.add_argument("-t", "--target", metavar="IP|NAME",
                        help="receiver to use (default: $SHOW_TARGET, the last one seen, mDNS)")
    # The same flags are accepted after the subcommand too (`show video X -q`);
    # SUPPRESS keeps a value given before the subcommand from being reset.
    common = _ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("-t", "--target", metavar="IP|NAME", default=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="cmd", metavar="COMMAND", parser_class=_ArgumentParser)
    _add = sub.add_parser

    def add_parser(name: str, **kw: object) -> argparse.ArgumentParser:
        return _add(name, parents=[common], **kw)  # type: ignore[arg-type]

    sub.add_parser = add_parser  # type: ignore[method-assign]

    def cast(name: str, help_: str, arg: str | None, arg_help: str = "") -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, description=help_)
        if arg:
            p.add_argument("what", metavar=arg, help=arg_help)
        return p

    p = cast("image", "show a picture (a file or a URL)", "PATH|URL")
    p.add_argument("--as-video", action="store_true",
                   help="send it as a still video instead of an AirPlay photo")
    p = cast("video", "play a video file or URL (transcoded if the projector can't take it)",
             "PATH|URL")
    p.add_argument("--start", type=float, default=0.0, metavar="SECONDS", help="start offset")
    p = cast("youtube", "play a YouTube link (anything yt-dlp understands)", "LINK")
    p.add_argument("--start", type=float, default=0.0, metavar="SECONDS", help="start offset")
    p = cast("window", "show one window, found by title or app name", "NAME")
    p.add_argument("--desktop", help="only look on this desktop (real or a virtual one)")
    p.add_argument("--raise", dest="raise_window", action="store_true",
                   help="bring the window to the front first (moves focus on that desktop)")
    p = cast("screen", "show a whole desktop live", None)
    p.add_argument("desktop", nargs="?", metavar="DESKTOP",
                   help="'real' or a use-computer virtual desktop (default: real)")
    p = cast("url", "open a web page on show's own virtual desktop and show it", "URL")
    for name in ("window", "screen", "url"):
        sp = sub.choices[name]
        sp.add_argument("--audio", default="auto", metavar="SOURCE",
                        help="auto (default), none, or a PulseAudio source name")
        sp.add_argument("--no-cursor", action="store_true", help="hide the mouse pointer")
        sp.add_argument("--fps", type=int, default=50, choices=(25, 50),
                        help="capture frame rate (default 50; the HY350 panel runs at 50 Hz, so 30/60 stutter)")

    sub.add_parser("stop", help="take whatever is showing off the wall")
    st = sub.add_parser("status", help="what is on the wall")
    st.add_argument("--json", action="store_true", help="machine-readable output")
    tg = sub.add_parser("targets", help="list AirPlay receivers on the network")
    tg.add_argument("--json", action="store_true", help="machine-readable output")
    tg.add_argument("--timeout", type=float, default=3.0, help="mDNS listen time (s)")
    sub.add_parser("desktops", help="list desktops that screen/window can show")
    run = sub.add_parser("_session")  # internal: the detached cast runner
    run.add_argument("specfile")
    return parser


def _fmt_time(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 \
        else f"{sec // 60}:{sec % 60:02d}"


def _status_text(s: dict[str, Any]) -> str:
    spec = s.get("spec", {})
    tgt = s.get("target", {})
    lines = [f"{s.get('phase', '?')}: {spec.get('mode', '?')} {s.get('title') or spec.get('what', '')}".rstrip()]
    if tgt:
        lines.append(f"  on      {tgt.get('name')} ({tgt.get('host')})")
    if s.get("duration"):
        lines.append(f"  at      {_fmt_time(s.get('position', 0))} / {_fmt_time(s['duration'])}")
    elif s.get("phase") == "playing":
        lines.append(f"  for     {_fmt_time(time.time() - s.get('started', time.time()))}")
    if s.get("detail"):
        lines.append(f"  detail  {s['detail']}")
    lines.append(f"  runner  pid {s.get('pid')} ({'alive' if s.get('alive') else 'gone'}), "
                 f"log {s.get('log')}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        print(f"show: error: {exc}", file=sys.stderr)
        return 2
    if args.cmd is None:
        parser.print_help(sys.stderr)
        return 2

    def log(message: str) -> None:
        if not args.quiet:
            print(message, file=sys.stderr)

    from . import cast, desktop, discover, media

    try:
        if args.cmd == "_session":
            return cast.run_session(args.specfile)
        if args.cmd == "stop":
            log("stopped" if cast.stop(log, args.target) else "nothing was showing")
            return 0
        if args.cmd == "status":
            s = cast.current()
            if args.json:
                print(json.dumps(s or {"phase": "idle"}, indent=2))
            else:
                print(_status_text(s) if s else "idle: nothing has been shown yet")
            return 0
        if args.cmd == "targets":
            found = discover.scan(args.timeout)
            if found:
                discover.remember(found)
            known = {t.host for t in found}
            rows = found + [t for t in discover.cached() if t.host not in known]
            if args.json:
                from dataclasses import asdict
                print(json.dumps([asdict(t) for t in rows], indent=2))
            else:
                from .airplay import probe
                for t in rows:
                    state = t.source
                    if t.source == "cache":
                        up = probe(t.host, t.port) is not None
                        state = "last seen, " + ("answering" if up else "NOT answering")
                    print(f"{t.name}\t{t.host}:{t.port}\t{t.model}\t{state}")
                if not rows:
                    log("no AirPlay receivers found")
            return 0 if rows else 1
        if args.cmd == "desktops":
            for d in desktop.all_desktops():
                print(f"{d.name}\t{'x'.join(map(str, d.size)) if d.size[0] else '-'}")
            return 0

        spec = cast.Spec(mode=args.cmd, what=getattr(args, "what", "") or "",
                         target=args.target, desktop=getattr(args, "desktop", None),
                         audio=getattr(args, "audio", "auto"),
                         as_video=getattr(args, "as_video", False),
                         start=getattr(args, "start", 0.0),
                         cursor=not getattr(args, "no_cursor", False),
                         raise_window=getattr(args, "raise_window", False),
                         fps=getattr(args, "fps", 50))
        s = cast.start(spec, log if args.verbose else (lambda _m: None))
        tgt = s.get("target", {})
        log(f"showing {s.get('title') or spec.what or spec.mode} on {tgt.get('name')} "
            f"({tgt.get('host')}); `show stop` to take it down")
        return 0
    except (ShowError, media.MediaError, desktop.DesktopError) as exc:
        print(f"show: error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 2
