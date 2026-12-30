"""Hide the controller from other programs, using the HidHide driver when it is installed.

HidHide refuses to open listed devices for every program that is not on its allow list. The
macropad allows itself, lists the controller in mouse and keyboard mode, and takes it off the
list in game mode. The list survives crashes and restarts, so what we hid is written to a small
file, and three things clean up from it: a normal exit, a guard process that waits for this one
to end, and a RunOnce entry for when Windows shuts down underneath us.

HidHide only refuses *new* opens, and other programs open a controller the moment it connects.
So a controller stays listed while it is disconnected, and every controller seen before is
listed up front: by the time one connects it is already hidden.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

from .config import app_data_dir

log = logging.getLogger(__name__)

SHOW_FLAG = "--show-controller"
_RUN_ONCE = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
_RUN_ONCE_NAME = "GamepadMacropadShowController"
_RETRY_S = 2.0
_cli_lock = threading.Lock()


def cli_path() -> Path:
    return Path(os.environ.get("ProgramFiles", r"C:\Program Files"),
                r"Nefarius Software Solutions\HidHide\x64\HidHideCLI.exe")


def available() -> bool:
    return cli_path().is_file()


def _state_path() -> Path:
    return app_data_dir() / "hidden_controller.json"


def _cli(*args: str) -> str:
    with _cli_lock:  # the driver accepts one client at a time
        done = subprocess.run([str(cli_path()), *args], capture_output=True, text=True, errors="replace",
                              stdin=subprocess.DEVNULL, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    if done.returncode:
        raise OSError(f"HidHide returned {done.returncode}: {(done.stderr or done.stdout).strip()[:200]}")
    return done.stdout


# --- which devices ----------------------------------------------------------------------------

def usb_ids(guid: str) -> tuple[str, str] | None:
    """Vendor and product id (as in Windows device paths) inside an SDL GUID."""
    if not re.fullmatch(r"[0-9a-fA-F]{32}", guid or ""):
        return None
    raw = bytes.fromhex(guid)
    vid, pid = raw[4] | raw[5] << 8, raw[8] | raw[9] << 8
    return (f"{vid:04X}", f"{pid:04X}") if vid and pid else None


def match_devices(listing: str, guid: str) -> list[tuple[str, str]]:
    """(device, container) paths in ``--dev-gaming`` output that belong to the pad ``guid``."""
    ids = usb_ids(guid)
    if ids is None:
        return []
    # USB paths say VID_3537&PID_10BD, Bluetooth ones VID&00023537_PID&1142.
    pattern = re.compile(rf"VID[_&][0-9A-F]*{ids[0]}[_&]PID[_&]{ids[1]}(?![0-9A-F])", re.IGNORECASE)
    found = []
    for group in json.loads(listing or "[]"):
        for device in group.get("devices", ()):
            path = device.get("deviceInstancePath", "")
            if device.get("present") and device.get("gamingDevice") and pattern.search(path):
                found.append((path, device.get("baseContainerDeviceInstancePath", "")))
    return found


def _with_parents(path: str, container: str) -> list[str]:
    """``path`` and the devices above it, up to its container: XInput opens one of those."""
    cfgmgr = ctypes.WinDLL("cfgmgr32")
    node = ctypes.c_uint32()
    paths = [path]
    if not container or cfgmgr.CM_Locate_DevNodeW(ctypes.byref(node), path, 0):
        return paths
    chain = []
    for _ in range(6):
        if cfgmgr.CM_Get_Parent(ctypes.byref(node), node, 0):
            return paths
        name = ctypes.create_unicode_buffer(256)
        if cfgmgr.CM_Get_Device_IDW(node, name, 256, 0):
            return paths
        chain.append(name.value)
        if name.value.upper() == container.upper():
            return paths + chain
    return paths  # never met the container: do not guess


# --- hide and show ----------------------------------------------------------------------------

def _known_path() -> Path:
    return app_data_dir() / "known_controllers.json"


def allow_self() -> None:
    """Let this program open hidden controllers. Must come before it looks for one."""
    _cli("--app-reg", sys.executable)


def _hide(guid: str) -> None:
    """Hide the connected pad ``guid`` (if any) and every pad hidden before."""
    paths: list[str] = []
    if guid:
        for device, container in match_devices(_cli("--dev-gaming"), guid):
            paths += [p for p in _with_parents(device, container) if p not in paths]
        if not paths:
            log.info("HidHide: no device found for controller %s", guid)
    known = _read_paths(_known_path())
    if not set(paths) <= set(known):
        known = sorted({*known, *paths})
        _known_path().write_text(json.dumps(known), encoding="utf-8")
    if not known:
        return
    hidden = _read_paths(_state_path())
    _state_path().write_text(json.dumps(sorted({*hidden, *known})), encoding="utf-8")  # before hiding
    _set_run_once(True)
    args = ["--app-reg", sys.executable]
    for path in known:
        args += ["--dev-hide", path]
    _cli(*args, "--cloak-on")
    log.info("controller hidden from other programs: %s", ", ".join(paths) or "ready for the next one to connect")


def _read_paths(file: Path) -> list[str]:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
        return [p for p in data if isinstance(p, str)]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError):
        log.exception("reading %s failed", file)
        return []


def show() -> None:
    """Make everything we hid visible again. Does nothing if nothing is hidden."""
    paths = _read_paths(_state_path())
    if paths:
        args = []
        for path in paths:
            args += ["--dev-unhide", path]
        _cli(*args)
        log.info("controller visible to other programs again")
    _state_path().unlink(missing_ok=True)
    _set_run_once(False)


def _set_run_once(on: bool) -> None:
    import winreg

    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_ONCE) as key:
            if on:
                winreg.SetValueEx(key, _RUN_ONCE_NAME, 0, winreg.REG_SZ, f'"{sys.executable}" {SHOW_FLAG}')
            else:
                winreg.DeleteValue(key, _RUN_ONCE_NAME)
    except FileNotFoundError:
        pass
    except OSError:
        log.exception("updating the sign-in cleanup failed")


# --- cleanup in another process ---------------------------------------------------------------

def start_guard() -> None:
    """Start a copy of this program that shows the controller again once we are gone."""
    # A onefile exe would otherwise share, and then lose, this process's unpacked files.
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    try:
        subprocess.Popen([sys.executable, SHOW_FLAG, str(os.getpid())], env=env, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        log.exception("starting the controller guard failed")


def wait_for_process(pid: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if handle:
        kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)


# --- used by the app --------------------------------------------------------------------------

_SHOW = "show"


class ControllerHider:
    """Follows the app's mode on a worker thread, so a slow driver never stalls the UI."""

    def __init__(self) -> None:
        self.enabled = getattr(sys, "frozen", False) and available()
        # _SHOW, or (guid, connection count) to hide. None: not told yet / not known.
        self._want: str | tuple[str, int] | None = None
        self._have: str | tuple[str, int] | None = None
        self._guid = ""
        self._connections = 0
        self._wake = threading.Condition()
        self._stop = False
        self._guarded = False
        self._thread: threading.Thread | None = None
        if self.enabled:
            try:
                allow_self()
            except Exception:
                log.exception("registering with HidHide failed")
            self._thread = threading.Thread(target=self._run, name="controller-hider", daemon=True)
            self._thread.start()

    def update(self, *, hide: bool, guid: str) -> None:
        """Call often. ``guid`` is the connected pad, empty while there is none."""
        if guid and guid != self._guid:
            self._connections += 1  # the same pad can come back under another device path
        self._guid = guid
        if not hide:
            want: str | tuple[str, int] = _SHOW
        elif not guid and isinstance(self._want, tuple):
            return  # disconnected: stay hidden, ready for it to come back
        else:
            want = (guid, self._connections)
        if want != self._want and self._thread is not None:
            with self._wake:
                self._want = want
                self._wake.notify()

    def close(self) -> None:
        if self._thread is None:
            return
        with self._wake:
            self._stop = True
            self._want = _SHOW
            self._wake.notify()
        self._thread.join(5.0)

    def _run(self) -> None:
        failures = 0
        while True:
            with self._wake:
                while self._want == self._have and not self._stop:
                    self._wake.wait()
                want, stop = self._want, self._stop
            if want == self._have:
                return
            try:
                if want == _SHOW:
                    show()
                else:
                    if not self._guarded:
                        self._guarded = True
                        start_guard()
                    _hide(want[0])
                self._have, failures = want, 0
            except Exception:
                self._have = None
                failures += 1
                if failures == 1:
                    log.exception("changing controller visibility failed; retrying")
                if stop:
                    return
                with self._wake:
                    if not self._stop:
                        self._wake.wait(_RETRY_S)
