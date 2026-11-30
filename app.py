"""IntroPrepender — Release-grade light-mode Windows 10/11 GUI (CustomTkinter)."""

from __future__ import annotations

import ctypes
import datetime
import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Dict, List, Optional, Tuple

import customtkinter as ctk

from core.config import (
    AppConfig,
    ConfigStore,
    HistoryStore,
    SingleInstanceLock,
    get_app_data_dir,
)
from core.ffmpeg_processor import (
    ProcessingCancelledError,
    download_ffmpeg_windows,
    find_binary,
    prepend_intro,
    terminate_active_ffmpeg,
)
from core.watcher import FolderWatcher


# --- Light Fluent-inspired Palette ---
BG_WINDOW = "#F4F6F8"
BG_CARD = "#FFFFFF"
BG_INPUT = "#F8FAFC"
BG_INPUT_DISABLED = "#F1F5F9"
BORDER_CARD = "#E2E8F0"
BORDER_INPUT = "#CBD5E1"

TEXT_PRIMARY = "#111827"
TEXT_SECONDARY = "#64748B"
TEXT_MUTED = "#94A3B8"

ACCENT = "#2563EB"
ACCENT_HOVER = "#1D4ED8"

BTN_NEUTRAL = "#F1F5F9"
BTN_NEUTRAL_HOVER = "#E2E8F0"
BTN_NEUTRAL_TEXT = "#1E293B"

DANGER_BG = "#FEE2E2"
DANGER_HOVER = "#FECACA"
DANGER_TEXT = "#B91C1C"

PILL_IDLE = ("#E2E8F0", "#334155")
PILL_ACTIVE = ("#DCFCE7", "#15803D")
PILL_BUSY = ("#DBEAFE", "#1D4ED8")
PILL_ERROR = ("#FEE2E2", "#B91C1C")


def _flash_taskbar_windows(root: ctk.CTk) -> None:
    """Subtly flash taskbar icon on Windows without stealing focus."""
    if os.name != "nt":
        return
    try:
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        if hwnd:
            ctypes.windll.user32.FlashWindow(hwnd, True)
    except Exception:
        pass


def _show_already_running_notice() -> None:
    """Show instant native Windows alert without spinning up Tcl/Tk."""
    if os.name == "nt":
        try:
            MB_ICONINFORMATION = 0x40
            ctypes.windll.user32.MessageBoxW(
                0,
                "Приложение IntroPrepender уже запущено.",
                "IntroPrepender",
                MB_ICONINFORMATION,
            )
            return
        except Exception:
            pass
    tmp_root = tk.Tk()
    tmp_root.withdraw()
    messagebox.showinfo("IntroPrepender", "Приложение IntroPrepender уже запущено.")
    tmp_root.destroy()


def _format_size(num_bytes: int) -> str:
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} ГБ"
    return f"{mb:.1f} МБ"


