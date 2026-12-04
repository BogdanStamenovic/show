"""Classic AirPlay (v1) client: /play, /photo, /stop, /playback-info.

The HY350 projector (an Android box posing as an AppleTV3,1) ends playback about a
second after the sender's TCP connection closes, so one AirPlay object owns one
connection for the whole cast and every request goes over it.
"""

from __future__ import annotations

import plistlib
import socket
import uuid
from typing import Any

DEFAULT_PORT = 7000


class AirPlayError(Exception):
    pass


class AirPlay:
    def __init__(self, host: str, port: int = DEFAULT_PORT, timeout: float = 10.0) -> None:
        self.host = host
        self.port = port
        self.session_id = str(uuid.uuid4())
        try:
            self.sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as exc:
            raise AirPlayError(f"cannot connect to {host}:{port}: {exc}") from exc
        self._buf = b""

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def _recv_until(self, marker: bytes) -> bytes:
        while marker not in self._buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise AirPlayError("receiver closed the connection")
            self._buf += chunk
        head, _, self._buf = self._buf.partition(marker)
        return head

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise AirPlayError("receiver closed the connection")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def request(self, method: str, path: str, body: bytes = b"",
                headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        hdrs = {
            "Host": f"{self.host}:{self.port}",
            "User-Agent": "MediaControl/1.0",
            "X-Apple-Session-ID": self.session_id,
            "Content-Length": str(len(body)),
            **(headers or {}),
        }
        raw = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
        try:
            self.sock.sendall(raw.encode() + b"\r\n" + body)
            head = self._recv_until(b"\r\n\r\n").decode("latin-1")
        except OSError as exc:
            raise AirPlayError(f"{method} {path}: {exc}") from exc
        lines = head.split("\r\n")
        try:
            status = int(lines[0].split()[1])
        except (IndexError, ValueError) as exc:
            raise AirPlayError(f"bad response to {method} {path}: {lines[0]!r}") from exc
        rh = {}
        for ln in lines[1:]:
            k, _, v = ln.partition(":")
            rh[k.strip().lower()] = v.strip()
        n = int(rh.get("content-length", "0") or 0)
        data = self._recv_exact(n) if n else b""
        return status, rh, data

    def _ok(self, status: int, what: str) -> None:
        if status >= 300:
            raise AirPlayError(f"{what} refused by the receiver (HTTP {status})")

    def server_info(self) -> dict[str, Any]:
        status, _, body = self.request("GET", "/server-info")
        self._ok(status, "server-info")
        return _plist(body)

    def play(self, url: str, start: float = 0.0) -> None:
        body = f"Content-Location: {url}\nStart-Position: {start}\n".encode()
        status, _, _ = self.request("POST", "/play", body, {"Content-Type": "text/parameters"})
        self._ok(status, "play")

    def photo(self, jpeg: bytes) -> None:
        status, _, _ = self.request("PUT", "/photo", jpeg, {
            "Content-Type": "image/jpeg",
            "X-Apple-AssetKey": str(uuid.uuid4()),
            "X-Apple-Transition": "Dissolve",
        })
        self._ok(status, "photo")

    def playback_info(self) -> dict[str, Any]:
        status, _, body = self.request("GET", "/playback-info")
        self._ok(status, "playback-info")
        return _plist(body)

    def stop(self) -> None:
        self.request("POST", "/stop")


def _plist(body: bytes) -> dict[str, Any]:
    if not body.strip():
        return {}
    try:
        value = plistlib.loads(body)
    except Exception:  # noqa: BLE001 -- receivers emit sloppy plists; a missing field is not an error
        return {}
    return value if isinstance(value, dict) else {}


def probe(host: str, port: int = DEFAULT_PORT, timeout: float = 1.5) -> dict[str, Any] | None:
    """server-info of a receiver, or None if nothing AirPlay answers there."""
    try:
        ap = AirPlay(host, port, timeout)
    except AirPlayError:
        return None
    try:
        return ap.server_info()
    except (AirPlayError, OSError):
        return None
    finally:
        ap.close()
