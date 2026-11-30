"""Configuration, thread-safe history persistence, cache pruning, and single-instance lock."""

from __future__ import annotations

import ctypes
import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Optional


def get_app_data_dir() -> Path:
    """Return a persistent per-user directory for config, history, and cache."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home())
        app_dir = Path(base) / "IntroPrepender"
    else:
        app_dir = Path.home() / ".config" / "IntroPrepender"
    app_dir.mkdir(parents=True, exist_ok=True)
    return app_dir


def _atomic_write_text(target: Path, content: str) -> None:
    """Atomically write UTF-8 text via a temporary file in the same directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def prune_cache(cache_dir: Path, max_files: int = 10) -> None:
    """Keep only the newest cached normalized intro files."""
    if not cache_dir.is_dir():
        return
    files = sorted(
        (p for p in cache_dir.iterdir() if p.is_file() and p.name.startswith("intro_")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in files[max_files:]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass


class SingleInstanceLock:
    """Prevents launching multiple conflicting instances of the app."""

    def __init__(self, name: str = "IntroPrepender_SingleInstance_Mutex") -> None:
        self.name = name
        self._handle = None
        self._lock_file = None

    def acquire(self) -> bool:
        if os.name == "nt":
            kernel32 = ctypes.windll.kernel32
            ERROR_ALREADY_EXISTS = 183
            handle = kernel32.CreateMutexW(None, False, f"Local\\{self.name}")
            if not handle:
                return True
            if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return False
            self._handle = handle
            return True

        # POSIX fallback for tests/dev
        import fcntl

        lock_path = get_app_data_dir() / f"{self.name}.lock"
        fh = open(lock_path, "w", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_file = fh
            return True
        except OSError:
            fh.close()
            return False

    def release(self) -> None:
        if os.name == "nt" and self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        if self._lock_file:
            try:
                self._lock_file.close()
            except Exception:
                pass
            self._lock_file = None


@dataclass
class AppConfig:
    intro_path: str = ""
    watch_folder: str = ""
    output_folder: str = ""
    ignore_mkv: bool = False


class ConfigStore:
    """Loads and saves the 3 user paths and UI preferences atomically."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or (get_app_data_dir() / "config.json")
        self._lock = threading.RLock()

    def load(self) -> AppConfig:
        with self._lock:
            if not self.path.exists():
                return AppConfig()
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                return AppConfig(
                    intro_path=str(data.get("intro_path", "")),
                    watch_folder=str(data.get("watch_folder", "")),
                    output_folder=str(data.get("output_folder", "")),
                    ignore_mkv=bool(data.get("ignore_mkv", False)),
                )
            except Exception:
                return AppConfig()

    def save(self, config: AppConfig) -> None:
        with self._lock:
            _atomic_write_text(
                self.path,
                json.dumps(asdict(config), ensure_ascii=False, indent=2),
            )


class HistoryStore:
    """Thread-safe registry of processed and skipped files."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or (get_app_data_dir() / "history.json")
        self._lock = threading.RLock()
        self._records: Dict[str, Dict[str, str]] = {}
        self.load()

    @staticmethod
    def fingerprint(file_path: Path) -> str:
        """Build a stable key from normalized path, size, and mtime_ns."""
        stat = file_path.stat()
        norm = os.path.normcase(str(file_path.resolve()))
        return f"{norm}|{stat.st_size}|{stat.st_mtime_ns}"

    def load(self) -> None:
        with self._lock:
            if not self.path.exists():
                self._records = {}
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._records = raw
            except Exception:
                self._records = {}

    def save(self) -> None:
        with self._lock:
            _atomic_write_text(
                self.path,
                json.dumps(self._records, ensure_ascii=False, indent=2),
            )

    def is_handled(self, file_path: Path) -> bool:
        try:
            fp = self.fingerprint(file_path)
        except OSError:
            return False
        with self._lock:
            return fp in self._records

    def mark(self, file_path: Path, status: str, output_path: str = "") -> None:
        try:
            fp = self.fingerprint(file_path)
        except OSError:
            return
        with self._lock:
            self._records[fp] = {
                "source": str(file_path),
                "status": status,
                "output": output_path,
            }
            self.save()