class NonBlockingPrompt(ctk.CTkToplevel):
    """Auto-sizing non-modal notification dialog bound to an item_id."""

    def __init__(
        self,
        parent: ctk.CTk,
        video_name: str,
        size_str: str,
        offset_index: int,
        on_start: Callable[[], None],
        on_defer: Callable[[], None],
        on_skip: Callable[[], None],
        on_closed: Callable[[], None],
    ) -> None:
        super().__init__(parent)
        self.title("Новое видео")
        self.resizable(False, False)
        self.configure(fg_color=BG_WINDOW)
        self.attributes("-topmost", True)
        self._on_closed = on_closed

        # Position only — let Tk compute height dynamically so long names & High-DPI never clip buttons
        shift = (offset_index % 6) * 28
        self.geometry(f"+{120 + shift}+{120 + shift}")

        card = ctk.CTkFrame(
            self,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )
        card.pack(fill="both", expand=True, padx=12, pady=12)

        ctk.CTkLabel(
            card,
            text="В папке появилось новое видео",
            font=("Segoe UI", 12),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w", padx=16, pady=(14, 2))

        ctk.CTkLabel(
            card,
            text=f"{video_name}  ({size_str})",
            font=("Segoe UI", 14, "bold"),
            text_color=TEXT_PRIMARY,
            wraplength=390,
            justify="left",
        ).pack(anchor="w", padx=16, pady=(0, 14))

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.pack(fill="x", padx=16, pady=(0, 14))

        ctk.CTkButton(
            btns,
            text="Склеить сейчас",
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            text_color="#FFFFFF",
            font=("Segoe UI", 12, "bold"),
            height=34,
            corner_radius=8,
            command=lambda: self._finish(on_start),
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btns,
            text="Отложить",
            fg_color=BTN_NEUTRAL,
            hover_color=BTN_NEUTRAL_HOVER,
            text_color=BTN_NEUTRAL_TEXT,
            font=("Segoe UI", 12),
            height=34,
            width=96,
            corner_radius=8,
            command=lambda: self._finish(on_defer),
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            btns,
            text="Пропустить",
            fg_color="transparent",
            hover_color=BTN_NEUTRAL,
            text_color=TEXT_SECONDARY,
            font=("Segoe UI", 12),
            height=34,
            width=92,
            corner_radius=8,
            command=lambda: self._finish(on_skip),
        ).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", lambda: self._finish(on_defer))

    def _finish(self, callback: Callable[[], None]) -> None:
        try:
            callback()
        finally:
            self.safe_close()

    def safe_close(self) -> None:
        try:
            self._on_closed()
        finally:
            if self.winfo_exists():
                self.destroy()


class IntroPrependerApp:
    def __init__(self, root: ctk.CTk) -> None:
        self.root = root
        self.root.title("IntroPrepender — Авто-интро для видео")
        self.root.geometry("920x740")
        self.root.minsize(800, 620)
        self.root.configure(fg_color=BG_WINDOW)

        self._closing = False
        self.config_store = ConfigStore()
        self.history_store = HistoryStore()
        self.cache_dir = get_app_data_dir() / "cache"

        self.watcher: Optional[FolderWatcher] = None
        self.is_monitoring = False
        self.cancel_event = threading.Event()
        self.is_processing = False

        self.pending_items: Dict[str, Path] = {}
        self.active_prompts: Dict[str, NonBlockingPrompt] = {}
        self._path_entries: List[ctk.CTkEntry] = []
        self._path_buttons: List[ctk.CTkButton] = []

        # Immutable job tuples passed from main thread: (item_id, video_path, intro_path, output_folder)
        self.approved_queue: "queue.Queue[Tuple[str, Path, Path, Path]]" = queue.Queue()

        self._initial_cfg = self.config_store.load()
        self.ignore_mkv_var = tk.BooleanVar(value=self._initial_cfg.ignore_mkv)
        # Monitoring always starts OFF so nothing runs without explicit user approval
        self.monitor_enabled_var = tk.BooleanVar(value=False)

        self._configure_treeview_style()
        self._build_ui()
        self._set_status_pill("●  Ручной режим", PILL_IDLE)
        self.root.after(200, self._check_ffmpeg_on_startup)

        self.worker_thread = threading.Thread(target=self._processing_worker, daemon=True)
        self.worker_thread.start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _ui_call(self, fn: Callable[[], None]) -> None:
        """Safely marshal a UI update from any background thread without crashing on shutdown."""
        if self._closing:
            return

        def _guarded() -> None:
            if self._closing:
                return
            try:
                if self.root.winfo_exists():
                    fn()
            except Exception:
                pass

        try:
            self.root.after(0, _guarded)
        except Exception:
            pass

    def _dpi_scale(self) -> float:
        try:
            return max(1.0, float(self.root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            return 1.0

    @staticmethod
    def _set_entry(entry: ctk.CTkEntry, value: str) -> None:
        prev_state = str(entry.cget("state"))
        if prev_state == "disabled":
            entry.configure(state="normal")
        entry.delete(0, "end")
        if value:
            entry.insert(0, value)
        if prev_state == "disabled":
            entry.configure(state="disabled")

    @staticmethod
    def _get_entry(entry: ctk.CTkEntry) -> str:
        return entry.get().strip()

    def _configure_treeview_style(self) -> None:
        scale = self._dpi_scale()
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure(
            "Clean.Treeview",
            background=BG_CARD,
            foreground=TEXT_PRIMARY,
            fieldbackground=BG_CARD,
            borderwidth=0,
            relief="flat",
            rowheight=int(30 * scale),
            font=("Segoe UI", 10),
        )
        style.map(
            "Clean.Treeview",
            background=[("selected", "#EFF6FF")],
            foreground=[("selected", ACCENT_HOVER)],
        )
        style.configure(
            "Clean.Treeview.Heading",
            background=BG_INPUT,
            foreground=TEXT_SECONDARY,
            borderwidth=0,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padding=(8, 6),
        )
        style.map(
            "Clean.Treeview.Heading",
            background=[("active", "#E2E8F0")],
        )
        style.layout("Clean.Treeview", [("Clean.Treeview.treearea", {"sticky": "nswe"})])

    def _build_ui(self) -> None:
        scale = self._dpi_scale()
        outer = ctk.CTkFrame(self.root, fg_color=BG_WINDOW)
        outer.pack(fill="both", expand=True, padx=18, pady=16)

        # --- Header ---
        header = ctk.CTkFrame(outer, fg_color="transparent")
        header.pack(fill="x", pady=(0, 12))

        title_col = ctk.CTkFrame(header, fg_color="transparent")
        title_col.pack(side="left")
        ctk.CTkLabel(
            title_col,
            text="IntroPrepender",
            font=("Segoe UI", 20, "bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")
        ctk.CTkLabel(
            title_col,
            text="Подстановка интро в начало видео с подтверждением каждого ролика",
            font=("Segoe UI", 12),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w")

        self.status_pill = ctk.CTkFrame(header, fg_color=PILL_IDLE[0], corner_radius=999, height=30)
        self.status_pill.pack(side="right", anchor="center")
        self.status_pill_label = ctk.CTkLabel(
            self.status_pill,
            text="●  Ручной режим",
            font=("Segoe UI", 12, "bold"),
            text_color=PILL_IDLE[1],
        )
        self.status_pill_label.pack(padx=14, pady=5)

        # --- Card 1: 3 Paths (no textvariable so CustomTkinter placeholder_text works cleanly!) ---
        paths_card = ctk.CTkFrame(
            outer,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )
        paths_card.pack(fill="x", pady=(0, 10))
        paths_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            paths_card,
            text="Настройки путей",
            font=("Segoe UI", 13, "bold"),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(12, 6))
        ctk.CTkLabel(
            paths_card,
            text="Сохраняются автоматически",
            font=("Segoe UI", 11),
            text_color=TEXT_MUTED,
        ).grid(row=0, column=2, sticky="e", padx=16, pady=(12, 6))

        self.intro_entry = self._add_path_row(
            paths_card,
            row=1,
            label="Видео-интро",
            initial_value=self._initial_cfg.intro_path,
            placeholder=r"Например: C:\Users\kiril\Videos\intro.mp4",
            browse_cmd=self._browse_intro,
        )
        self.watch_entry = self._add_path_row(
            paths_card,
            row=2,
            label="Папка мониторинга",
            initial_value=self._initial_cfg.watch_folder,
            placeholder="Папка, куда OBS или рекордер сохраняет новые ролики",
            browse_cmd=self._browse_watch,
        )
        self.output_entry = self._add_path_row(
            paths_card,
            row=3,
            label="Папка для готовых",
            initial_value=self._initial_cfg.output_folder,
            placeholder="Отдельная папка для склеенных видео",
            browse_cmd=self._browse_output,
            bottom_pad=14,
        )

        # --- Card 2: Mode Switch & Manual Action ---
        mode_card = ctk.CTkFrame(
            outer,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )
        mode_card.pack(fill="x", pady=(0, 10))

        mode_top = ctk.CTkFrame(mode_card, fg_color="transparent")
        mode_top.pack(fill="x", padx=16, pady=(12, 6))

        left_mode = ctk.CTkFrame(mode_top, fg_color="transparent")
        left_mode.pack(side="left", fill="x", expand=True)

        self.monitor_switch = ctk.CTkSwitch(
            left_mode,
            text="Мониторить выбранную папку",
            variable=self.monitor_enabled_var,
            command=self._on_monitor_toggle,
            font=("Segoe UI", 13, "bold"),
            text_color=TEXT_PRIMARY,
            progress_color=ACCENT,
            button_color="#FFFFFF",
            button_hover_color="#F8FAFC",
            fg_color="#CBD5E1",
        )
        self.monitor_switch.pack(anchor="w")

        self.mode_hint_label = ctk.CTkLabel(
            left_mode,
            text="Ручной режим: папка не отслеживается, выбирайте ролики кнопкой справа",
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
        )
        self.mode_hint_label.pack(anchor="w", pady=(3, 0))

        self.manual_btn = ctk.CTkButton(
            mode_top,
            text="＋  Выбрать видео вручную",
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            text_color="#FFFFFF",
            font=("Segoe UI", 12, "bold"),
            height=36,
            corner_radius=8,
            command=self._pick_manual_videos,
        )
        self.manual_btn.pack(side="right", padx=(12, 0))

        self.ignore_mkv_chk = ctk.CTkCheckBox(
            mode_card,
            text="Игнорировать .mkv при мониторинге (для OBS с авто-ремуксом в MP4)",
            variable=self.ignore_mkv_var,
            command=self._on_ignore_mkv_changed,
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            border_color=BORDER_INPUT,
            checkbox_width=18,
            checkbox_height=18,
            corner_radius=5,
        )
        self.ignore_mkv_chk.pack(anchor="w", padx=16, pady=(2, 12))

        # --- Resizable Split: Queue (top) + Event Log (bottom, DPI-scaled) ---
        self.paned = tk.PanedWindow(
            outer,
            orient=tk.VERTICAL,
            bg=BG_WINDOW,
            sashwidth=int(8 * scale),
            sashrelief="flat",
            bd=0,
            opaqueresize=True,
        )
        self.paned.pack(fill="both", expand=True)

        # --- Top Pane: Card 3 (Queue) ---
        queue_card = ctk.CTkFrame(
            self.paned,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )

        q_header = ctk.CTkFrame(queue_card, fg_color="transparent")
        q_header.pack(fill="x", padx=16, pady=(12, 6))
        ctk.CTkLabel(
            q_header,
            text="Очередь видео",
            font=("Segoe UI", 13, "bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")
        ctk.CTkLabel(
            q_header,
            text="Склейка запускается только после вашего подтверждения",
            font=("Segoe UI", 11),
            text_color=TEXT_MUTED,
        ).pack(side="right")

        self.table_wrap = ctk.CTkFrame(
            queue_card,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=8,
        )
        self.table_wrap.pack(fill="both", expand=True, padx=16, pady=(0, 10))

        columns = ("name", "size", "detected", "state")
        self.tree = ttk.Treeview(
            self.table_wrap,
            columns=columns,
            show="headings",
            style="Clean.Treeview",
            height=5,
        )
        self.tree.heading("name", text="Файл", anchor="w")
        self.tree.heading("size", text="Размер", anchor="e")
        self.tree.heading("detected", text="Добавлен", anchor="center")
        self.tree.heading("state", text="Состояние", anchor="w")

        self.tree.column("name", width=int(360 * scale), anchor="w")
        self.tree.column("size", width=int(95 * scale), anchor="e")
        self.tree.column("detected", width=int(100 * scale), anchor="center")
        self.tree.column("state", width=int(230 * scale), anchor="w")
        self.tree.bind("<Delete>", lambda _e: self._skip_selected())

        tree_scroll = ctk.CTkScrollbar(self.table_wrap, orientation="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(2, 0), pady=2)
        tree_scroll.pack(side="right", fill="y", padx=2, pady=2)

        self.empty_label = ctk.CTkLabel(
            self.table_wrap,
            text="Видео в очереди пока нет\nВключите мониторинг папки или выберите ролики вручную",
            font=("Segoe UI", 12),
            text_color=TEXT_MUTED,
            fg_color=BG_CARD,
            justify="center",
        )
        self.table_wrap.bind("<Configure>", lambda _e: self._update_empty_state())

        # Queue action bar + progress
        actions = ctk.CTkFrame(queue_card, fg_color="transparent")
        actions.pack(fill="x", padx=16, pady=(0, 12))

        ctk.CTkButton(
            actions,
            text="Склеить выбранное",
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            text_color="#FFFFFF",
            font=("Segoe UI", 12, "bold"),
            height=34,
            corner_radius=8,
            command=self._approve_selected,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            actions,
            text="Склеить все",
            fg_color=BTN_NEUTRAL,
            hover_color=BTN_NEUTRAL_HOVER,
            text_color=BTN_NEUTRAL_TEXT,
            font=("Segoe UI", 12),
            height=34,
            width=108,
            corner_radius=8,
            command=self._approve_all,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            actions,
            text="Пропустить",
            fg_color=BTN_NEUTRAL,
            hover_color=BTN_NEUTRAL_HOVER,
            text_color=BTN_NEUTRAL_TEXT,
            font=("Segoe UI", 12),
            height=34,
            width=104,
            corner_radius=8,
            command=self._skip_selected,
        ).pack(side="left", padx=(0, 8))

        self.cancel_btn = ctk.CTkButton(
            actions,
            text="Отменить",
            fg_color=DANGER_BG,
            hover_color=DANGER_HOVER,
            text_color=DANGER_TEXT,
            font=("Segoe UI", 12, "bold"),
            height=34,
            width=96,
            corner_radius=8,
            state="disabled",
            command=self._cancel_current,
        )
        self.cancel_btn.pack(side="left")

        self.progress_pct_label = ctk.CTkLabel(
            actions,
            text="",
            font=("Segoe UI", 12, "bold"),
            text_color=ACCENT,
            width=42,
            anchor="e",
        )
        self.progress_pct_label.pack(side="right")

        self.progress = ctk.CTkProgressBar(
            actions,
            width=160,
            height=10,
            corner_radius=5,
            fg_color="#E2E8F0",
            progress_color=ACCENT,
        )
        self.progress.set(0.0)
        self.progress.pack(side="right", padx=(0, 6))

        # --- Bottom Pane: Card 4 (Scrollable & Resizable Event Log, 4-5 lines default) ---
        log_card = ctk.CTkFrame(
            self.paned,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )

        log_header = ctk.CTkFrame(log_card, fg_color="transparent")
        log_header.pack(fill="x", padx=16, pady=(8, 4))
        ctk.CTkLabel(
            log_header,
            text="Журнал событий",
            font=("Segoe UI", 12, "bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")
        ctk.CTkLabel(
            log_header,
            text="↕ потяните верхний край, чтобы изменить высоту",
            font=("Segoe UI", 11),
            text_color=TEXT_MUTED,
        ).pack(side="right")

        self.log_text = ctk.CTkTextbox(
            log_card,
            fg_color=BG_INPUT,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=8,
            text_color="#334155",
            font=("Consolas", 11),
            wrap="word",
            height=96,
            state="disabled",
        )
        self.log_text.pack(fill="both", expand=True, padx=16, pady=(0, 10))

        self.paned.add(queue_card, minsize=int(185 * scale), stretch="always")
        self.paned.add(log_card, minsize=int(115 * scale), height=int(144 * scale), stretch="never")

    def _add_path_row(
        self,
        parent: ctk.CTkFrame,
        row: int,
        label: str,
        initial_value: str,
        placeholder: str,
        browse_cmd: Callable[[], None],
        bottom_pad: int = 6,
    ) -> ctk.CTkEntry:
        ctk.CTkLabel(
            parent,
            text=label,
            font=("Segoe UI", 12),
            text_color=TEXT_PRIMARY,
            width=140,
            anchor="w",
        ).grid(row=row, column=0, sticky="w", padx=(16, 8), pady=(4, bottom_pad))

        entry = ctk.CTkEntry(
            parent,
            placeholder_text=placeholder,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            border_width=1,
            text_color=TEXT_PRIMARY,
            placeholder_text_color=TEXT_MUTED,
            font=("Segoe UI", 12),
            height=34,
            corner_radius=8,
        )
        if initial_value:
            entry.insert(0, initial_value)
        entry.grid(row=row, column=1, sticky="ew", padx=(0, 8), pady=(4, bottom_pad))
        entry.bind("<FocusOut>", lambda _e: self._save_config())

        btn = ctk.CTkButton(
            parent,
            text="Обзор",
            fg_color=BTN_NEUTRAL,
            hover_color=BTN_NEUTRAL_HOVER,
            text_color=BTN_NEUTRAL_TEXT,
            font=("Segoe UI", 12),
            width=84,
            height=34,
            corner_radius=8,
            command=browse_cmd,
        )
        btn.grid(row=row, column=2, padx=(0, 16), pady=(4, bottom_pad))

        self._path_entries.append(entry)
        self._path_buttons.append(btn)
        return entry

    def _set_status_pill(self, text: str, theme: Tuple[str, str]) -> None:
        bg, fg = theme
        self.status_pill.configure(fg_color=bg)
        self.status_pill_label.configure(text=text, text_color=fg)

    def _update_empty_state(self) -> None:
        if len(self.tree.get_children()) > 0:
            self.empty_label.place_forget()
            return
        h = self.table_wrap.winfo_height()
        # Hide empty overlay if pane is dragged very small so it never overlaps column headers
        if h < int(90 * self._dpi_scale()):
            self.empty_label.place_forget()
            return
        header_h = int(34 * self._dpi_scale())
        center_y = header_h + (h - header_h) // 2
        self.empty_label.place(relx=0.5, y=center_y, anchor="center")

    def _set_path_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        bg = BG_INPUT if enabled else BG_INPUT_DISABLED
        for entry in self._path_entries:
            entry.configure(state=state, fg_color=bg)
        for btn in self._path_buttons:
            btn.configure(state=state)

    def _browse_intro(self) -> None:
        path = filedialog.askopenfilename(
            title="Выберите видео-интро",
            filetypes=[
                ("Видеофайлы", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v"),
                ("Все файлы", "*.*"),
            ],
        )
        if path:
            self._set_entry(self.intro_entry, path)
            self._save_config()

    def _browse_watch(self) -> None:
        path = filedialog.askdirectory(title="Выберите папку для мониторинга")
        if path:
            self._set_entry(self.watch_entry, path)
            self._save_config()

    def _browse_output(self) -> None:
        path = filedialog.askdirectory(title="Выберите папку для готовых видео")
        if path:
            self._set_entry(self.output_entry, path)
            self._save_config()

    def _on_ignore_mkv_changed(self) -> None:
        self._save_config()
        if self.watcher is not None:
            self.watcher.ignore_mkv = self.ignore_mkv_var.get()

    def _save_config(self) -> None:
        self.config_store.save(
            AppConfig(
                intro_path=self._get_entry(self.intro_entry),
                watch_folder=self._get_entry(self.watch_entry),
                output_folder=self._get_entry(self.output_entry),
                ignore_mkv=self.ignore_mkv_var.get(),
            )
        )

    def _log(self, message: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {message}\n"

        def append() -> None:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", line)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

        self._ui_call(append)

    def _check_ffmpeg_on_startup(self) -> None:
        ff = find_binary("ffmpeg")
        fp = find_binary("ffprobe")
        if ff and fp:
            self._log(f"FFmpeg готов: {ff}")
            return

        self._log("FFmpeg не найден на этом ПК.")
        if os.name == "nt":
            answer = messagebox.askyesno(
                "Первичная настройка FFmpeg",
                "Для склейки видео нужен FFmpeg (ffmpeg.exe и ffprobe.exe).\n\n"
                "Скачать и установить официальную сборку автоматически прямо сейчас?",
            )
            if answer:
                self._start_ffmpeg_download()

    def _start_ffmpeg_download(self) -> None:
        self._set_status_pill("●  Загрузка FFmpeg...", PILL_BUSY)
        self.progress.configure(mode="indeterminate")
        self.progress.start()

        def runner() -> None:
            try:
                ff, _fp = download_ffmpeg_windows(log=self._log)
                self._log(f"FFmpeg успешно установлен: {ff}")
                self._ui_call(lambda: self._set_status_pill("●  Ручной режим", PILL_IDLE))
            except Exception as exc:
                self._log(f"Ошибка автозагрузки FFmpeg: {exc}")
                self._ui_call(lambda: self._set_status_pill("●  Ошибка FFmpeg", PILL_ERROR))
                self._ui_call(
                    lambda: messagebox.showerror(
                        "Ошибка загрузки FFmpeg",
                        f"Не удалось скачать FFmpeg автоматически:\n{exc}",
                    )
                )
            finally:
                def reset_bar() -> None:
                    self.progress.stop()
                    self.progress.configure(mode="determinate")
                    self.progress.set(0.0)

                self._ui_call(reset_bar)

        threading.Thread(target=runner, daemon=True).start()

    def _validate_paths(self, require_watch: bool = True) -> Optional[tuple[Path, Optional[Path], Path]]:
        intro_raw = self._get_entry(self.intro_entry)
        watch_raw = self._get_entry(self.watch_entry)
        output_raw = self._get_entry(self.output_entry)

        intro = Path(intro_raw) if intro_raw else None
        watch = Path(watch_raw) if watch_raw else None
        output = Path(output_raw) if output_raw else None

        if intro is None or not intro.is_file():
            messagebox.showerror("Проверьте пути", "Укажите существующий файл видео-интро.")
            return None
        if require_watch and (watch is None or not watch.is_dir()):
            messagebox.showerror("Проверьте пути", "Укажите существующую папку для мониторинга.")
            return None
        if output is None or not output_raw:
            messagebox.showerror("Проверьте пути", "Укажите папку для сохранения готовых видео.")
            return None

        try:
            output.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("Проверьте пути", f"Не удалось создать папку вывода:\n{exc}")
            return None
        if watch is not None and watch.is_dir() and watch.resolve() == output.resolve():
            messagebox.showerror(
                "Проверьте пути",
                "Папка для готовых видео должна отличаться от папки мониторинга.",
            )
            return None

        return intro, watch, output

    def _on_monitor_toggle(self) -> None:
        if self.monitor_enabled_var.get():
            self._start_monitoring()
        else:
            self._stop_monitoring()

    def _start_monitoring(self) -> None:
        validated = self._validate_paths(require_watch=True)
        if not validated:
            self.monitor_enabled_var.set(False)
            return
        intro, watch, output = validated
        assert watch is not None
        self._save_config()

        self.watcher = FolderWatcher(
            watch_folder=watch,
            output_folder=output,
            intro_path=intro,
            history=self.history_store,
            on_video_ready=self._on_new_video_detected,
            on_log=self._log,
            ignore_mkv=self.ignore_mkv_var.get(),
        )
        try:
            self.watcher.start()
        except Exception as exc:
            messagebox.showerror("Ошибка запуска", f"Не удалось запустить мониторинг:\n{exc}")
            self.watcher = None
            self.monitor_enabled_var.set(False)
            return

        self.is_monitoring = True
        self._set_path_controls_enabled(False)
        self.mode_hint_label.configure(
            text="Активен мониторинг: при новом видео появится уведомление с запросом на склейку"
        )
        if not self.is_processing:
            self._set_status_pill("●  Мониторинг активен", PILL_ACTIVE)

    def _stop_monitoring(self) -> None:
        if self.watcher is not None:
            self.watcher.stop()
            self.watcher = None
        self.is_monitoring = False
        self._set_path_controls_enabled(True)
        self.mode_hint_label.configure(
            text="Ручной режим: папка не отслеживается, выбирайте ролики кнопкой справа"
        )
        if not self.is_processing:
            self._set_status_pill("●  Ручной режим", PILL_IDLE)

    def _close_prompt_for(self, item_id: str) -> None:
        prompt = self.active_prompts.pop(item_id, None)
        if prompt is not None and prompt.winfo_exists():
            prompt.destroy()

    def _add_video_to_queue(self, video_path: Path, state: str = "Ждёт подтверждения") -> Optional[str]:
        norm_new = os.path.normcase(str(video_path.resolve()))
        for existing_id, existing_path in self.pending_items.items():
            if os.path.normcase(str(existing_path.resolve())) == norm_new:
                return existing_id

        try:
            size_str = _format_size(video_path.stat().st_size)
        except OSError:
            size_str = "?"
        detected_str = datetime.datetime.now().strftime("%H:%M:%S")
        item_id = self.tree.insert(
            "",
            tk.END,
            values=(video_path.name, size_str, detected_str, state),
        )
        self.pending_items[item_id] = video_path.resolve()
        self._update_empty_state()
        return item_id

    def _pick_manual_videos(self) -> None:
        validated = self._validate_paths(require_watch=False)
        if not validated:
            return
        intro_path, _watch, output_folder = validated
        self._save_config()

        initial_dir = self._get_entry(self.watch_entry)
        if not initial_dir or not os.path.isdir(initial_dir):
            initial_dir = str(Path.home())

        paths = filedialog.askopenfilenames(
            title="Выберите видео для склейки с интро",
            initialdir=initial_dir,
            filetypes=[
                ("Видеофайлы", "*.mp4 *.mkv *.mov *.avi *.flv *.webm *.ts *.m4v *.wmv"),
                ("Все файлы", "*.*"),
            ],
        )
        if not paths:
            return

        intro_resolved = intro_path.resolve()
        added_ids: List[str] = []
        for raw in paths:
            p = Path(raw).resolve()
            if p == intro_resolved:
                self._log(f"Пропущен сам файл интро: {p.name}")
                continue
            item_id = self._add_video_to_queue(p, state="Добавлено вручную")
            if item_id:
                added_ids.append(item_id)
                self._log(f"Добавлено вручную: {p.name}")

        if not added_ids:
            return

        answer = messagebox.askyesno(
            "Подтверждение склейки",
            f"Выбрано файлов: {len(added_ids)}.\n\nЗапустить склейку с интро прямо сейчас?",
        )
        if answer:
            for item_id in added_ids:
                self._enqueue_item(item_id, intro_path, output_folder)

    def _on_new_video_detected(self, video_path: Path) -> None:
        def notify_non_blocking() -> None:
            if not self.is_monitoring:
                return
            item_id = self._add_video_to_queue(video_path, state="Ждёт подтверждения")
            if not item_id or item_id in self.active_prompts:
                return

            try:
                size_str = _format_size(video_path.stat().st_size)
            except OSError:
                size_str = "?"

            self.root.bell()
            _flash_taskbar_windows(self.root)

            def on_start() -> None:
                validated = self._validate_paths(require_watch=False)
                if validated:
                    self._enqueue_item(item_id, validated[0], validated[2])

            def on_defer() -> None:
                if self.tree.exists(item_id):
                    cur_vals = list(self.tree.item(item_id, "values"))
                    if cur_vals and cur_vals[3] not in {"В очереди на склейку", "Склеивается..."}:
                        self._set_item_state(item_id, "Отложено")
                        self._log(f"Склейка отложена: {video_path.name}")

            prompt = NonBlockingPrompt(
                parent=self.root,
                video_name=video_path.name,
                size_str=size_str,
                offset_index=len(self.active_prompts),
                on_start=on_start,
                on_defer=on_defer,
                on_skip=lambda: self._skip_item(item_id),
                on_closed=lambda: self.active_prompts.pop(item_id, None),
            )
            self.active_prompts[item_id] = prompt

        self._ui_call(notify_non_blocking)

    def _enqueue_item(self, item_id: str, intro_path: Path, output_folder: Path) -> None:
        self._close_prompt_for(item_id)
        video_path = self.pending_items.get(item_id)
        if not video_path or not self.tree.exists(item_id):
            return
        cur_vals = list(self.tree.item(item_id, "values"))
        if cur_vals and cur_vals[3] in {"В очереди на склейку", "Склеивается..."}:
            return
        cur_vals[3] = "В очереди на склейку"
        self.tree.item(item_id, values=cur_vals)
        self.approved_queue.put((item_id, video_path, intro_path, output_folder))

    def _approve_selected(self) -> None:
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("Выбор файла", "Выберите хотя бы одно видео в таблице.")
            return
        validated = self._validate_paths(require_watch=False)
        if not validated:
            return
        intro_path, _watch, output_folder = validated
        for item_id in selected:
            self._enqueue_item(item_id, intro_path, output_folder)

    def _approve_all(self) -> None:
        items: List[str] = list(self.pending_items.keys())
        if not items:
            messagebox.showinfo("Очередь пуста", "Нет видео в очереди.")
            return
        validated = self._validate_paths(require_watch=False)
        if not validated:
            return
        intro_path, _watch, output_folder = validated
        for item_id in items:
            self._enqueue_item(item_id, intro_path, output_folder)

    def _skip_item(self, item_id: str) -> None:
        self._close_prompt_for(item_id)
        if self.tree.exists(item_id):
            cur_vals = list(self.tree.item(item_id, "values"))
            if cur_vals and cur_vals[3] == "Склеивается...":
                messagebox.showinfo("Идёт обработка", "Сначала нажмите «Отменить».")
                return
            self.tree.delete(item_id)
            self._update_empty_state()
        video_path = self.pending_items.pop(item_id, None)
        if video_path:
            self.history_store.mark(video_path, status="skipped")
            self._log(f"Пропущено пользователем: {video_path.name}")

    def _skip_selected(self) -> None:
        for item_id in self.tree.selection():
            self._skip_item(item_id)

    def _cancel_current(self) -> None:
        if self.is_processing:
            self.cancel_event.set()
            self._log("Запрошена отмена текущей склейки...")

    def _update_progress(self, pct: float) -> None:
        def apply() -> None:
            self.progress.set(max(0.0, min(1.0, pct / 100.0)))
            self.progress_pct_label.configure(text=f"{int(pct)}%")
            self._set_status_pill(f"●  Склейка {int(pct)}%", PILL_BUSY)

        self._ui_call(apply)

    def _processing_worker(self) -> None:
        while True:
            item_id, video_path, intro_path, output_folder = self.approved_queue.get()
            if self._closing:
                self.approved_queue.task_done()
                return
            self.cancel_event.clear()
            self.is_processing = True
            self._ui_call(lambda: self.cancel_btn.configure(state="normal"))
            self._update_progress(0.0)
            try:
                self._set_item_state(item_id, "Склеивается...")

                out_file, mode = prepend_intro(
                    intro_path=intro_path,
                    main_path=video_path,
                    output_folder=output_folder,
                    cache_dir=self.cache_dir,
                    log=self._log,
                    progress_cb=self._update_progress,
                    cancel_event=self.cancel_event,
                )
                self.history_store.mark(video_path, status="processed", output_path=str(out_file))
                mode_labels = {
                    "fast_copy": "быстрая склейка",
                    "smart_intro_copy": "подгонка интро + копирование",
                    "full_reencode": "полная пересборка CPU",
                }
                label = mode_labels.get(mode, f"пересборка GPU ({mode.split(':', 1)[-1]})")
                self._log(f"ГОТОВО ({label}): {out_file}")
                self._remove_item(item_id)
            except ProcessingCancelledError:
                self._log(f"Склейка отменена пользователем: {video_path.name}")
                self._set_item_state(item_id, "Отменено")
            except Exception as exc:
                self._log(f"ОШИБКА при обработке {video_path.name}: {exc}")
                self._set_item_state(item_id, "Ошибка (см. журнал)")
            finally:
                self.is_processing = False

                def reset_ui() -> None:
                    self.cancel_btn.configure(state="disabled")
                    self.progress.set(0.0)
                    self.progress_pct_label.configure(text="")
                    if self.is_monitoring:
                        self._set_status_pill("●  Мониторинг активен", PILL_ACTIVE)
                    else:
                        self._set_status_pill("●  Ручной режим", PILL_IDLE)

                self._ui_call(reset_ui)
                self.approved_queue.task_done()

    def _set_item_state(self, item_id: str, state_text: str) -> None:
        def update() -> None:
            if self.tree.exists(item_id):
                vals = list(self.tree.item(item_id, "values"))
                if len(vals) >= 4:
                    vals[3] = state_text
                    self.tree.item(item_id, values=vals)

        self._ui_call(update)

    def _remove_item(self, item_id: str) -> None:
        def remove() -> None:
            self._close_prompt_for(item_id)
            self.pending_items.pop(item_id, None)
            if self.tree.exists(item_id):
                self.tree.delete(item_id)
            self._update_empty_state()

        self._ui_call(remove)

    def _on_close(self) -> None:
        if self.is_processing:
            if not messagebox.askyesno(
                "Идёт склейка",
                "Сейчас выполняется склейка видео. Остановить процесс и закрыть программу?",
            ):
                return
        self._closing = True
        self.cancel_event.set()
        terminate_active_ffmpeg(timeout=2.0)
        self._save_config()
        if self.watcher is not None:
            self.watcher.stop()
        for item_id in list(self.active_prompts.keys()):
            self._close_prompt_for(item_id)
        self.root.destroy()


def main() -> None:
    lock = SingleInstanceLock()
    if not lock.acquire():
        _show_already_running_notice()
        return

    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("blue")

    try:
        root = ctk.CTk()
        IntroPrependerApp(root)
        root.mainloop()
    finally:
        terminate_active_ffmpeg(timeout=1.5)
        lock.release()


if __name__ == "__main__":
    main()
