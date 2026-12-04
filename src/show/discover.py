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


def ssdp(timeout: float = 3.0) -> list[Target]:
    """UPnP devices that also answer AirPlay on :7000.

    The HY350 never advertises AirPlay over mDNS, but its DLNA side answers SSDP,
    which is how it was first found.
    """
    import re
    import urllib.request
    msg = (b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           b"MX: 2\r\nST: ssdp:all\r\n\r\n")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.5)
    hosts: dict[str, str] = {}
    try:
        s.sendto(msg, ("239.255.255.250", 1900))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                data, addr = s.recvfrom(65536)
            except TimeoutError:
                continue
            m = re.search(rb"(?im)^location:\s*(\S+)", data)
            hosts.setdefault(addr[0], m.group(1).decode() if m else "")
    except OSError:
        return []
    finally:
        s.close()
    out = []
    for host, loc in hosts.items():
        info = airplay.probe(host)
        if info is None:
            continue
        name = host
        try:
            with urllib.request.urlopen(loc, timeout=2) as r:
                m2 = re.search(rb"<friendlyName>([^<]+)", r.read(65536))
                if m2:
                    name = m2.group(1).decode(errors="ignore").strip()
        except (OSError, ValueError):
            pass
        out.append(Target(name, host, airplay.DEFAULT_PORT, str(info.get("model", "")), "ssdp"))
    return out


def scan(timeout: float = 3.0) -> list[Target]:
    found = {t.host: t for t in ssdp(timeout)}
    for t in mdns(timeout):
        found[t.host] = t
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
    live = scan(timeout)
    if live:
        remember(live)
    for t in live:
        if matches(t):
            return t
    from . import ShowError
    for t in cached():
        if matches(t) and _refuses(t.host, t.port):
            raise ShowError(f"{t.name} ({t.host}) is on, but nothing listens on AirPlay port "
                            f"{t.port}: its receiver is not running. On the HY350, open the cast "
                            "app's AirPlay screen; if it is already open, switch tabs and back "
                            "or power-cycle the projector")
    what = f"named {spec!r} " if spec else ""
    raise ShowError(f"no AirPlay receiver {what}found (is the projector on?); "
                    "pass --target IP if mDNS cannot see it")


def _refuses(host: str, port: int) -> bool:
    """True when the host is up but actively refuses the port (RST, not silence)."""
    try:
        socket.create_connection((host, port), timeout=1.5).close()
        return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def local_ip_for(host: str) -> str:
    """The address of this machine on the route to host, for URLs the receiver fetches."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return str(s.getsockname()[0])
    finally:
        s.close()
