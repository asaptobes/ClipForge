"""Start-with-Windows toggle (mocked winreg), tray close behaviour, settings fields."""

from __future__ import annotations

import os
import sys
import types

import pytest

from clipforge.remote import autostart, netinfo
from clipforge.settings import Settings


class FakeKey:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeWinreg(types.SimpleNamespace):
    def __init__(self, fail=False):
        super().__init__(HKEY_CURRENT_USER="HKCU", KEY_READ=1, KEY_SET_VALUE=2, REG_SZ=1)
        self.values: dict[str, str] = {}
        self.opened: list[tuple] = []
        self.fail = fail

    def OpenKey(self, root, sub, res=0, access=0):
        self.opened.append((root, sub, access))
        return FakeKey(self.values)

    def CreateKeyEx(self, root, sub, res=0, access=0):
        if self.fail:
            raise PermissionError("denied")
        self.opened.append((root, sub, access))
        return FakeKey(self.values)

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], 1

    def SetValueEx(self, key, name, res, kind, value):
        self.values[name] = value

    def DeleteValue(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


def _free_port() -> int:
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture()
def reg(monkeypatch):
    fake = FakeWinreg()
    monkeypatch.setattr(autostart, "winreg", fake)
    return fake


def test_enable_writes_per_user_run_value(reg):
    assert not autostart.is_enabled()
    assert autostart.set_enabled(True)
    assert autostart.is_enabled()
    cmd = reg.values["ClipForge"]
    assert cmd.endswith("--remote") and cmd.startswith('"')
    assert all(root == "HKCU" and sub == r"Software\Microsoft\Windows\CurrentVersion\Run"
               for root, sub, _ in reg.opened)


def test_disable_removes_value_and_is_idempotent(reg):
    autostart.set_enabled(True)
    assert autostart.set_enabled(False) and not autostart.is_enabled()
    assert autostart.set_enabled(False)                        # nothing to delete: still fine


def test_registry_error_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(autostart, "winreg", FakeWinreg(fail=True))
    assert autostart.set_enabled(True) is False


def test_unsupported_platform(monkeypatch):
    monkeypatch.setattr(autostart, "winreg", None)
    assert not autostart.is_supported() and not autostart.is_enabled()
    assert autostart.set_enabled(True) is False


def test_frozen_command_uses_the_exe(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Program Files\ClipForge\ClipForge.exe")
    assert autostart.launch_command() == '"' + os.path.abspath(sys.executable) + '" --remote'


def test_unrelated_run_value_is_not_treated_as_ours(reg):
    reg.values["ClipForge"] = '"C:\\old.exe"'
    assert not autostart.is_enabled()


def test_access_urls_include_tailscale_address(monkeypatch):
    monkeypatch.setattr(netinfo, "_all_ipv4",
                        lambda: ["192.168.1.20", "100.101.102.103", "169.254.1.1", "127.0.0.1"])
    urls = netinfo.access_urls("T" * 40, 8765, True)
    assert urls[0] == ("Tailscale", f"http://100.101.102.103:8765/?t={'T' * 40}")
    assert ("Home network", f"http://192.168.1.20:8765/?t={'T' * 40}") in urls
    assert len(urls) == 2
    only = netinfo.access_urls("T" * 40, 8765, False)
    assert only == [("This PC only", f"http://127.0.0.1:8765/?t={'T' * 40}")]


def test_settings_defaults_and_sanitising(tmp_path):
    s = Settings.load(tmp_path / "s.json")
    assert s.remote_enabled is False and s.remote_port == 8765
    assert s.remote_allow_network is False and s.remote_token == ""
    assert s.remote_output_dir.endswith(os.path.join("Videos", "ClipForge Remote"))
    s.remote_port, s.remote_token = 80, "has space"
    s._sanitize()
    assert s.remote_port == 8765 and s.remote_token == ""


def test_close_hides_to_tray_while_remote_runs(qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QMainWindow, QSystemTrayIcon

    from clipforge.remote import tray as tray_mod
    from clipforge.remote.controller import RemoteController

    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    monkeypatch.setattr(QSystemTrayIcon, "show", lambda self: None)
    monkeypatch.setattr(QSystemTrayIcon, "isVisible", lambda self: True)
    monkeypatch.setattr(QSystemTrayIcon, "showMessage", lambda self, *a: None)
    s = Settings.load(tmp_path / "s.json")
    s.remote_enabled, s.remote_port = True, _free_port()
    s.temp_dir, s.remote_output_dir = str(tmp_path / "t"), str(tmp_path / "o")
    win = QMainWindow()
    qtbot.addWidget(win)
    win.show()
    ctl = RemoteController(s, QApplication.instance(), window=win)
    try:
        ctl.apply()
        assert ctl.running and isinstance(ctl.tray, tray_mod.RemoteTray)
        win.close()
        assert not win.isVisible()                              # hidden, not destroyed
        win.show()
        ctl.stop()                                              # remote off: a real close
        win.close()
        assert not win.isVisible()
    finally:
        ctl.shutdown()
