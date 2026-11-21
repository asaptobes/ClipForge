"""System-tray presence while the phone remote runs: closing the window hides it to the
tray (the server keeps working); the tray menu can show the window or quit for real."""

from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import QEvent, QObject
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from .controller import RemoteController

log = logging.getLogger(__name__)


class RemoteTray(QObject):
    def __init__(self, app: QApplication, window, controller: RemoteController) -> None:
        super().__init__(app)
        self._app, self._window, self._ctl = app, window, controller
        self._tray: Optional[QSystemTrayIcon] = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = QSystemTrayIcon(app.windowIcon() or QIcon(), self)
            self._tray.setToolTip("ClipForge - phone remote")
            menu = QMenu()
            show = QAction("Show ClipForge", menu)
            quit_ = QAction("Quit ClipForge", menu)
            show.triggered.connect(self.show_window)
            quit_.triggered.connect(self.quit)
            menu.addAction(show)
            menu.addSeparator()
            menu.addAction(quit_)
            self._menu = menu
            self._tray.setContextMenu(menu)
            self._tray.activated.connect(self._activated)
            self._tray.show()
            window.installEventFilter(self)
            app.setQuitOnLastWindowClosed(False)

    @property
    def active(self) -> bool:
        return self._tray is not None and self._tray.isVisible()

    def _activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def show_window(self) -> None:
        self._window.showNormal()
        self._window.raise_()
        self._window.activateWindow()

    def quit(self) -> None:
        self._ctl.stop()                      # the filter below now lets the close through
        self.show_window()                    # so a "save changes?" prompt is visible
        self._window.close()
        if not self._window.isVisible():
            self._app.quit()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if (obj is self._window and event.type() == QEvent.Type.Close and self.active
                and self._ctl.running):
            event.ignore()
            self._window.hide()
            self._tray.showMessage("ClipForge", "Still running in the tray for your phone remote.",
                                   QSystemTrayIcon.MessageIcon.Information, 3000)
            return True
        return False

    def dispose(self) -> None:
        if self._tray is not None:
            self._tray.hide()
