"""Agent F native-messaging helper.

Firefox starts this once per profile. It relays messages unchanged between Firefox
(stdio, native byte order length prefix) and the Agent F broker (TCP, big-endian
length prefix), after authenticating to the broker with the shared token. The auth
message also says which Firefox started it, so the broker can start that Firefox
again when it isn't running.
Standard library only.
"""

import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

CONNECT_ATTEMPTS = 20
CONNECT_DELAY = 0.5


def data_dir() -> Path:
    override = os.environ.get("AGENT_F_HOME")
    if override:
        return Path(override)
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / "agent-f"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "agent-f"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "agent-f"


def log(message: str) -> None:
    try:
        logs = data_dir() / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        with open(logs / "helper.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{os.getpid()}] {message}\n")
    except OSError:
        pass


# Processes between Firefox and this script: the launcher, its shell and Python.
NOT_FIREFOX = re.compile(r"^(python[\d.]*w?|py|pythonw|cmd|conhost|sh|bash|zsh|dash|env)(\.exe)?$", re.IGNORECASE)
# Command-line options that choose the profile, which a relaunch has to repeat.
PROFILE_OPTIONS = {"p": True, "profile": True, "no-remote": False}


def profile_args(argv: list[str]) -> list[str]:
    kept = []
    i = 0
    while i < len(argv):
        name = argv[i].lstrip("-")
        if sys.platform == "win32" and argv[i].startswith("/"):
            name = argv[i][1:]
        takes_value = PROFILE_OPTIONS.get(name.lower()) if argv[i][:1] in "-/" else None
        if takes_value is None:
            i += 1
            continue
        kept.append(argv[i])
        if takes_value and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            kept.append(argv[i + 1])
            i += 1
        i += 1
    return kept


def _windows_processes() -> dict[int, tuple[int, str]]:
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
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    processes = {}
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            processes[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return processes


def _windows_path_and_args(pid: int) -> tuple[str, list[str]]:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise OSError(f"can't open process {pid}")
    try:
        size = wintypes.DWORD(32768)
        path = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            raise OSError(f"can't read the path of process {pid}")

        class UNICODE_STRING(ctypes.Structure):
            _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort),
                        ("Buffer", ctypes.c_wchar_p)]

        buf = ctypes.create_string_buffer(65536)
        returned = wintypes.ULONG()
        # ProcessCommandLineInformation (60), Windows 8.1 and later.
        status = ctypes.WinDLL("ntdll").NtQueryInformationProcess(handle, 60, buf, len(buf), ctypes.byref(returned))
        argv = []
        if status == 0:
            text = ctypes.cast(buf, ctypes.POINTER(UNICODE_STRING)).contents
            command_line = ctypes.wstring_at(text.Buffer, text.Length // 2)
            shell32 = ctypes.WinDLL("shell32")
            shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
            count = ctypes.c_int()
            parsed = shell32.CommandLineToArgvW(command_line, ctypes.byref(count))
            if parsed:
                argv = [parsed[i] for i in range(1, count.value)]
                kernel32.LocalFree(parsed)
        return path.value, argv
    finally:
        kernel32.CloseHandle(handle)


def _posix_parent(pid: int) -> tuple[int, str, list[str]]:
    if sys.platform.startswith("linux"):
        status = Path(f"/proc/{pid}/status").read_text()
        ppid = int(re.search(r"^PPid:\s*(\d+)", status, re.MULTILINE).group(1))
        parent = Path(f"/proc/{ppid}")
        argv = (parent / "cmdline").read_bytes().split(b"\0")
        return ppid, os.readlink(parent / "exe"), [a.decode() for a in argv[1:] if a]
    ppid = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout)
    path = subprocess.run(["ps", "-o", "comm=", "-p", str(ppid)], capture_output=True, text=True).stdout.strip()
    command = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(ppid)], capture_output=True, text=True).stdout
    # ps joins the arguments with spaces, so a profile path with spaces comes back split; rejoin option values.
    words = command.strip()[len(path):].split()
    argv = []
    for word in words:
        if argv and not word.startswith("-") and argv[-1][:1] != "-" and len(argv) > 1 and argv[-2][:1] == "-":
            argv[-1] += " " + word
        else:
            argv.append(word)
    return ppid, path, argv


