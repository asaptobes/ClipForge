"""Owns the phone remote inside the running app: starts/stops the HTTP server according
to the settings and exposes its status to the settings dialog."""

from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import QObject, Signal

from ..settings import Settings
from . import auth
from .jobs import RemoteService
from .server import RemoteServer

log = logging.getLogger(__name__)

_current: Optional["RemoteController"] = None


def current() -> Optional["RemoteController"]:
    """The app's controller (None in tests/tools that never created one)."""
    return _current


class RemoteController(QObject):
    changed = Signal()

    def __init__(self, settings: Settings, parent: Optional[QObject] = None,
                 window=None) -> None:
        global _current
        super().__init__(parent)
        self.settings = settings
        self.window = window                  # main window: needed for the tray icon
        self.tray = None
        self.service = RemoteService(settings, self)
        self._server: Optional[RemoteServer] = None
        self._running_config: tuple = ()
        self._forced = False
        self.error = ""
        _current = self

    # ----------------------------------------------------------------- state
    @property
    def running(self) -> bool:
        return self._server is not None and self._server.running

    @property
    def port(self) -> int:
        return self._server.port if self._server else self.settings.remote_port

    def status_text(self) -> str:
        if self.running:
            where = ("all network devices" if self.settings.remote_allow_network
                     else "this PC only")
            return f"Running on port {self.port} ({where})"
        return f"Stopped. {self.error}".strip()

    def _config(self) -> tuple:
        s = self.settings
        return (s.remote_port, s.remote_allow_network, s.remote_token)

    # --------------------------------------------------------------- control
    def ensure_token(self) -> str:
        if len(self.settings.remote_token) < auth.MIN_TOKEN_LENGTH:
            self.settings.remote_token = auth.new_token()
            self.settings.save()
        return self.settings.remote_token

    def regenerate_token(self) -> str:
        """New token (old links and cookies stop working); restarts a running server."""
        self.settings.remote_token = auth.new_token()
        self.settings.save()
        self.apply()
        return self.settings.remote_token

    def start_forced(self) -> None:
        """``--remote``: run for this session even though the setting is off."""
        self._forced = True
        self.apply()

    def apply(self) -> None:
        """Make the running server match the settings (start, stop or restart)."""
        wanted = self.settings.remote_enabled or self._forced
        if not wanted:
            self.stop()
            return
        self.ensure_token()
        if self.running and self._running_config == self._config():
            return
        self._stop_server()
        s = self.settings
        host = "0.0.0.0" if s.remote_allow_network else "127.0.0.1"
        server = RemoteServer(host, s.remote_port, s.remote_token, self.service)
        try:
            server.start()
        except OSError as exc:
            log.error("Phone remote could not start on %s:%s: %s", host, s.remote_port, exc)
            self.error = (f"Port {s.remote_port} is already in use by another program. "
                          "Choose another port." if getattr(exc, "winerror", 0) in (10048, 10013)
                          or getattr(exc, "errno", 0) in (98, 48, 10048)
                          else f"Could not start: {exc.strerror or exc}")
            self.changed.emit()
            return
        self._server = server
        self._running_config = self._config()
        self.error = ""
        self._ensure_tray()
        self.changed.emit()

    def _ensure_tray(self) -> None:
        if self.tray is not None or self.window is None:
            return
        try:
            from PySide6.QtWidgets import QApplication
            from .tray import RemoteTray
            self.tray = RemoteTray(QApplication.instance(), self.window, self)
        except Exception:  # noqa: BLE001 - the remote works without a tray icon
            log.exception("Tray icon could not be created")

    def _stop_server(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.stop()

    def stop(self) -> None:
        was = self.running
        self._forced = False
        self._stop_server()
        self.service.shutdown()
        self.error = ""
        if was:
            self.changed.emit()

    def shutdown(self) -> None:
        global _current
        self.stop()
        if self.tray is not None:
            self.tray.dispose()
        if _current is self:
            _current = None
