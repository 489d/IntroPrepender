"""Folder watcher that safely detects completed new videos without blocking on Read-Only files."""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Set

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from core.config import HistoryStore


VIDEO_EXTENSIONS: Set[str] = {
    ".mp4",
    ".mkv",
    ".mov",
    ".avi",
    ".flv",
    ".webm",
    ".ts",
    ".m4v",
    ".wmv",
}

IGNORED_SUFFIXES: Set[str] = {
    ".tmp",
    ".part",
    ".crdownload",
    ".download",
}


def is_video_file(path: Path, ignore_mkv: bool = False) -> bool:
    name_lower = path.name.lower()
    if name_lower.startswith(".") or ".processing." in name_lower:
        return False
    suffix = path.suffix.lower()
    if suffix in IGNORED_SUFFIXES:
        return False
    if ignore_mkv and suffix == ".mkv":
        return False
    return suffix in VIDEO_EXTENSIONS


def _is_file_unlocked(path: Path) -> bool:
    """Check whether another process still holds a write lock without hanging on Read-Only files."""
    try:
        st = path.stat()
    except OSError:
        return False

    # Read-Only files cannot be actively written by a recorder; verify readable only
    if not (st.st_mode & stat.S_IWRITE):
        try:
            with open(path, "rb"):
                return True
        except OSError:
            return False

    try:
        with open(path, "rb+"):
            return True
    except PermissionError:
        return False
    except OSError:
        return False


def wait_until_file_ready(
    path: Path,
    stop_event: threading.Event,
    stable_seconds: float = 2.5,
    poll_interval: float = 0.5,
    max_wait_seconds: float = 14400.0,
) -> bool:
    """Block until file stops growing (size & mtime stable) and is unlocked."""
    start = time.monotonic()
    last_sig: Optional[tuple[int, int]] = None
    stable_since: Optional[float] = None

    while not stop_event.is_set():
        if time.monotonic() - start > max_wait_seconds:
            return False
        if not path.is_file():
            return False
        try:
            st = path.stat()
            sig = (st.st_size, st.st_mtime_ns)
        except OSError:
            stop_event.wait(poll_interval)
            continue

        if st.st_size > 0 and sig == last_sig and _is_file_unlocked(path):
            if stable_since is None:
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= stable_seconds:
                return True
        else:
            last_sig = sig
            stable_since = None

        stop_event.wait(poll_interval)

    return False


class _VideoEventHandler(FileSystemEventHandler):
    def __init__(self, on_candidate: Callable[[Path], None]) -> None:
        super().__init__()
        self._on_candidate = on_candidate

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._on_candidate(Path(event.src_path))

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory and hasattr(event, "dest_path"):
            self._on_candidate(Path(event.dest_path))


class FolderWatcher:
    """Monitors a folder for NEW videos and passes them to a user-approval callback."""

    def __init__(
        self,
        watch_folder: Path,
        output_folder: Path,
        intro_path: Path,
        history: HistoryStore,
        on_video_ready: Callable[[Path], None],
        on_log: Callable[[str], None],
        stable_seconds: float = 2.5,
        ignore_mkv: bool = False,
    ) -> None:
        self.watch_folder = watch_folder.resolve()
        self.output_folder = output_folder.resolve()
        self.intro_path = intro_path.resolve()
        self.history = history
        self.on_video_ready = on_video_ready
        self.on_log = on_log
        self.stable_seconds = stable_seconds
        self.ignore_mkv = ignore_mkv

        self._observer: Optional[Observer] = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._initial_snapshot: Set[str] = set()
        self._in_flight: Set[str] = set()

    @staticmethod
    def _norm(path: Path) -> str:
        return os.path.normcase(str(path.resolve()))

    def _is_inside_output(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.output_folder)
            return True
        except ValueError:
            return False

    def start(self) -> None:
        self._stop_event.clear()
        self._initial_snapshot = set()
        for entry in self.watch_folder.iterdir():
            if entry.is_file():
                self._initial_snapshot.add(self._norm(entry))

        handler = _VideoEventHandler(self._handle_candidate)
        self._observer = Observer()
        self._observer.schedule(handler, str(self.watch_folder), recursive=False)
        self._observer.start()
        mkv_note = " (MKV игнорируются)" if self.ignore_mkv else ""
        self.on_log(
            f"Мониторинг запущен: {self.watch_folder}{mkv_note} "
            f"(проигнорировано старых файлов: {len(self._initial_snapshot)})"
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=3.0)
            self._observer = None
        self.on_log("Мониторинг остановлен.")

    def _handle_candidate(self, path: Path) -> None:
        if not is_video_file(path, ignore_mkv=self.ignore_mkv):
            return
        try:
            resolved = path.resolve()
        except OSError:
            return

        if resolved == self.intro_path or self._is_inside_output(resolved):
            return

        key = self._norm(resolved)
        with self._lock:
            if key in self._initial_snapshot or key in self._in_flight:
                return
            self._in_flight.add(key)

        threading.Thread(
            target=self._wait_and_notify,
            args=(resolved, key),
            daemon=True,
        ).start()

    def _wait_and_notify(self, path: Path, key: str) -> None:
        try:
            self.on_log(f"Обнаружен новый файл: {path.name}. Ждём завершения записи...")
            ready = wait_until_file_ready(
                path,
                stop_event=self._stop_event,
                stable_seconds=self.stable_seconds,
            )
            if not ready:
                return

            if self.history.is_handled(path):
                self.on_log(f"Пропущен (уже в истории): {path.name}")
                return

            self.on_log(f"Файл готов и ждёт вашего подтверждения: {path.name}")
            self.on_video_ready(path)
        finally:
            with self._lock:
                self._in_flight.discard(key)