def find_firefox() -> dict | None:
    """The Firefox process that started this helper: its executable and the options that pick its profile."""
    try:
        if sys.platform == "win32":
            processes = _windows_processes()
            pid = os.getpid()
            for _ in range(8):
                pid = processes.get(pid, (0, ""))[0]
                if not pid or pid not in processes:
                    return None
                if not NOT_FIREFOX.match(processes[pid][1]):
                    path, argv = _windows_path_and_args(pid)
                    return {"path": path, "args": profile_args(argv)}
            return None
        pid = os.getpid()
        for _ in range(8):
            pid, path, argv = _posix_parent(pid)
            if pid <= 1:
                return None
            if not NOT_FIREFOX.match(os.path.basename(path)):
                return {"path": path, "args": profile_args(argv)}
    except Exception as err:
        log(f"couldn't tell which Firefox started the helper: {err}")
    return None


def read_native(stream) -> bytes | None:
    header = stream.read(4)
    if len(header) < 4:
        return None
    (length,) = struct.unpack("=I", header)
    data = stream.read(length)
    return data if len(data) == length else None


def write_native(stream, data: bytes) -> None:
    stream.write(struct.pack("=I", len(data)))
    stream.write(data)
    stream.flush()


def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    chunks = []
    while n:
        chunk = sock.recv(min(n, 1 << 20))
        if not chunk:
            return None
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def send_frame(sock: socket.socket, data: bytes) -> None:
    sock.sendall(struct.pack(">I", len(data)) + data)


def start_broker(command: list[str]) -> None:
    if not command:
        return
    detach = {"start_new_session": True}
    if sys.platform == "win32":
        detach = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                  | subprocess.CREATE_NO_WINDOW}
    try:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True, **detach)
        log("started broker")
    except OSError as err:
        log(f"could not start broker: {err}")


def connect(cfg: dict) -> socket.socket | None:
    address = (cfg.get("host", "127.0.0.1"), int(cfg.get("bridge_port", 47471)))
    started = False
    for _ in range(CONNECT_ATTEMPTS):
        try:
            return socket.create_connection(address, timeout=3)
        except OSError:
            if not started:
                start_broker(cfg.get("broker_command") or [])
                started = True
            time.sleep(CONNECT_DELAY)
    return None


def main() -> int:
    if sys.platform == "win32":
        import msvcrt
        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer

    try:
        cfg = json.loads((data_dir() / "config.json").read_text(encoding="utf-8"))
        token = (data_dir() / "token").read_text(encoding="utf-8").strip()
    except (OSError, ValueError) as err:
        log(f"not installed correctly: {err}")
        return 1

    firefox = find_firefox()
    sock = connect(cfg)
    if sock is None:
        log("broker unreachable")
        return 1
    sock.settimeout(None)
    auth = {"type": "auth", "token": token}
    if firefox:
        auth["firefox"] = firefox
    send_frame(sock, json.dumps(auth).encode("utf-8"))
    log(f"connected to broker (Firefox: {firefox['path'] if firefox else 'unknown'})")

    def broker_to_firefox():
        try:
            while True:
                header = recv_exact(sock, 4)
                if header is None:
                    break
                (length,) = struct.unpack(">I", header)
                data = recv_exact(sock, length)
                if data is None:
                    break
                write_native(stdout, data)
        except OSError:
            pass
        log("broker connection closed")
        os._exit(0)

    threading.Thread(target=broker_to_firefox, daemon=True).start()

    try:
        while True:
            data = read_native(stdin)
            if data is None:
                break
            send_frame(sock, data)
    except OSError:
        pass
    log("Firefox closed the connection")
    try:
        sock.close()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
