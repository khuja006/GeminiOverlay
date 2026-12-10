import ctypes
import logging
import os
from pathlib import Path
import sys
import threading
from types import TracebackType

from brain_router import BrainRouter
from config_manager import ConfigManager
from pc_tools import PCToolkit
from security_guard import SecurityGuard
from ui_overlay import GeminiOverlayApp

ERROR_ALREADY_EXISTS = 183
_MUTEX_HANDLE = None


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def acquire_single_instance_lock() -> bool:
    global _MUTEX_HANDLE
    mutex_name = "Local\\GeminiOverlay_SingleInstance_Mutex_v2"
    _MUTEX_HANDLE = ctypes.windll.kernel32.CreateMutexW(None, False, mutex_name)
    if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        ctypes.windll.user32.MessageBoxW(
            0,
            "GeminiOverlay is already running!\n"
            "If it is not visible, press Ctrl + Alt + H.",
            "GeminiOverlay",
            0x40,
        )
        return False
    return True


def setup_logging(log_file_path: Path) -> None:
    logging.basicConfig(
        filename=str(log_file_path),
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        encoding="utf-8",
    )

    def handle_exception(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_traceback: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        logging.critical("Unhandled exception:", exc_info=(exc_type, exc_value, exc_traceback))

    def handle_thread_exception(args: threading.ExceptHookArgs) -> None:
        logging.critical(
            "Background thread exception:",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = handle_exception
    threading.excepthook = handle_thread_exception


def main() -> None:
    enable_dpi_awareness()

    if not acquire_single_instance_lock():
        sys.exit(0)

    appdata = os.getenv("APPDATA") or str(Path.home())
    app_dir = Path(appdata) / "GeminiOverlay"
    app_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(app_dir / "app.log")

    config = ConfigManager()
    logging.info("GeminiOverlay v2 started.")

    workspace_dir = Path(__file__).resolve().parent
    guard = SecurityGuard(workspace_dir=workspace_dir)
    app_ref: dict[str, GeminiOverlayApp | None] = {"app": None}

    toolkit = PCToolkit(
        guard=guard,
        get_last_hwnd=lambda: app_ref["app"].get_last_external_hwnd() if app_ref["app"] else 0,
    )
    router = BrainRouter(config, toolkit)
    router.start_bidirectional_web_bridge()
    app = GeminiOverlayApp(config, router, guard)
    app_ref["app"] = app

    guard.bind_ui(app.show_confirmation_request, app.close_confirmation_request)
    toolkit.bind_overlay_visibility(app.hide_overlay_sync, app.show_overlay_sync)
    toolkit.bind_passthrough_handler(app.set_mcp_passthrough)
    toolkit.bind_last_hwnd_updater(app.set_last_external_hwnd)
    router.bind_screen_capturer(app.capture_screen_clean)

    app.mainloop()


if __name__ == "__main__":
    main()
