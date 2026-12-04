"""A stand-in AirPlay receiver for testing show without the projector.

Behaves like the HY350 where it matters: /play fetches the URL and plays it in real
time (ffmpeg -re), playback stops when the sender's connection closes, /photo
stores the picture. What it "shows" is written to OUTDIR/wall.png once a second,
so a test (or a person) can look at the wall.

    python tests/fake_receiver.py PORT OUTDIR
"""

from __future__ import annotations

import http.server
import plistlib
import re
import subprocess
import sys
import threading
import time
from pathlib import Path


class Player:
    def __init__(self, outdir: Path) -> None:
        self.outdir = outdir
        self.proc: subprocess.Popen[str] | None = None
        self.position = 0.0
        self.duration = 0.0
        self.url = ""
        self.lock = threading.Lock()

    def play(self, url: str, start: float) -> None:
        self.stop()
        self.url, self.position = url, start
        dur = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", url], capture_output=True, text=True,
                             timeout=60, check=False).stdout.strip()
        try:
            self.duration = float(dur)
        except ValueError:
            self.duration = 0.0
        self.proc = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-re", "-ss", str(start), "-i", url,
             "-map", "0:v:0", "-vf", "fps=1", "-update", "1", "-y", str(self.outdir / "wall.png"),
             "-map", "0:a:0?", "-y", str(self.outdir / "audio.wav"),
             "-progress", "pipe:1", "-nostats"],
            stdout=subprocess.PIPE, stderr=open(self.outdir / "player.log", "a"), text=True)  # noqa: SIM115
        threading.Thread(target=self._progress, args=(self.proc,), daemon=True).start()
        with open(self.outdir / "events.log", "a") as f:
            f.write(f"{time.time():.1f} play {url}\n")

    def _progress(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            m = re.match(r"out_time_us=(\d+)", line)
            if m:
                self.position = int(m.group(1)) / 1e6

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait()
            with open(self.outdir / "events.log", "a") as f:
                f.write(f"{time.time():.1f} stop\n")
        self.proc = None

    def info(self) -> dict[str, object]:
        if self.proc is None:
            return {}
        playing = self.proc.poll() is None
        return {"duration": self.duration, "position": self.position,
                "rate": 1.0 if playing else 0.0, "readyToPlay": playing}


def main() -> None:
    port, outdir = int(sys.argv[1]), Path(sys.argv[2])
    outdir.mkdir(parents=True, exist_ok=True)
    player = Player(outdir)

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *a: object) -> None:
            pass

        def _reply(self, code: int = 200, body: bytes = b"", ctype: str = "") -> None:
            self.send_response(code)
            if ctype:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def do_GET(self) -> None:
            if self.path == "/server-info":
                self._reply(200, plistlib.dumps({"model": "FakeTV1,1", "features": 0x7}),
                            "text/x-apple-plist+xml")
            elif self.path == "/playback-info":
                self._reply(200, plistlib.dumps(player.info()), "text/x-apple-plist+xml")
            else:
                self._reply(404)

        def do_POST(self) -> None:
            body = self._body().decode()
            if self.path == "/play":
                fields = dict(ln.split(": ", 1) for ln in body.splitlines() if ": " in ln)
                player.play(fields["Content-Location"], float(fields.get("Start-Position", 0)))
                self._reply(200)
            elif self.path == "/stop":
                player.stop()
                self._reply(200)
            else:
                self._reply(404)

        def do_PUT(self) -> None:
            if self.path == "/photo":
                (outdir / "wall.jpg").write_bytes(self._body())
                with open(outdir / "events.log", "a") as f:
                    f.write(f"{time.time():.1f} photo\n")
                self._reply(200)
            else:
                self._reply(404)

        def finish(self) -> None:
            super().finish()
            # Like the HY350: the sender hanging up ends playback.
            player.stop()

    http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


if __name__ == "__main__":
    main()
