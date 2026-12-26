"""Application entry point (NiceGUI 4-step wizard web UI)."""

import asyncio
import multiprocessing
import os
import socket
import sys
from pathlib import Path
from typing import Optional, Set

from nicegui import Client, app, native, ui

from core.batch_manager import BatchManager
from core.preview import PreviewRegistry
from core.settings import load_settings
from ui.app import create_app
from ui.preview_routes import register_preview_routes

FAVICON_PATH = Path(__file__).resolve().parent / "ui" / "assets" / "logo.svg"
SHUTDOWN_GRACE_SECONDS = 3.0


def _ensure_std_streams() -> None:
    """Guard against None stdout/stderr in windowed (console=False) PyInstaller builds."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _select_port(preferred: int = 8080) -> int:
    """Use the preferred local port when bindable, otherwise pick an open port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            return native.find_open_port()


def main() -> None:
    """Launch the Video Converter NiceGUI server in the local browser."""
    _ensure_std_streams()
    manager = BatchManager()
    preview_registry = PreviewRegistry()
    register_preview_routes(preview_registry)
    create_app(manager, preview_registry)

    active_clients: Set[str] = set()
    shutdown_task: Optional[asyncio.Task] = None
    has_ever_connected = False

    def _cancel_pending_shutdown() -> None:
        nonlocal shutdown_task
        if shutdown_task and not shutdown_task.done():
            shutdown_task.cancel()
        shutdown_task = None

    async def _delayed_shutdown() -> None:
        try:
            await asyncio.sleep(SHUTDOWN_GRACE_SECONDS)
            if not active_clients:
                manager.shutdown()
                preview_registry.clear()
                app.shutdown()
        except asyncio.CancelledError:
            pass

    def _on_connect(client: Client) -> None:
        nonlocal has_ever_connected
        has_ever_connected = True
        active_clients.add(client.id)
        _cancel_pending_shutdown()

    def _on_disconnect(client: Client) -> None:
        nonlocal shutdown_task
        active_clients.discard(client.id)
        if has_ever_connected and not active_clients:
            _cancel_pending_shutdown()
            shutdown_task = asyncio.get_running_loop().create_task(_delayed_shutdown())

    def _on_startup() -> None:
        settings = load_settings()
        manager.cleanup_stale_workspaces(makemkv_temp_dir=settings.makemkv_temp_dir)
        manager.start_gpu_probe()
        manager.start_makemkv_probe()

    def _on_shutdown() -> None:
        _cancel_pending_shutdown()
        manager.shutdown()
        preview_registry.clear()

    app.on_connect(_on_connect)
    app.on_disconnect(_on_disconnect)
    app.on_startup(_on_startup)
    app.on_shutdown(_on_shutdown)

    ui.run(
        host="127.0.0.1",
        port=_select_port(8080),
        title="Video Converter - GPU 影片縮放轉檔工具",
        favicon=FAVICON_PATH if FAVICON_PATH.is_file() else "🎬",
        dark=False,
        show=True,
        reload=False,
    )


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
