from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from show.airplay import probe
from show.cli import main

HERE = Path(__file__).parent


@pytest.fixture(autouse=True)
def isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--version"])
    assert "show" in capsys.readouterr().out


def test_no_command_is_usage_error() -> None:
    assert main([]) == 2


def test_bad_command_is_usage_error() -> None:
    assert main(["projectorize"]) == 2


def test_status_idle(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"phase": "idle"}


def test_stop_when_idle() -> None:
    assert main(["stop"]) == 0


def test_missing_file_fails(receiver: int) -> None:
    assert main(["-t", f"127.0.0.1:{receiver}", "video", "/nonexistent.mp4"]) == 1


@pytest.fixture
def receiver(tmp_path: Path) -> Iterator[int]:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    proc = subprocess.Popen([sys.executable, str(HERE / "fake_receiver.py"), str(port),
                             str(tmp_path / "wall")])
    for _ in range(50):
        if probe("127.0.0.1", port, 0.2) is not None:
            break
        time.sleep(0.1)
    yield port
    main(["stop"])
    proc.terminate()
    proc.wait()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_video_end_to_end(tmp_path: Path, receiver: int, capsys: pytest.CaptureFixture[str]) -> None:
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=3",
                    "-f", "lavfi", "-i", "sine=d=3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(clip)], check=True)
    assert main(["-t", f"127.0.0.1:{receiver}", "video", str(clip)]) == 0
    capsys.readouterr()
    main(["status", "--json"])
    s = json.loads(capsys.readouterr().out)
    assert s["phase"] == "playing" and s["alive"]
    for _ in range(80):
        main(["status", "--json"])
        s = json.loads(capsys.readouterr().out)
        if s["phase"] != "playing":
            break
        time.sleep(0.1)
    assert s["phase"] == "ended", s
    assert (tmp_path / "wall" / "wall.png").exists()
