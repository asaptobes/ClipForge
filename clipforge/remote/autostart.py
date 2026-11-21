"""Per-user "start with Windows" entry (HKCU Run key, no admin rights needed).

The entry launches ClipForge with ``--remote`` so the phone remote is up after a login.
``winreg`` is looked up at call time through the module attribute so tests can replace it."""

from __future__ import annotations

import logging
import os
import sys

try:
    import winreg
except ImportError:  # not Windows
    winreg = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "ClipForge"


def launch_command() -> str:
    """Command line stored in the Run key: the installed exe, or pythonw + the launcher."""
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}" --remote'
    exe = os.path.abspath(sys.executable)
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.isfile(pyw):
        exe = pyw
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return f'"{exe}" "{os.path.join(root, "run_clipforge.py")}" --remote'


def is_supported() -> bool:
    return winreg is not None


def is_enabled() -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            value, _kind = winreg.QueryValueEx(key, VALUE_NAME)
        return isinstance(value, str) and "--remote" in value
    except OSError:
        return False


def set_enabled(enabled: bool) -> bool:
    """Create or remove the entry. Returns False (and logs) if the registry refused."""
    if winreg is None:
        return False
    try:
        if enabled:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                    winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                    winreg.KEY_SET_VALUE) as key:
                    winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
        return True
    except OSError as exc:
        log.error("Could not update the start-with-Windows entry: %s", exc)
        return False
