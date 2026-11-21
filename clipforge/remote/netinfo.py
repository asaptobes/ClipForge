"""Which addresses this PC can be reached on (for the phone's link)."""

from __future__ import annotations

import ipaddress
import socket

_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")        # Tailscale / CGNAT range


def _all_ipv4() -> list[str]:
    found: list[str] = []
    try:
        from PySide6.QtNetwork import QAbstractSocket, QNetworkInterface
        for iface in QNetworkInterface.allInterfaces():
            flags = iface.flags()
            if not (flags & QNetworkInterface.InterfaceFlag.IsUp
                    and flags & QNetworkInterface.InterfaceFlag.IsRunning) \
                    or flags & QNetworkInterface.InterfaceFlag.IsLoopBack:
                continue
            for entry in iface.addressEntries():
                addr = entry.ip()
                if addr.protocol() == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol:
                    found.append(addr.toString())
    except Exception:  # noqa: BLE001 - fall back to the resolver
        try:
            found = [info[4][0] for info in socket.getaddrinfo(
                socket.gethostname(), None, socket.AF_INET)]
        except OSError:
            found = []
    return found


def local_addresses() -> tuple[list[str], list[str]]:
    """``(lan, tailscale)`` IPv4 addresses of this PC. Loopback and link-local addresses
    are left out; Tailscale's 100.64.0.0/10 addresses are listed separately."""
    lan: list[str] = []
    tail: list[str] = []
    for text in dict.fromkeys(_all_ipv4()):
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.version != 4:
            continue
        (tail if ip in _TAILSCALE_NET else lan).append(text)
    return lan, tail


def access_urls(token: str, port: int, allow_network: bool) -> list[tuple[str, str]]:
    """``[(label, url)]`` of links the phone can open (token included: keep them private)."""
    suffix = f"/?t={token}" if token else "/"
    if not allow_network:
        return [("This PC only", f"http://127.0.0.1:{port}{suffix}")]
    lan, tail = local_addresses()
    urls = [("Tailscale", f"http://{a}:{port}{suffix}") for a in tail]
    urls += [("Home network", f"http://{a}:{port}{suffix}") for a in lan]
    return urls or [("This PC only", f"http://127.0.0.1:{port}{suffix}")]
