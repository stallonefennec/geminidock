"""Cross-platform utilities for Windows 11 and WSL (locking, paths, state dirs, logging)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator

IS_WINDOWS = sys.platform == "win32"


def get_state_dir() -> Path:
    """Return user-data state directory, strictly separated from program files."""
    override = os.environ.get("GEMINI_APP_RUN_STATE_DIR") or os.environ.get("GEMINIDOCK_STATE_DIR")
    if override:
        path = Path(override).expanduser()
    elif IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        path = base / "geminidock" / "state"
    else:
        path = Path.home() / ".local" / "share" / "geminidock" / "state"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_log_file() -> Path:
    log_dir = get_state_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "geminidock.log"


def log_event(level: str, message: str) -> None:
    """Append a plain-text timestamped log line to the local log file."""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{level.upper()}] {message}\n"
    try:
        with get_log_file().open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


_WSL_MNT_RE = re.compile(r"^/mnt/([a-zA-Z])(?:/(.*))?$")
_WIN_DRIVE_RE = re.compile(r"^([a-zA-Z]):[\\/](.*)$")


def wsl_to_windows_path(raw_path: str) -> str:
    """Convert /mnt/c/Users/... to C:\\Users\\... when running on Windows or targeting Windows Gemini."""
    m = _WSL_MNT_RE.match(raw_path.strip())
    if not m:
        return raw_path
    drive = m.group(1).upper()
    rest = (m.group(2) or "").replace("/", "\\")
    return f"{drive}:\\{rest}" if rest else f"{drive}:\\"


def windows_to_wsl_path(raw_path: str) -> str:
    """Convert C:\\Users\\... to /mnt/c/Users/... for WSL callers."""
    m = _WIN_DRIVE_RE.match(raw_path.strip())
    if not m:
        return raw_path
    drive = m.group(1).lower()
    rest = m.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def normalize_project_dir(raw_path: str) -> Path:
    """Resolve project directory, auto-translating WSL /mnt/<drive> paths on Windows."""
    cleaned = raw_path.strip()
    if IS_WINDOWS and _WSL_MNT_RE.match(cleaned):
        cleaned = wsl_to_windows_path(cleaned)
    return Path(cleaned).expanduser().resolve()


def format_for_gemini_app(path: Path) -> str:
    """Format a path as Windows-style when targeting Windows Gemini Desktop."""
    text = str(path)
    if _WSL_MNT_RE.match(text):
        return wsl_to_windows_path(text)
    return text


def is_pid_alive(pid: int) -> bool:
    """Cross-platform check whether a process ID is still running."""
    if pid <= 0:
        return False
    if IS_WINDOWS:
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout_sec: float = 30.0) -> Iterator[None]:
    """Cross-platform advisory exclusive file lock (msvcrt on Windows, fcntl on POSIX)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    deadline = time.monotonic() + max(0.1, timeout_sec)
    acquired = False
    try:
        while True:
            try:
                if IS_WINDOWS:
                    import msvcrt

                    fh.seek(0)
                    if fh.tell() == 0:
                        fh.write(b"0")
                        fh.flush()
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if IS_WINDOWS:
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
