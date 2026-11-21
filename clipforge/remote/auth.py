"""Access-token handling for the phone remote: generation, constant-time checks, a limiter
for failed attempts and the Host-header allow-list. Pure Python, no Qt."""

from __future__ import annotations

import hmac
import ipaddress
import secrets
import socket
import threading
import time
from typing import Optional

MIN_TOKEN_LENGTH = 32


def new_token() -> str:
    """A fresh random access token (43 URL-safe characters, 256 bits)."""
    return secrets.token_urlsafe(32)


def token_ok(supplied: Optional[str], expected: str) -> bool:
    """Constant-time comparison. An empty or too short expected token never matches."""
    if not supplied or not expected or len(expected) < MIN_TOKEN_LENGTH:
        return False
    return hmac.compare_digest(supplied.encode("utf-8", "replace"), expected.encode("utf-8"))


def split_host(header: str) -> tuple[str, Optional[int]]:
    """``"name:8765"`` / ``"[::1]:8765"`` -> (lower-case host without brackets, port)."""
    text = (header or "").strip().lower()
    port: Optional[int] = None
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            return "", None
        host, rest = text[1:end], text[end + 1:]
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
        elif rest:
            return "", None
        return host, port
    if text.count(":") == 1:
        host, _, p = text.partition(":")
        if not p.isdigit():
            return "", None
        return host, int(p)
    return text, None


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return True
    except ValueError:
        return False


def host_allowed(header: Optional[str], port: int) -> bool:
    """Defence against DNS rebinding: accept only ``localhost``, IP literals, this
    machine's own host name and Tailscale MagicDNS (``*.ts.net``) names, and, when the
    header carries a port, only the port the server really listens on.

    A rebinding attack needs an attacker-owned *name* that resolves to this PC; such a
    name is never in this list, while a browser that visits an IP literal is bound to
    that IP by the same-origin policy."""
    if not header:
        return False
    host, hport = split_host(header)
    if not host or (hport is not None and hport != port):
        return False
    if host == "localhost" or _is_ip(host) or host.endswith(".ts.net"):
        return True
    own = socket.gethostname().lower()
    return host == own or host.startswith(own + ".") and host.endswith(".local")


def origin_matches(origin: Optional[str], host_header: str) -> bool:
    """A browser ``Origin`` header (sent on cross-site and on POST requests) must name the
    very host the request was addressed to."""
    if origin is None:
        return True
    return origin.strip().lower() in (f"http://{host_header.strip().lower()}",)


class FailureLimiter:
    """Blocks a client address after too many failed authentications in a time window."""

    def __init__(self, max_failures: int = 10, window: float = 60.0,
                 lockout: float = 120.0, clock=time.monotonic) -> None:
        self._max = max_failures
        self._window = window
        self._lockout = lockout
        self._clock = clock
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}
        self._locked: dict[str, float] = {}

    def blocked_for(self, client: str) -> float:
        """Seconds the client must still wait (0 when it may try)."""
        now = self._clock()
        with self._lock:
            until = self._locked.get(client, 0.0)
            if until > now:
                return until - now
            self._locked.pop(client, None)
            return 0.0

    def failure(self, client: str) -> None:
        now = self._clock()
        with self._lock:
            hits = [t for t in self._fails.get(client, []) if now - t < self._window]
            hits.append(now)
            self._fails[client] = hits
            if len(hits) >= self._max:
                self._locked[client] = now + self._lockout
                self._fails.pop(client, None)
            if len(self._fails) > 1024:                 # bounded memory
                self._fails.clear()

    def success(self, client: str) -> None:
        with self._lock:
            self._fails.pop(client, None)
