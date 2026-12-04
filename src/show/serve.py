"""The HTTP server the receiver pulls media from.

Two things the projector insists on that a plain http.server lacks:
- Range requests (it seeks with them and refuses files served without them).
- For a transcode in progress, a segment the player asks for may not exist yet.
  The handler waits for it instead of returning 404, which would end playback.
"""

from __future__ import annotations

import http.server
import mimetypes
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path

mimetypes.add_type("application/vnd.apple.mpegurl", ".m3u8")
mimetypes.add_type("video/mp2t", ".ts")

SEGMENT_WAIT = 120.0


class MediaServer:
    def __init__(self, root: Path, bind: str = "0.0.0.0") -> None:
        self.root = root
        self.files: dict[str, Path] = {}
        self.producer_alive: Callable[[], bool] = lambda: False
        self.last_request = 0.0
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: object) -> None:
                if os.environ.get("SHOW_HTTP_LOG"):
                    super().log_message(fmt, *args)

            def do_HEAD(self) -> None:
                self._serve(head=True)

            def do_GET(self) -> None:
                self._serve(head=False)

            def _serve(self, head: bool) -> None:
                server.last_request = time.time()
                name = self.path.split("?", 1)[0].lstrip("/")
                path = server.resolve(name)
                if path is None:
                    self.send_error(404)
                    return
                try:
                    f = open(path, "rb")  # noqa: SIM115 -- closed by the with below
                except OSError:
                    self.send_error(404)
                    return
                with f:
                    size = os.fstat(f.fileno()).st_size
                    start, end = 0, size - 1
                    m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
                    partial = bool(m and (m.group(1) or m.group(2)))
                    if m and partial:
                        if m.group(1):
                            start = int(m.group(1))
                            end = int(m.group(2)) if m.group(2) else size - 1
                        else:
                            start = max(0, size - int(m.group(2)))
                        end = min(end, size - 1)
                        if start > end:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                    self.send_response(206 if partial else 200)
                    if partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(end - start + 1))
                    if path.suffix == ".m3u8":
                        self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    if head:
                        return
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        chunk = f.read(min(262144, left))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            return
                        left -= len(chunk)

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):  # type: ignore[no-untyped-def]
                # Players drop connections mid-segment all the time (seeks, stop).
                import sys as _sys
                if not isinstance(_sys.exc_info()[1], (ConnectionError, TimeoutError)):
                    super().handle_error(request, client_address)

        self.httpd = Server((bind, 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def add(self, name: str, path: Path) -> None:
        self.files[name] = path

    def resolve(self, name: str) -> Path | None:
        if name in self.files:
            return self.files[name]
        if not name or "/" in name or name.startswith("."):
            return None
        path = self.root / name
        if path.is_file():
            return path
        if path.suffix != ".ts":
            return None
        # A segment not written yet: ffmpeg writes .tmp and renames, so existence
        # means complete. Wait while the producer is still running.
        end = time.monotonic() + SEGMENT_WAIT
        while time.monotonic() < end:
            if path.is_file():
                return path
            if not self.producer_alive():
                return path if path.is_file() else None
            time.sleep(0.2)
        return None
