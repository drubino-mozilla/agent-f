"""Starting a browser that isn't running: the last Firefox each label connected from, and how to start it again."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 90.0
# How long to wait for a Firefox that is already running to connect before saying it won't.
RUNNING_GRACE = 15.0


class LaunchError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _windows_image_paths(name: str) -> set[str]:
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.OpenProcess.restype = wintypes.HANDLE
    pids = []
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.casefold() == name.casefold():
                pids.append(entry.th32ProcessID)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    paths = set()
    for pid in pids:
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            continue
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                paths.add(os.path.normcase(buf.value))
        finally:
            kernel32.CloseHandle(handle)
    return paths


def is_running(path: str) -> bool:
    """Whether a process is running from this executable."""
    try:
        if sys.platform == "win32":
            return os.path.normcase(path) in _windows_image_paths(os.path.basename(path))
        if sys.platform.startswith("linux"):
            for proc in Path("/proc").iterdir():
                if proc.name.isdigit():
                    try:
                        if os.readlink(proc / "exe") == path:
                            return True
                    except OSError:
                        pass
            return False
        out = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True).stdout
        return path in (line.strip() for line in out.splitlines())
    except Exception as err:
        log.warning("couldn't check whether %s is running: %s", path, err)
        return False


def start_process(path: str, args: list[str]) -> None:
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([path, *args], cwd=os.path.dirname(path), creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif sys.platform == "darwin" and ".app/" in path:
        app = path[: path.index(".app/") + 4]
        subprocess.Popen(["open", "-a", app, *(["--args", *args] if args else [])], close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen([path, *args], start_new_session=True, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Launcher:
    """Remembers how to start each browser that has connected, and starts it on demand.

    The record lives in browsers.json in the data folder: for each profile id, its label, the Firefox
    executable and the options that pick its profile, plus which browser connected most recently.
    """

    def __init__(self, path: Path, start=start_process, running=is_running):
        self.path = path
        self._start = start
        self._running = running
        self._starting: dict[str, asyncio.Task] = {}
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("browsers", {})

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        except OSError as err:
            log.warning("couldn't save %s: %s", self.path, err)

    def record(self, profile_id: str, label: str, firefox: dict | None) -> None:
        entry = self.data["browsers"].setdefault(profile_id, {})
        entry["label"] = label
        if firefox and firefox.get("path"):
            entry["path"] = firefox["path"]
            entry["args"] = list(firefox.get("args") or [])
        entry["seen"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        if entry.get("path"):
            self.data["last"] = profile_id
        self._save()

    def known(self) -> list[tuple[str, dict]]:
        return [(pid, e) for pid, e in self.data["browsers"].items() if e.get("path")]

    def find(self, label: str | None) -> tuple[str, dict] | None:
        """The browser to start: the one with this label, or with no label, the one that connected last."""
        browsers = self.data["browsers"]
        if label:
            wanted = label.casefold()
            for pid, entry in browsers.items():
                if entry.get("path") and entry.get("label", "").casefold() == wanted:
                    return pid, entry
            return None
        last = self.data.get("last")
        if last in browsers and browsers[last].get("path"):
            return last, browsers[last]
        return None

    async def start(self, hub, profile_id: str, entry: dict):
        """Start the browser unless it's running, and wait for it to connect. Returns its connection."""
        task = self._starting.get(profile_id)
        if task is None or task.done():
            task = asyncio.ensure_future(self._start_and_wait(hub, profile_id, entry))
            self._starting[profile_id] = task
        return await asyncio.shield(task)

    async def _start_and_wait(self, hub, profile_id: str, entry: dict):
        label = entry.get("label") or profile_id
        if self._running(entry["path"]):
            # It may be starting up and about to connect.
            conn = await self._wait(hub, profile_id, RUNNING_GRACE)
            if conn:
                return conn
            raise LaunchError(
                "browser_not_connected",
                f"{label} ({entry['path']}) is running, but Agent F isn't connected to it. The Agent F add-on may be "
                "disabled or still starting, or Agent F's helper may be paused by an update.")
        log.info("starting %s: %s %s", label, entry["path"], " ".join(entry.get("args") or []))
        try:
            self._start(entry["path"], entry.get("args") or [])
        except OSError as err:
            raise LaunchError("launch_failed", f"Couldn't start {label} from {entry['path']}: {err}")
        hub.events.add(browser=profile_id, label=label, kind="browser_launched")
        conn = await self._wait(hub, profile_id, CONNECT_TIMEOUT)
        if conn is None:
            raise LaunchError(
                "launch_timeout",
                f"Started {label} ({entry['path']}), but it didn't connect to Agent F within {CONNECT_TIMEOUT:.0f} s.")
        return conn

    @staticmethod
    async def _wait(hub, profile_id: str, timeout: float):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            conn = hub.browsers.get(profile_id)
            if conn is not None:
                return conn
            await asyncio.sleep(0.25)
        return None
