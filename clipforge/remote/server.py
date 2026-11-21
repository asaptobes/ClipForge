"""The phone remote's HTTP server (stdlib only).

Runs in its own thread inside the app and talks to a ``Backend`` (see
:class:`clipforge.remote.jobs.RemoteService`). Security model, in the order it is applied
to every request:

1. connection cap and socket time-outs;
2. ``Host`` header allow-list (DNS-rebinding defence) and ``Origin`` must equal the Host;
3. failed-authentication rate limit per client address;
4. access token (``Authorization: Bearer`` / ``X-ClipForge-Token`` header or the
   ``cf_token`` cookie; ``?t=`` is accepted on ``GET /`` only, turned into the cookie and
   stripped from the URL by a redirect), compared in constant time;
5. strict routing: fixed routes, job ids are 12 hex characters, files are only served for
   finished jobs and only from inside the output folder; request bodies are capped.

There is no CORS: no ``Access-Control-*`` header is ever sent.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sys
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional, Protocol
from urllib.parse import parse_qs, quote, urlsplit

from .. import paths
from ..media import MediaError
from . import auth
from .requests import RequestError, parse_job_request, validate_url_text

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 16 * 1024
MAX_CONNECTIONS = 48
SOCKET_TIMEOUT = 60.0
CHUNK = 256 * 1024
COOKIE_NAME = "cf_token"
COOKIE_MAX_AGE = 365 * 24 * 3600
_ID_RE = re.compile(r"^[0-9a-f]{12}$")

_STATIC = {            # public path -> (file in web dir, content type)
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
}
_CSP = ("default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; media-src 'self'; connect-src 'self'; manifest-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
_LOCKED_PAGE = (
    "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,"
    "initial-scale=1'><title>ClipForge Remote</title><body style='font:16px system-ui;"
    "background:#14161b;color:#e8eaf0;padding:32px;max-width:30em;margin:auto'>"
    "<h2>ClipForge Remote is locked</h2><p>Open the private link shown in ClipForge on your "
    "PC (Settings, Phone remote). It contains the access token.</p></body>")


def web_dir() -> Path:
    """Folder with the bundled web UI (works from source and from the PyInstaller build)."""
    if paths.is_frozen():
        return paths.bundle_dir() / "clipforge" / "remote" / "web"
    return Path(__file__).resolve().parent / "web"


class Backend(Protocol):
    def fetch_info(self, url: str) -> dict: ...
    def submit_job(self, req: Any) -> dict: ...
    def list_jobs(self) -> list[dict]: ...
    def get_job(self, job_id: str) -> Optional[dict]: ...
    def cancel_job(self, job_id: str) -> Optional[str]: ...
    def file_for(self, job_id: str) -> Optional[tuple[str, str]]: ...
    def status(self) -> dict: ...


def parse_range(header: Optional[str], size: int):
    """``None`` (serve everything), ``(start, end)`` inclusive, or ``"invalid"``."""
    if not header:
        return None
    text = header.strip().lower()
    if not text.startswith("bytes=") or "," in text:
        return None                              # unsupported forms: answer with the whole file
    first, _, last = text[6:].strip().partition("-")
    try:
        if first == "":
            n = int(last)
            if n <= 0:
                return "invalid"
            return max(0, size - n), size - 1
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return None
    if start >= size or end < start or start < 0:
        return "invalid"
    return start, min(end, size - 1)


def content_disposition(name: str, inline: bool = False) -> str:
    fallback = re.sub(r'[^A-Za-z0-9._ -]', "_", name) or "clip.mp4"
    kind = "inline" if inline else "attachment"
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


class _HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False                  # on Windows this would let others share the port
    request_queue_size = 32

    def __init__(self, address, handler, ctx: "_Context") -> None:
        self.ctx = ctx
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(address, handler)

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address) -> None:  # noqa: D102
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                                b"Content-Length: 0\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:  # noqa: D102
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address) -> None:  # noqa: D102
        exc = sys.exc_info()[1]
        if not isinstance(exc, (ConnectionError, TimeoutError, socket.timeout)):
            log.error("Remote server error", exc_info=True)


class _Context:
    def __init__(self, token: str, port: int, backend: Backend, web: Path,
                 limiter: auth.FailureLimiter) -> None:
        self.token, self.port, self.backend = token, port, backend
        self.web, self.limiter = web, limiter


class _Handler(BaseHTTPRequestHandler):
    server_version = "ClipForgeRemote"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT

    # ---------------------------------------------------------------- plumbing
    @property
    def ctx(self) -> _Context:
        return self.server.ctx                               # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass                                                 # see log_request

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        path = urlsplit(self.path).path[:120]                # never the query (may hold a token)
        log.info("remote %s %s -> %s (%s)", self.command, path, code, self.client_address[0])

    def end_headers(self) -> None:
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", _CSP)
        super().end_headers()
        self.close_connection = True

    def _send(self, status: int, body: bytes = b"", ctype: str = "application/json",
              headers: Optional[dict[str, str]] = None, head: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and not head:
            self.wfile.write(body)

    def _json(self, status: int, payload: Any, headers: Optional[dict[str, str]] = None) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", headers)

    def _error(self, status: int, message: str, headers: Optional[dict[str, str]] = None) -> None:
        self._json(status, {"error": message}, headers)

    # ---------------------------------------------------------------- checks
    def _client(self) -> str:
        return self.client_address[0]

    def _gate(self) -> bool:
        """Host / Origin / rate-limit checks. Sends the error and returns False on failure."""
        host = self.headers.get("Host")
        if not auth.host_allowed(host, self.ctx.port):
            self._error(400, "Unexpected Host header.")
            return False
        if not auth.origin_matches(self.headers.get("Origin"), host or ""):
            self._error(403, "Cross-site requests are not allowed.")
            return False
        wait = self.ctx.limiter.blocked_for(self._client())
        if wait > 0:
            self._error(429, "Too many failed attempts. Try again later.",
                        {"Retry-After": str(int(wait) + 1)})
            return False
        return True

    def _credentials(self) -> list[str]:
        found: list[str] = []
        bearer = self.headers.get("Authorization", "")
        if bearer.lower().startswith("bearer "):
            found.append(bearer[7:].strip())
        header = self.headers.get("X-ClipForge-Token")
        if header:
            found.append(header.strip())
        raw = self.headers.get("Cookie")
        if raw:
            try:
                jar = SimpleCookie()
                jar.load(raw)
                if COOKIE_NAME in jar:
                    found.append(jar[COOKIE_NAME].value)
            except Exception:  # noqa: BLE001 - malformed cookie header
                pass
        return found

    def _authenticate(self, extra: Optional[str] = None) -> bool:
        """True when a valid token is presented. Wrong tokens count as failures."""
        supplied = ([extra] if extra else []) + self._credentials()
        if not supplied:
            return False
        for value in supplied:
            if auth.token_ok(value, self.ctx.token):
                self.ctx.limiter.success(self._client())
                return True
        self.ctx.limiter.failure(self._client())
        return False

    def _require_auth(self) -> bool:
        if self._authenticate():
            return True
        self._error(401, "Missing or wrong access token.", {"WWW-Authenticate": "Bearer"})
        return False

    def _read_json(self) -> Any:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._error(415, "Send application/json.")
            return None
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            self._error(411, "A Content-Length is required.")
            return None
        length = self.headers.get("Content-Length")
        if length is None or not length.isdigit():
            self._error(411, "A Content-Length is required.")
            return None
        if int(length) > MAX_BODY_BYTES:
            self._error(413, "The request is too large.")
            return None
        raw = self.rfile.read(int(length))
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(400, "The request is not valid JSON.")
            return None

    # ---------------------------------------------------------------- verbs
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")          # no CORS: answered with 405, never with Allow-Origin

    def _dispatch(self, method: str) -> None:
        try:
            if len(self.path) > 2048:
                self._error(414, "The address is too long.")
                return
            if not self._gate():
                return
            parts = urlsplit(self.path)
            path, query = parts.path, parse_qs(parts.query)
            if path in ("/", "/index.html"):
                return self._page(method, query)
            if path == "/manifest.webmanifest":
                return self._manifest(method)
            if path in _STATIC:
                return self._static(method, path)
            if path.startswith("/api/"):
                return self._api(method, path, query)
            self._error(404, "Not found.")
        except (ConnectionError, TimeoutError, socket.timeout):
            self.close_connection = True
        except Exception:  # noqa: BLE001 - never leak details to the client
            log.error("Remote request failed", exc_info=True)
            try:
                self._error(500, "Something went wrong on the PC.")
            except OSError:
                self.close_connection = True

    # ---------------------------------------------------------------- pages
    def _read_web(self, name: str) -> Optional[bytes]:
        try:
            return (self.ctx.web / name).read_bytes()
        except OSError:
            log.error("Remote web file missing: %s", name)
            return None

    def _page(self, method: str, query: dict) -> None:
        if method not in ("GET", "HEAD"):
            return self._error(405, "Method not allowed.", {"Allow": "GET, HEAD"})
        offered = (query.get("t") or [""])[0]
        if offered:
            if not self._authenticate(offered):
                return self._send(401, _LOCKED_PAGE.encode("utf-8"), "text/html; charset=utf-8",
                                  head=method == "HEAD")
            cookie = (f"{COOKIE_NAME}={self.ctx.token}; Path=/; Max-Age={COOKIE_MAX_AGE}; "
                      "HttpOnly; SameSite=Strict")
            return self._send(302, b"", "text/plain", {"Location": "/", "Set-Cookie": cookie})
        if not self._authenticate():
            return self._send(401, _LOCKED_PAGE.encode("utf-8"), "text/html; charset=utf-8",
                              head=method == "HEAD")
        body = self._read_web("index.html")
        if body is None:
            return self._error(500, "The web page is missing from this install.")
        self._send(200, body, "text/html; charset=utf-8", head=method == "HEAD")

    def _manifest(self, method: str) -> None:
        if method not in ("GET", "HEAD"):
            return self._error(405, "Method not allowed.", {"Allow": "GET, HEAD"})
        # The start URL carries the token only for an already authenticated browser, so the
        # installed home-screen app (which may not share cookies with the browser) can sign
        # itself in; the page redirect strips the token again.
        authed = self._authenticate()
        start = f"/?t={self.ctx.token}" if authed else "/"
        manifest = {
            "name": "ClipForge Remote", "short_name": "Clip Remote",
            "description": "Clip, reframe and caption videos on your PC from your phone.",
            "start_url": start, "scope": "/", "display": "standalone",
            "background_color": "#14161b", "theme_color": "#14161b",
            "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png",
                       "purpose": "any maskable"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png",
                       "purpose": "any maskable"}]}
        self._send(200, json.dumps(manifest).encode("utf-8"), "application/manifest+json",
                   head=method == "HEAD")

    def _static(self, method: str, path: str) -> None:
        if method not in ("GET", "HEAD"):
            return self._error(405, "Method not allowed.", {"Allow": "GET, HEAD"})
        name, ctype = _STATIC[path]
        body = self._read_web(name)
        if body is None:
            return self._error(404, "Not found.")
        self._send(200, body, ctype, {"Cache-Control": "public, max-age=86400"},
                   head=method == "HEAD")

    # ---------------------------------------------------------------- API
    def _api(self, method: str, path: str, query: dict) -> None:
        if not self._require_auth():
            return
        backend = self.ctx.backend
        segs = path[len("/api/"):].split("/")
        route = segs[0]
        job_id = segs[1] if len(segs) > 1 else ""
        if len(segs) > 2 or (job_id and not _ID_RE.match(job_id)):
            return self._error(404, "Not found.")

        if route == "status" and len(segs) == 1:
            if method != "GET":
                return self._error(405, "Method not allowed.", {"Allow": "GET"})
            return self._json(200, backend.status())

        if route == "info" and len(segs) == 1:
            if method != "POST":
                return self._error(405, "Method not allowed.", {"Allow": "POST"})
            data = self._read_json()
            if data is None:
                return
            if not isinstance(data, dict):
                return self._error(400, "The request must be a JSON object.")
            try:
                url = validate_url_text(data.get("url"))
                return self._json(200, backend.fetch_info(url))
            except (RequestError, MediaError) as exc:
                return self._error(400, str(exc))

        if route == "jobs":
            if not job_id:
                if method == "GET":
                    return self._json(200, {"jobs": backend.list_jobs()})
                if method == "POST":
                    data = self._read_json()
                    if data is None:
                        return
                    try:
                        return self._json(201, backend.submit_job(parse_job_request(data)))
                    except (RequestError, MediaError) as exc:
                        return self._error(400, str(exc))
                return self._error(405, "Method not allowed.", {"Allow": "GET, POST"})
            if method == "GET":
                job = backend.get_job(job_id)
                return self._json(200, job) if job else self._error(404, "No such job.")
            if method == "DELETE":
                outcome = backend.cancel_job(job_id)
                if outcome is None:
                    return self._error(404, "No such job.")
                return self._json(200, {"result": outcome})
            return self._error(405, "Method not allowed.", {"Allow": "GET, DELETE"})

        if route == "files" and job_id:
            if method not in ("GET", "HEAD"):
                return self._error(405, "Method not allowed.", {"Allow": "GET, HEAD"})
            return self._file(method, job_id, query)

        self._error(404, "Not found.")

    def _file(self, method: str, job_id: str, query: dict) -> None:
        found = self.ctx.backend.file_for(job_id)
        if found is None:
            return self._error(404, "That clip is not available.")
        path, name = found
        try:
            size = os.path.getsize(path)
            fh = open(path, "rb")
        except OSError:
            return self._error(404, "That clip is not available.")
        with fh:
            rng = parse_range(self.headers.get("Range"), size)
            headers = {"Accept-Ranges": "bytes",
                       "Content-Disposition": content_disposition(
                           name, inline=(query.get("inline") or [""])[0] == "1")}
            if rng == "invalid":
                headers["Content-Range"] = f"bytes */{size}"
                return self._send(416, b"", "video/mp4", headers)
            if rng is None:
                start, end, status = 0, size - 1, 200
            else:
                start, end = rng
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            length = max(0, end - start + 1) if size else 0
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(length))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if method == "HEAD" or length == 0:
                return
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(CHUNK, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


class RemoteServer:
    """Owns the listening socket and its thread. ``start`` raises ``OSError`` if the port
    can't be bound."""

    def __init__(self, host: str, port: int, token: str, backend: Backend,
                 web: Optional[Path] = None,
                 limiter: Optional[auth.FailureLimiter] = None) -> None:
        if len(token) < auth.MIN_TOKEN_LENGTH:
            raise ValueError("The access token is too short.")
        self.host = host
        self._ctx = _Context(token, port, backend, web or web_dir(),
                             limiter or auth.FailureLimiter())
        self._httpd: Optional[_HttpServer] = None
        self._thread: Optional[threading.Thread] = None
        self._requested_port = port

    @property
    def port(self) -> int:
        return self._ctx.port

    def start(self) -> None:
        if self._httpd is not None:
            return
        httpd = _HttpServer((self.host, self._requested_port), _Handler, self._ctx)
        self._ctx.port = httpd.server_address[1]          # port 0 -> the real one (tests)
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2},
                                        name="clipforge-remote", daemon=True)
        self._thread.start()
        log.info("Phone remote listening on %s:%s", self.host, self.port)

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        httpd.shutdown()
        httpd.server_close()
        if self._thread is not None:
            self._thread.join(5)
        self._thread = None
        log.info("Phone remote stopped")

    @property
    def running(self) -> bool:
        return self._httpd is not None
