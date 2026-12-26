"""Native OS file and folder dialogs via tkinter (run off the event loop)."""

import os
import sys
from typing import List

from core.models import SUBTITLE_EXTENSIONS, VIDEO_EXTENSIONS


def _enable_windows_dpi_awareness() -> None:
    """Enable Per-Monitor V2 DPI awareness so native dialogs render sharply."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        user32 = ctypes.windll.user32
        shcore = ctypes.windll.shcore

        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        # Per-Monitor V2 fixes both blurry bitmap scaling and heavy/chunky fonts
        # in Windows common file dialogs at 125%+ scaling.
        per_monitor_v2 = ctypes.c_void_p(-4)
        try:
            user32.SetProcessDpiAwarenessContext(per_monitor_v2)
        except Exception:
            try:
                shcore.SetProcessDpiAwareness(2)
            except Exception:
                try:
                    shcore.SetProcessDpiAwareness(1)
                except Exception:
                    user32.SetProcessDPIAware()

        # Also apply at the thread level because run.io_bound runs on a worker thread.
        try:
            user32.SetThreadDpiAwarenessContext(per_monitor_v2)
        except Exception:
            pass
    except Exception:
        pass


def _create_hidden_root():
    _enable_windows_dpi_awareness()
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    # Keep the dialog above the browser window on Windows.
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    return root


def pick_video_files(initial_dir: str = "") -> List[str]:
    """Open a native multi-file dialog filtered to supported video extensions."""
    from tkinter import filedialog

    patterns = " ".join(f"*{ext}" for ext in VIDEO_EXTENSIONS)
    root = _create_hidden_root()
    try:
        paths = filedialog.askopenfilenames(
            parent=root,
            title="選擇影片檔案 (可多選)",
            initialdir=initial_dir if initial_dir and os.path.isdir(initial_dir) else None,
            filetypes=[("影片檔案", patterns), ("所有檔案", "*.*")],
        )
        return list(paths)
    finally:
        root.destroy()


def pick_iso_file(initial_dir: str = "") -> str:
    """Open a native single-file dialog filtered to ISO disc images."""
    from tkinter import filedialog

    root = _create_hidden_root()
    try:
        path = filedialog.askopenfilename(
            parent=root,
            title="選擇藍光 / 光碟 ISO 映像檔",
            initialdir=initial_dir if initial_dir and os.path.isdir(initial_dir) else None,
            filetypes=[("ISO 映像檔", "*.iso"), ("所有檔案", "*.*")],
        )
        return path or ""
    finally:
        root.destroy()


def pick_subtitle_file(initial_dir: str = "") -> str:
    """Open a native single-file dialog filtered to supported subtitle files."""
    from tkinter import filedialog

    patterns = " ".join(f"*{ext}" for ext in SUBTITLE_EXTENSIONS)
    root = _create_hidden_root()
    try:
        path = filedialog.askopenfilename(
            parent=root,
            title="選擇外掛字幕檔",
            initialdir=initial_dir if initial_dir and os.path.isdir(initial_dir) else None,
            filetypes=[("字幕檔案", patterns), ("所有檔案", "*.*")],
        )
        return path or ""
    finally:
        root.destroy()


def pick_folder(title: str = "選擇資料夾", initial_dir: str = "") -> str:
    """Open a native folder selection dialog."""
    from tkinter import filedialog

    root = _create_hidden_root()
    try:
        path = filedialog.askdirectory(
            parent=root,
            title=title,
            initialdir=initial_dir if initial_dir and os.path.isdir(initial_dir) else None,
        )
        return path or ""
    finally:
        root.destroy()


def pick_save_log_path(default_dir: str, default_name: str) -> str:
    """Open a native save-file dialog for exporting UTF-8 logs."""
    from tkinter import filedialog

    root = _create_hidden_root()
    try:
        path = filedialog.asksaveasfilename(
            parent=root,
            title="匯出執行日誌",
            initialdir=default_dir if default_dir and os.path.isdir(default_dir) else os.path.expanduser("~"),
            initialfile=default_name,
            defaultextension=".txt",
            filetypes=[("文字檔", "*.txt"), ("所有檔案", "*.*")],
        )
        return path or ""
    finally:
        root.destroy()
