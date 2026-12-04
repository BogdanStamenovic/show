from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from show.airplay import AirPlay, probe
from show.serve import MediaServer

HERE = Path(__file__).parent


def _get(url: str, rng: str = "") -> tuple[int, bytes, dict[str, str]]:
    req = urllib.request.Request(url, headers={"Range": rng} if rng else {})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, r.read(), dict(r.headers)


def test_range_requests(tmp_path: Path) -> None:
    (tmp_path / "f.bin").write_bytes(bytes(range(256)) * 4)
    srv = MediaServer(tmp_path, bind="127.0.0.1")
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.port}"
        status, body, hdr = _get(f"{base}/f.bin")
        assert status == 200 and len(body) == 1024 and hdr["Accept-Ranges"] == "bytes"
        status, body, hdr = _get(f"{base}/f.bin", "bytes=10-19")
        assert status == 206 and body == bytes(range(10, 20))
        assert hdr["Content-Range"] == "bytes 10-19/1024"
        status, body, _ = _get(f"{base}/f.bin", "bytes=-4")
        assert body == bytes(range(252, 256))
    finally:
        srv.close()


def test_rejects_path_escape(tmp_path: Path) -> None:
    srv = MediaServer(tmp_path, bind="127.0.0.1")
    srv.start()
    try:
        with pytest.raises(urllib.error.HTTPError):
            _get(f"http://127.0.0.1:{srv.port}/../../etc/passwd")
    finally:
        srv.close()


def test_waits_for_segment_while_producer_runs(tmp_path: Path) -> None:
    srv = MediaServer(tmp_path, bind="127.0.0.1")
    srv.producer_alive = lambda: True
    srv.start()

    def write_later() -> None:
        time.sleep(0.8)
        (tmp_path / "seg00003.ts").write_bytes(b"x" * 188)

    threading.Thread(target=write_later).start()
    try:
        t0 = time.monotonic()
        status, body, _ = _get(f"http://127.0.0.1:{srv.port}/seg00003.ts")
        assert status == 200 and len(body) == 188 and time.monotonic() - t0 >= 0.7
    finally:
        srv.close()


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return int(port)


@pytest.fixture
def receiver(tmp_path: Path) -> Iterator[tuple[int, Path]]:
    port = _free_port()
    wall = tmp_path / "wall"
    proc = subprocess.Popen([sys.executable, str(HERE / "fake_receiver.py"), str(port), str(wall)])
    for _ in range(50):
        if probe("127.0.0.1", port, 0.2) is not None:
            break
        time.sleep(0.1)
    yield port, wall
    proc.terminate()
    proc.wait()


def test_airplay_photo_and_info(receiver: tuple[int, Path]) -> None:
    port, wall = receiver
    ap = AirPlay("127.0.0.1", port)
    try:
        assert ap.server_info()["model"] == "FakeTV1,1"
        ap.photo(b"\xff\xd8fakejpeg")
        assert (wall / "wall.jpg").read_bytes() == b"\xff\xd8fakejpeg"
        assert ap.playback_info() == {}
        ap.stop()
    finally:
        ap.close()


def test_probe_nothing_listening() -> None:
    assert probe("127.0.0.1", _free_port(), 0.5) is None
