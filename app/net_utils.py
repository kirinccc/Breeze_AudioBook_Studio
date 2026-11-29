"""Network helpers for exposing the local service to Android devices."""

from __future__ import annotations

import ipaddress
import socket

_SKIP_PREFIXES = ("127.", "169.254.", "198.18.")


def _usable_ipv4(value: str) -> str | None:
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return None
    if address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast:
        return None
    text = str(address)
    if text.startswith(_SKIP_PREFIXES):
        return None
    return text


def _is_private(value: str) -> bool:
    try:
        return ipaddress.IPv4Address(value).is_private
    except ipaddress.AddressValueError:
        return False


def detect_lan_ips() -> list[str]:
    """Return candidate LAN IPv4 addresses, private ranges first.

    Loopback, link-local, and Clash TUN (``198.18.*``) addresses are skipped.
    The function never raises: an empty list simply means auto-detection failed.
    """
    candidates: set[str] = set()

    try:
        _, _, addresses = socket.gethostbyname_ex(socket.gethostname())
        candidates.update(addresses)
    except OSError:
        pass

    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        candidates.update(info[4][0] for info in infos)
    except OSError:
        pass

    # UDP connect trick: no packets are sent, but the kernel picks the
    # outbound interface address, which is usually the LAN address.
    for probe in ("8.8.8.8", "1.1.1.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.2)
            sock.connect((probe, 80))
            candidates.add(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            sock.close()

    usable = {ip for ip in (_usable_ipv4(item) for item in candidates) if ip}
    return sorted(usable, key=lambda ip: (not _is_private(ip), ip))


__all__ = ["detect_lan_ips"]
