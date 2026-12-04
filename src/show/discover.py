"""Find AirPlay receivers: the cached last target first, then mDNS.

DHCP can move the projector, so the address is never hardcoded. avahi-daemon is
not running on archserver, so mDNS is spoken directly (python-zeroconf).
"""

from __future__ import annotations

import ipaddress
import os
import socket
import time
from dataclasses import asdict, dataclass

from . import airplay
from .state import read_json, state_dir, write_json


@dataclass
class Target:
    name: str
    host: str
    port: int = airplay.DEFAULT_PORT
    model: str = ""
    source: str = ""


def _cache_path():  # type: ignore[no-untyped-def]
    return state_dir() / "targets.json"


def cached() -> list[Target]:
    data = read_json(_cache_path()) or {}
    out = []
    for t in data.get("targets", []):
        try:
            out.append(Target(**{**t, "source": "cache"}))
        except TypeError:
            continue
    return out


def remember(targets: list[Target]) -> None:
    known = {t.name or t.host: t for t in cached()}
    for t in targets:
        known[t.name or t.host] = t
    write_json(_cache_path(), {"targets": [asdict(t) for t in known.values()],
                               "updated": time.time()})


def mdns(timeout: float = 3.0) -> list[Target]:
    try:
        from zeroconf import ServiceBrowser, ServiceStateChange, Zeroconf
    except ImportError:
        return []
    found: dict[str, Target] = {}
    zc = Zeroconf()

    def on_change(zeroconf, service_type, name, state_change):  # type: ignore[no-untyped-def]
        if state_change is not ServiceStateChange.Added:
            return
        info = zeroconf.get_service_info(service_type, name, 2000)
        if info is None:
            return
        addrs = [a for a in info.parsed_addresses() if ":" not in a]
        if not addrs:
            return
        props = {k.decode(errors="ignore"): (v or b"").decode(errors="ignore")
                 for k, v in (info.properties or {}).items()}
        short = name.removesuffix("." + service_type)
        found[short] = Target(short, addrs[0], info.port or airplay.DEFAULT_PORT,
                              props.get("model", ""), "mdns")

    try:
        ServiceBrowser(zc, "_airplay._tcp.local.", handlers=[on_change])
        time.sleep(timeout)
    finally:
        zc.close()
    return sorted(found.values(), key=lambda t: t.name)


def _is_address(spec: str) -> bool:
    try:
        ipaddress.ip_address(spec.split(":")[0])
        return True
    except ValueError:
        return False


def _from_address(spec: str) -> Target:
    host, _, port = spec.partition(":")
    return Target(host, host, int(port) if port else airplay.DEFAULT_PORT, "", "explicit")


def resolve(spec: str | None = None, timeout: float = 3.0) -> Target:
    """Pick a receiver. spec: an IP[:port], a hostname, a (part of a) name, or None."""
    spec = spec or os.environ.get("SHOW_TARGET") or None
    if spec and _is_address(spec):
        return _from_address(spec)
    if spec:
        try:
            return _from_address(socket.gethostbyname(spec))
        except (OSError, ValueError):
            pass  # not a hostname: treat it as a receiver name

    def matches(t: Target) -> bool:
        return spec is None or spec.casefold() in t.name.casefold()

    for t in cached():
        if matches(t) and airplay.probe(t.host, t.port) is not None:
            return t
    live = mdns(timeout)
    if live:
        remember(live)
    for t in live:
        if matches(t):
            return t
    from . import ShowError
    what = f"named {spec!r} " if spec else ""
    raise ShowError(f"no AirPlay receiver {what}found (is the projector on?); "
                    "pass --target IP if mDNS cannot see it")


def local_ip_for(host: str) -> str:
    """The address of this machine on the route to host, for URLs the receiver fetches."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return str(s.getsockname()[0])
    finally:
        s.close()
