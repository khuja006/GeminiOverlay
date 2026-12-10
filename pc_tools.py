import ctypes
import ctypes.wintypes
import io
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
import zlib
from pathlib import Path
from typing import Any, Callable, Optional

import keyboard
import mss
import pyperclip
from PIL import Image

from security_guard import SecurityGuard

logger = logging.getLogger("GeminiOverlay")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

SW_RESTORE = 9
CF_UNICODETEXT = 13
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

KEYEVENTF_KEYUP = 0x0002
VK_CONTROL = 0x11
VK_RETURN = 0x0D
VK_ESCAPE = 0x1B
VK_TAB = 0x09
VK_BACK = 0x08
VK_SPACE = 0x20
VK_A = 0x41
VK_C = 0x43
VK_S = 0x53
VK_T = 0x54
VK_V = 0x56
VK_W = 0x57
VK_Z = 0x5A

LAYOUT_SAFE_HOTKEYS: dict[str, tuple[int, bool]] = {
    "enter": (VK_RETURN, False),
    "return": (VK_RETURN, False),
    "esc": (VK_ESCAPE, False),
    "escape": (VK_ESCAPE, False),
    "tab": (VK_TAB, False),
    "backspace": (VK_BACK, False),
    "space": (VK_SPACE, False),
    "ctrl+a": (VK_A, True),
    "ctrl+c": (VK_C, True),
    "ctrl+s": (VK_S, True),
    "ctrl+t": (VK_T, True),
    "ctrl+v": (VK_V, True),
    "ctrl+w": (VK_W, True),
    "ctrl+z": (VK_Z, True),
}

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800

IGNORED_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "Progman",
        "WorkerW",
        "NotifyIconOverflowWindow",
        "Windows.UI.Core.CoreWindow",
        "TaskListThumbnailWnd",
        "MultitaskingViewFrame",
    }
)

IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build", ".idea", ".vscode"}
)

SCREENSHOT_SIGNAL = "__REQUEST_FRESH_SCREENSHOT__"
WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "ha", "y", "on"):
            return True
        if v in ("false", "0", "no", "yo'q", "yoq", "n", "off", ""):
            return False
    return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def get_desktop_dir() -> Path:
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "Desktop")
            if val:
                expanded = Path(os.path.expandvars(str(val)))
                if expanded.exists():
                    return expanded
    except Exception:
        pass

    onedrive_desk = Path.home() / "OneDrive" / "Desktop"
    if onedrive_desk.exists():
        return onedrive_desk
    return Path.home() / "Desktop"


def _send_vk_key(vk_code: int, with_ctrl: bool = False) -> None:
    if with_ctrl:
        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        time.sleep(0.02)
    user32.keybd_event(vk_code, 0, 0, 0)
    time.sleep(0.02)
    user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)
    if with_ctrl:
        time.sleep(0.02)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


# ================= OYNA VA FOKUS BOSHQARUVI =================
def get_foreground_hwnd() -> int:
    try:
        return int(user32.GetForegroundWindow())
    except Exception:
        return 0


def get_hwnd_pid(hwnd: int) -> int:
    if not hwnd:
        return 0
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def get_window_class(hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    length = user32.GetClassNameW(hwnd, buf, 256)
    return buf.value if length > 0 else ""


def get_window_title(hwnd: int) -> str:
    if not hwnd:
        return ""
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def get_process_name_by_hwnd(hwnd: int) -> str:
    pid = get_hwnd_pid(hwnd)
    if not pid:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = ctypes.c_ulong(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name.lower()
        return ""
    except Exception:
        return ""
    finally:
        kernel32.CloseHandle(handle)


def is_system_window(hwnd: int) -> bool:
    if not hwnd or not user32.IsWindow(hwnd):
        return True
    return get_window_class(hwnd) in IGNORED_WINDOW_CLASSES


def restore_window_focus(hwnd: int) -> bool:
    if not hwnd or not user32.IsWindow(hwnd):
        return False
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)

        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        target_tid = user32.GetWindowThreadProcessId(hwnd, None)

        attached_fg = False
        attached_target = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if target_tid and target_tid != cur_tid and target_tid != fg_tid:
                attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))

            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached_target:
                user32.AttachThreadInput(cur_tid, target_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

        time.sleep(0.18)
        return True
    except Exception:
        return False


def find_window_by_query(query: str, exclude_pid: int = 0) -> int:
    """Ochiq dastur oynasini jarayon nomi yoki sarlavha bo'yicha topadi."""
    q = query.strip().lower()
    if not q:
        return 0

    proc_aliases: dict[str, tuple[str, ...]] = {
        "telegram": ("telegram.exe",),
        "vscode": ("code.exe",),
        "vs code": ("code.exe",),
        "code": ("code.exe",),
        "edge": ("msedge.exe",),
        "chrome": ("chrome.exe",),
        "notepad": ("notepad.exe",),
        "explorer": ("explorer.exe",),
    }
    target_procs = proc_aliases.get(q, ())
    found: list[int] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd) or is_system_window(hwnd):
            return True
        if exclude_pid and get_hwnd_pid(hwnd) == exclude_pid:
            return True
        title = get_window_title(hwnd).strip()
        if not title:
            return True
        proc = get_process_name_by_hwnd(hwnd)
        if (target_procs and proc in target_procs) or (q in proc) or (q in title.lower()):
            found.append(int(hwnd))
            return False
        return True

    cb = WNDENUMPROC(_cb)
    user32.EnumWindows(cb, 0)
    return found[0] if found else 0


# ================= EKRAN VA BUFER VOSITALARI =================
def get_virtual_screen_bounds() -> dict[str, int]:
    with mss.mss() as sct:
        mon = sct.monitors[0]
        return {
            "left": int(mon["left"]),
            "top": int(mon["top"]),
            "width": int(mon["width"]),
            "height": int(mon["height"]),
        }


def get_primary_monitor_bounds() -> dict[str, int]:
    with mss.mss() as sct:
        mon = sct.monitors[1]
        return {
            "left": int(mon["left"]),
            "top": int(mon["top"]),
            "width": int(mon["width"]),
            "height": int(mon["height"]),
        }


def capture_full_screen() -> Image.Image:
    with mss.mss() as sct:
        monitor = sct.monitors[1]
        sct_img = sct.grab(monitor)
        return Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")


def capture_region(left: int, top: int, width: int, height: int) -> Image.Image:
    if width < 5 or height < 5:
        raise ValueError("Belgilangan hudud juda kichik.")
    region = {
        "left": int(left),
        "top": int(top),
        "width": int(width),
        "height": int(height),
    }
    with mss.mss() as sct:
        sct_img = sct.grab(region)
        return Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")


def image_to_jpeg_bytes(
    img: Image.Image, max_side: int = 1280, quality: int = 75
) -> bytes:
    copy_img = img.copy()
    w, h = copy_img.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        new_size = (int(w * scale), int(h * scale))
        resample = getattr(Image, "Resampling", Image).LANCZOS
        copy_img = copy_img.resize(new_size, resample)

    buf = io.BytesIO()
    copy_img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def get_clipboard_text(max_chars: int = 4000) -> str:
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        text = pyperclip.paste()
        if isinstance(text, str):
            return text.strip()[:max_chars]
    except Exception:
        pass
    return ""


def _strip_code_fences(text: str) -> str:
    cleaned = text.strip()
    match = re.match(r"^```[a-zA-Z0-9_+-]*\n([\s\S]*?)\n```$", cleaned)
    if match:
        return match.group(1)
    return cleaned


def _release_modifier_keys() -> None:
    for key in ("alt", "ctrl", "shift"):
        try:
            keyboard.release(key)
        except Exception:
            pass


def _paste_text_safely(text: str, press_enter: bool = False) -> None:
    has_text_before = bool(user32.IsClipboardFormatAvailable(CF_UNICODETEXT))
    old_clip: Optional[str] = None
    if has_text_before:
        try:
            old_clip = pyperclip.paste()
        except Exception:
            old_clip = None

    _release_modifier_keys()
    try:
        pyperclip.copy(text)
        time.sleep(0.1)
        _send_vk_key(VK_V, with_ctrl=True)
        time.sleep(0.45)
        if press_enter:
            _send_vk_key(VK_RETURN, with_ctrl=False)
            time.sleep(0.18)
    finally:
        if old_clip is not None:
            try:
                pyperclip.copy(old_clip)
            except Exception:
                pass


# ================= PC TOOLKIT KLASSI =================
class PCToolkit:
    def __init__(
        self,
        guard: SecurityGuard,
        get_last_hwnd: Callable[[], int],
        hide_overlay_cb: Optional[Callable[[], None]] = None,
        show_overlay_cb: Optional[Callable[[], None]] = None,
    ) -> None:
        self.guard = guard
        self.get_last_hwnd = get_last_hwnd
        self._hide_overlay_cb = hide_overlay_cb
        self._show_overlay_cb = show_overlay_cb
        self._set_last_hwnd_cb: Optional[Callable[[int], None]] = None
        self._start_monitor_cb: Optional[Callable[[str, int], str]] = None
        self._stop_monitor_cb: Optional[Callable[[], str]] = None

        # Ierarxik Agent, Plagin va MCP callback'lari
        self._hire_agent_cb: Optional[Callable[..., str]] = None
        self._install_cap_cb: Optional[Callable[..., str]] = None
        self._run_plugin_cb: Optional[Callable[..., str]] = None
        self._list_caps_cb: Optional[Callable[[], str]] = None
        self._connect_mcp_cb: Optional[Callable[..., str]] = None
        self._call_mcp_cb: Optional[Callable[..., str]] = None

        self._own_pid = os.getpid()


    def bind_passthrough_handler(self, cb) -> None:
        self._passthrough_cb = cb

    def set_overlay_passthrough(self, enabled: bool) -> None:
        if callable(self._passthrough_cb):
            try:
                self._passthrough_cb(bool(enabled))
            except Exception:
                pass

    def bind_overlay_visibility(
        self,
        hide_cb: Callable[[], None],
        show_cb: Callable[[], None],
    ) -> None:
        self._hide_overlay_cb = hide_cb
        self._show_overlay_cb = show_cb

    def bind_last_hwnd_updater(self, cb: Callable[[int], None]) -> None:
        self._set_last_hwnd_cb = cb

    def bind_monitor_handlers(
        self,
        start_cb: Callable[[str, int], str],
        stop_cb: Callable[[], str],
    ) -> None:
        self._start_monitor_cb = start_cb
        self._stop_monitor_cb = stop_cb

    def bind_agent_handlers(
        self,
        hire_cb: Callable[..., str],
        install_cap_cb: Callable[..., str],
        run_plugin_cb: Callable[..., str],
        list_caps_cb: Callable[[], str],
        connect_mcp_cb: Callable[..., str],
        call_mcp_cb: Callable[..., str],
    ) -> None:
        self._hire_agent_cb = hire_cb
        self._install_cap_cb = install_cap_cb
        self._run_plugin_cb = run_plugin_cb
        self._list_caps_cb = list_caps_cb
        self._connect_mcp_cb = connect_mcp_cb
        self._call_mcp_cb = call_mcp_cb

    def _resolve_user_path(self, raw_path: str) -> Path:
        cleaned = (raw_path or "").strip()
        if not cleaned:
            return get_desktop_dir()
        p = Path(cleaned).expanduser()
        if not p.is_absolute():
            parts = p.parts
            if parts and parts[0].lower() == "desktop":
                p = Path(*parts[1:]) if len(parts) > 1 else Path(".")
            p = get_desktop_dir() / p
        return p

    def execute_tool(
        self,
        name: str,
        args: dict[str, Any],
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        if cancel_event is not None and cancel_event.is_set():
            return "Buyruq foydalanuvchi tomonidan to'xtatildi."

        safe_args = args if isinstance(args, dict) else {}
        dispatch: dict[str, Callable[..., str]] = {
            "insert_code_to_editor": lambda: self.insert_code_to_editor(
                code=str(safe_args.get("code") or ""),
                explanation=str(safe_args.get("explanation") or ""),
            ),
            "open_notepad_note": lambda: self.open_notepad_note(
                title=str(safe_args.get("title") or "eslatma"),
                content=str(safe_args.get("content") or ""),
            ),
            "create_file_and_open": lambda: self.create_file_and_open(
                file_path=str(safe_args.get("file_path") or ""),
                content=str(safe_args.get("content") or ""),
                editor=str(safe_args.get("editor") or "vscode"),
                open_editor=_to_bool(safe_args.get("open_editor"), True),
                cancel_event=cancel_event,
            ),
            

            "fire_agent": lambda: (
                self._fire_agent_cb(
                    role=str(safe_args.get("role") or ""),
                    reason=str(safe_args.get("reason") or ""),
                )
                if self._fire_agent_cb is not None
                else "Xatolik: AgentManager ulanmagan."
            ),

            "read_file": lambda: self.read_file(
                file_path=str(safe_args.get("file_path") or ""),
                start_line=_to_int(safe_args.get("start_line"), 1),
                end_line=_to_int(safe_args.get("end_line"), 220),
            ),
            "patch_file": lambda: self.patch_file(
                file_path=str(safe_args.get("file_path") or ""),
                old_text=str(safe_args.get("old_text") or ""),
                new_text=str(safe_args.get("new_text") or ""),
                cancel_event=cancel_event,
            ),
            "list_directory": lambda: self.list_directory(
                dir_path=str(safe_args.get("dir_path") or ""),
                max_depth=_to_int(safe_args.get("max_depth"), 2),
            ),
            "open_folder_in_vscode": lambda: self.open_folder_in_vscode(
                folder_path=str(safe_args.get("folder_path") or ""),
            ),
            "open_app": lambda: self.open_app(
                app_name=str(safe_args.get("app_name") or ""),
                cancel_event=cancel_event,
            ),
            "focus_app": lambda: self.focus_app(
                app_name=str(safe_args.get("app_name") or ""),
            ),
            "open_website": lambda: self.open_website(
                url=str(safe_args.get("url") or "")
            ),
            "play_youtube_video": lambda: self.play_youtube_video(
                query=str(safe_args.get("query") or ""),
                browser=str(safe_args.get("browser") or "default"),
                cancel_event=cancel_event,
            ),
            "inspect_screen": lambda: SCREENSHOT_SIGNAL,
            "send_telegram_message": lambda: self.send_telegram_message(
                username=str(safe_args.get("username") or ""),
                message=str(safe_args.get("message") or ""),
                cancel_event=cancel_event,
            ),
            "gui_click": lambda: self.gui_click(
                x_norm=_to_int(safe_args.get("x_norm"), 500),
                y_norm=_to_int(safe_args.get("y_norm"), 500),
                button=str(safe_args.get("button") or "left"),
                double_click=_to_bool(safe_args.get("double_click"), False),
            ),
            "gui_scroll": lambda: self.gui_scroll(
                clicks=_to_int(safe_args.get("clicks"), -5),
                x_norm=_to_int(safe_args.get("x_norm"), 500),
                y_norm=_to_int(safe_args.get("y_norm"), 500),
            ),
            "gui_type_text": lambda: self.gui_type_text(
                text=str(safe_args.get("text") or ""),
                press_enter=_to_bool(safe_args.get("press_enter"), False),
            ),
            "gui_press_hotkey": lambda: self.gui_press_hotkey(
                keys=str(safe_args.get("keys") or ""),
                cancel_event=cancel_event,
            ),
            "wait_seconds": lambda: self.wait_seconds(
                seconds=_to_float(safe_args.get("seconds"), 2.0),
                cancel_event=cancel_event,
            ),
            "install_app_winget": lambda: self.install_app_winget(
                app_query=str(safe_args.get("app_query") or ""),
                cancel_event=cancel_event,
            ),
            "run_terminal_command": lambda: self.run_terminal_command(
                command=str(safe_args.get("command") or ""),
                cwd=str(safe_args.get("cwd") or ""),
                cancel_event=cancel_event,
            ),
            "start_background_monitor": lambda: self.start_background_monitor(
                instruction=str(safe_args.get("instruction") or ""),
                interval_sec=_to_int(safe_args.get("interval_sec"), 25),
            ),
            "stop_background_monitor": lambda: self.stop_background_monitor(),
            "hire_agent": lambda: (
                self._hire_agent_cb(
                    role=str(safe_args.get("role") or "SpecialistAgent"),
                    task=str(safe_args.get("task") or ""),
                    context=str(safe_args.get("context") or ""),
                    depth=1,
                    cancel_event=cancel_event,
                )
                if self._hire_agent_cb is not None
                else "Xatolik: AgentManager ulanmagan."
            ),
            "install_capability": lambda: (
                self._install_cap_cb(
                    name=str(safe_args.get("name") or ""),
                    description=str(safe_args.get("description") or ""),
                    code=str(safe_args.get("code") or ""),
                    pip_packages=(
                        safe_args.get("pip_packages")
                        if isinstance(safe_args.get("pip_packages"), list)
                        else []
                    ),
                    cancel_event=cancel_event,
                )
                if self._install_cap_cb is not None
                else "Xatolik: AgentManager ulanmagan."
            ),
            "run_plugin": lambda: (
                self._run_plugin_cb(
                    name=str(safe_args.get("name") or ""),
                    args=(
                        safe_args.get("args")
                        if isinstance(safe_args.get("args"), dict)
                        else {}
                    ),
                )
                if self._run_plugin_cb is not None
                else "Xatolik: AgentManager ulanmagan."
            ),
            "list_capabilities": lambda: (
                self._list_caps_cb()
                if self._list_caps_cb is not None
                else "Xatolik: AgentManager ulanmagan."
            ),
            "connect_mcp_server": lambda: (
                self._connect_mcp_cb(
                    server_name=str(safe_args.get("server_name") or ""),
                    command=str(safe_args.get("command") or ""),
                    args=(
                        safe_args.get("args")
                        if isinstance(safe_args.get("args"), list)
                        else []
                    ),
                    env=(
                        safe_args.get("env")
                        if isinstance(safe_args.get("env"), dict)
                        else None
                    ),
                    cancel_event=cancel_event,
                )
                if self._connect_mcp_cb is not None
                else "Xatolik: AgentManager ulanmagan."
            ),
            "call_mcp_tool": lambda: (
                self._call_mcp_cb(
                    server_name=str(safe_args.get("server_name") or ""),
                    tool_name=str(safe_args.get("tool_name") or ""),
                    arguments=(
                        safe_args.get("arguments")
                        if isinstance(safe_args.get("arguments"), dict)
                        else {}
                    ),
                )
                if self._call_mcp_cb is not None
                else "Xatolik: AgentManager ulanmagan."
            ),
        }

        handler = dispatch.get(name)
        if handler is None:
            return f"Xatolik: '{name}' nomli vosita topilmadi."

        try:
            return handler()
        except Exception as e:
            logger.exception("Tool (%s) bajarishda xato:", name)
            return f"Xatolik ({name}): {e}"

    @staticmethod
    def _find_executable(
        names: list[str], extra_paths: Optional[list[Path]] = None
    ) -> Optional[str]:
        for name in names:
            found = shutil.which(name)
            if found:
                return found
        for p in extra_paths or []:
            if p.exists():
                return str(p)
        return None

    def _run_cancelable_process(
        self,
        cmd: list[str],
        timeout: float,
        cwd: Optional[Path] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> tuple[int, str, str, bool]:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd and cwd.exists() else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="ignore",
            creationflags=creation_flags,
        )
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return -1, "", "Buyruq foydalanuvchi tomonidan to'xtatildi.", True
            if time.monotonic() >= deadline:
                try:
                    proc.kill()
                except Exception:
                    pass
                return -2, "", f"Buyruq vaqti tugadi ({int(timeout)}s).", False
            time.sleep(0.15)

        out, err = proc.communicate()
        return proc.returncode or 0, (out or "").strip(), (err or "").strip(), False

    # ================= DASTURLASH VA FAYL VOSITALARI =================
    def list_directory(self, dir_path: str = "", max_depth: int = 2) -> str:
        root = self._resolve_user_path(dir_path)
        if not root.exists():
            return f"Xatolik: Papka topilmadi: {root}"
        if not root.is_dir():
            return f"Xatolik: Bu papka emas: {root}"

        depth_limit = max(1, min(4, max_depth))
        lines: list[str] = [f"Papka: {root}"]
        count = 0

        def _walk(cur: Path, depth: int, indent: str) -> None:
            nonlocal count
            if depth > depth_limit or count >= 120:
                return
            try:
                entries = sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except Exception as e:
                lines.append(f"{indent}[O'qib bo'lmadi: {e}]")
                return
            for entry in entries:
                if count >= 120:
                    lines.append(f"{indent}... (qolganlari qisqartirildi)")
                    return
                if entry.name in IGNORED_DIR_NAMES:
                    continue
                count += 1
                if entry.is_dir():
                    lines.append(f"{indent}[DIR] {entry.name}/")
                    _walk(entry, depth + 1, indent + "  ")
                else:
                    try:
                        size = entry.stat().st_size
                        lines.append(f"{indent}{entry.name} ({size} B)")
                    except Exception:
                        lines.append(f"{indent}{entry.name}")

        _walk(root, 1, "  ")
        return "\n".join(lines)

    def read_file(self, file_path: str, start_line: int = 1, end_line: int = 220) -> str:
        if not file_path.strip():
            return "Xatolik: Fayl manzili bo'sh."
        path = self._resolve_user_path(file_path)
        if not path.exists() or not path.is_file():
            return f"Xatolik: Fayl topilmadi: {path}"

        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            return f"Xatolik: Faylni o'qib bo'lmadi: {e}"

        all_lines = text.splitlines()
        total = len(all_lines)
        s = max(1, start_line)
        e = min(total, max(s, end_line))
        numbered = [f"{idx}: {all_lines[idx - 1]}" for idx in range(s, e + 1)]
        body = "\n".join(numbered)
        if len(body) > 5500:
            body = body[:5500] + "\n... [qisqartirildi]"
        return f"Fayl: {path} (qatorlar {s}-{e} / jami {total})\n{body}"

    def patch_file(
        self,
        file_path: str,
        old_text: str,
        new_text: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        if not file_path.strip():
            return "Xatolik: Fayl manzili ko'rsatilmadi."
        if not old_text:
            return "Xatolik: Almashtiriladigan eski matn (old_text) bo'sh."

        path = self._resolve_user_path(file_path)
        if not path.exists() or not path.is_file():
            return f"Xatolik: Fayl topilmadi: {path}"

        needs_confirm, reason = self.guard.check_file_write_policy(path)
        if needs_confirm:
            approved = self.guard.request_confirmation(
                "Faylni tahrirlash (Qizil zona)",
                reason,
                cancel_event=cancel_event,
            )
            if not approved:
                return "Bekor qilindi: foydalanuvchi faylni o'zgartirishga ruxsat bermadi."

        content = path.read_text(encoding="utf-8", errors="replace")
        if old_text not in content:
            return (
                f"Xatolik: '{path.name}' ichida ko'rsatilgan old_text topilmadi. "
                "Avval read_file bilan aniq qatorlarni tekshiring."
            )

        updated = content.replace(old_text, new_text, 1)
        path.write_text(updated, encoding="utf-8")
        return f"Fayl muvaffaqiyatli yangilandi: {path}"

    def open_folder_in_vscode(self, folder_path: str) -> str:
        target = self._resolve_user_path(folder_path)
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
        code_exe = self._find_executable(
            ["code.cmd", "code.exe", "code"],
            extra_paths=[
                Path.home() / "AppData/Local/Programs/Microsoft VS Code/bin/code.cmd",
                Path("C:/Program Files/Microsoft VS Code/bin/code.cmd"),
            ],
        )
        if not code_exe:
            subprocess.Popen(["explorer.exe", str(target)])
            return f"VS Code topilmadi, papka Explorer'da ochildi: {target}"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if code_exe.lower().endswith(".cmd") else 0
        subprocess.Popen([code_exe, str(target)], creationflags=flags)
        return f"Papka VS Code'da ochildi: {target}"

    def insert_code_to_editor(self, code: str, explanation: str = "") -> str:
        hwnd = self.get_last_hwnd()
        if not hwnd or is_system_window(hwnd):
            return "Xatolik: Oxirgi faol muharrir oynasi topilmadi. Avval VS Code oynasiga bir marta bosing."

        clean_code = _strip_code_fences(code)
        title = get_window_title(hwnd) or "Muharrir"

        if not restore_window_focus(hwnd):
            return f"Xatolik: '{title}' oynasiga fokusni qaytarib bo'lmadi."

        _paste_text_safely(clean_code, press_enter=False)
        msg = f"Kod '{title}' oynasiga muvaffaqiyatli joylashtirildi."
        if explanation:
            msg += f"\n\nIzoh: {explanation}"
        return msg

    def open_notepad_note(self, title: str, content: str) -> str:
        notes_dir = get_desktop_dir() / "GeminiNotes"
        notes_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", title.strip()) or "eslatma"
        if not safe_name.lower().endswith(".txt"):
            safe_name += ".txt"
        file_path = notes_dir / safe_name
        file_path.write_text(content, encoding="utf-8")
        subprocess.Popen(["notepad.exe", str(file_path)])
        return f"Eslatma saqlandi va Notepad'da ochildi: {file_path}"

    def create_file_and_open(
        self,
        file_path: str,
        content: str,
        editor: str = "vscode",
        open_editor: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        if not file_path.strip():
            return "Xatolik: Fayl nomi ko'rsatilmadi."

        path = self._resolve_user_path(file_path)

        needs_confirm, reason = self.guard.check_file_write_policy(path)
        if needs_confirm:
            approved = self.guard.request_confirmation(
                "Fayl yozish (Qizil zona)",
                reason,
                cancel_event=cancel_event,
            )
            if not approved:
                return "Bekor qilindi: foydalanuvchi fayl yozishga ruxsat bermadi."

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_strip_code_fences(content), encoding="utf-8")

        if not open_editor:
            return f"Fayl saqlandi: {path}"

        if editor.strip().lower() == "notepad":
            subprocess.Popen(["notepad.exe", str(path)])
            return f"Fayl yaratildi va Notepad'da ochildi: {path}"

        code_exe = self._find_executable(
            ["code.cmd", "code.exe", "code"],
            extra_paths=[
                Path.home() / "AppData/Local/Programs/Microsoft VS Code/bin/code.cmd",
                Path("C:/Program Files/Microsoft VS Code/bin/code.cmd"),
            ],
        )
        if code_exe:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if code_exe.lower().endswith(".cmd") else 0
            subprocess.Popen([code_exe, str(path)], creationflags=flags)
            return f"Fayl yaratildi va VS Code'da ochildi: {path}"

        subprocess.Popen(["notepad.exe", str(path)])
        return f"Fayl yaratildi (VS Code topilmadi, Notepad'da ochildi): {path}"

    # ================= DASTURLAR VA BRAUZER =================
    def focus_app(self, app_name: str) -> str:
        hwnd = find_window_by_query(app_name, exclude_pid=self._own_pid)
        if not hwnd:
            return f"Xatolik: Ochiq '{app_name}' oynasi topilmadi. Avval open_app bilan oching."
        if restore_window_focus(hwnd):
            if self._set_last_hwnd_cb is not None:
                self._set_last_hwnd_cb(hwnd)
            title = get_window_title(hwnd) or app_name
            return f"Oyna oldinga chiqarildi: {title}"
        return f"Xatolik: '{app_name}' oynasini faollashtirib bo'lmadi."

    def open_app(
        self,
        app_name: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        key = app_name.strip().lower()
        if not key:
            return "Xatolik: Dastur nomi bo'sh."

        if key in ("cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe", "wt", "terminal"):
            approved = self.guard.request_confirmation(
                "Terminal oynasini ochish (Qizil zona)",
                f"Quyidagi tizim terminali ochilsinmi?\n\nDastur: {app_name}",
                cancel_event=cancel_event,
            )
            if not approved:
                return "Bekor qilindi: foydalanuvchi terminal ochishga ruxsat bermadi."

        if key in ("telegram", "telegram desktop"):
            try:
                os.startfile("tg://")
                return "Telegram ishga tushirildi."
            except Exception as e:
                return f"Xatolik: Telegram ochishda xato: {e}"

        direct_map: dict[str, tuple[list[str], list[Path]]] = {
            "chrome": (
                ["chrome.exe", "chrome"],
                [
                    Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
                    Path("C:/Program Files (x86)/Google/Chrome/Application/chrome.exe"),
                ],
            ),

            "after effects": (
                ["AfterFX.exe"],
                [
                    Path("C:/Program Files/Adobe/Adobe After Effects 2026/Support Files/AfterFX.exe"),
                    Path("C:/Program Files/Adobe/Adobe After Effects 2025/Support Files/AfterFX.exe"),
                    Path("C:/Program Files/Adobe/Adobe After Effects 2024/Support Files/AfterFX.exe"),
                ],
            ),
            "afterfx": (
                ["AfterFX.exe"],
                [
                    Path("C:/Program Files/Adobe/Adobe After Effects 2026/Support Files/AfterFX.exe"),
                    Path("C:/Program Files/Adobe/Adobe After Effects 2025/Support Files/AfterFX.exe"),
                    Path("C:/Program Files/Adobe/Adobe After Effects 2024/Support Files/AfterFX.exe"),
                ],
            ),
            "brauzer": (
                ["chrome.exe", "msedge.exe"],
                [
                    Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
                    Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
                ],
            ),
            "edge": (
                ["msedge.exe", "msedge"],
                [
                    Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
                    Path("C:/Program Files/Microsoft/Edge/Application/msedge.exe"),
                ],
            ),
            "microsoft edge": (
                ["msedge.exe", "msedge"],
                [
                    Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
                    Path("C:/Program Files/Microsoft/Edge/Application/msedge.exe"),
                ],
            ),
            "vscode": (
                ["code.cmd", "code.exe"],
                [Path.home() / "AppData/Local/Programs/Microsoft VS Code/Code.exe"],
            ),
            "vs code": (
                ["code.cmd", "code.exe"],
                [Path.home() / "AppData/Local/Programs/Microsoft VS Code/Code.exe"],
            ),
            "notepad": (["notepad.exe"], []),
            "bloknot": (["notepad.exe"], []),
            "calc": (["calc.exe"], []),
            "kalkulyator": (["calc.exe"], []),
            "explorer": (["explorer.exe"], []),
            "papka": (["explorer.exe"], []),
            "paint": (["mspaint.exe"], []),
            "cmd": (["cmd.exe"], []),
            "powershell": (["powershell.exe"], []),
        }

        if key in direct_map:
            names, extras = direct_map[key]
            exe = self._find_executable(names, extras)
            if exe:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if exe.lower().endswith(".cmd") else 0
                subprocess.Popen([exe], creationflags=flags)
                return f"Dastur ishga tushirildi: {app_name}"
            return f"Xatolik: '{app_name}' kompyuterda topilmadi."

        if re.fullmatch(r"[a-zA-Z0-9 _.-]+", key):
            exe = self._find_executable([key, f"{key}.exe"])
            if exe:
                subprocess.Popen([exe])
                return f"Dastur ishga tushirildi: {app_name}"

        return f"Xatolik: '{app_name}' dasturi topilmadi yoki ruxsat etilmagan nom."

    def open_website(self, url: str) -> str:
        target = url.strip()
        if not target:
            return "Xatolik: URL manzil bo'sh."
        if not target.startswith(("http://", "https://")):
            target = "https://" + target
        webbrowser.open(target)
        return f"Sayt ochildi: {target}"

    def play_youtube_video(
        self,
        query: str,
        browser: str = "default",
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        clean_q = query.strip()
        if not clean_q:
            return "Xatolik: Qidiruv so'zi bo'sh."

        encoded = urllib.parse.quote_plus(clean_q)
        search_url = "https://www.youtube.com/results?search_query=" + encoded
        target_url = search_url

        try:
            req = urllib.request.Request(
                search_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    "Accept-Encoding": "gzip",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                is_gzip = "gzip" in (resp.headers.get("Content-Encoding") or "").lower()
                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if is_gzip else None
                buf_text = ""
                for _ in range(30):
                    if cancel_event is not None and cancel_event.is_set():
                        return "Buyruq to'xtatildi."
                    chunk = resp.read(32768)
                    if not chunk:
                        break
                    raw = decomp.decompress(chunk) if decomp else chunk
                    decoded = raw.decode("utf-8", errors="ignore")
                    buf_text += decoded
                    tail = buf_text[-max(len(decoded) + 250, 500) :]
                    match = re.search(
                        r'"videoRenderer":\{"videoId":"([a-zA-Z0-9_-]{11})"', tail
                    )
                    if match:
                        target_url = "https://www.youtube.com/watch?v=" + match.group(1)
                        break

                if target_url == search_url and buf_text:
                    fallback = re.search(
                        r'"watchEndpoint":\{"videoId":"([a-zA-Z0-9_-]{11})"', buf_text
                    )
                    if fallback:
                        target_url = "https://www.youtube.com/watch?v=" + fallback.group(1)
        except Exception as e:
            logger.debug("YouTube qidiruv parsi o'tkazib yuborildi: %s", e)

        if cancel_event is not None and cancel_event.is_set():
            return "Buyruq to'xtatildi."

        b = browser.strip().lower()
        if b in ("", "default"):
            last_hwnd = self.get_last_hwnd()
            proc_name = get_process_name_by_hwnd(last_hwnd)
            last_title = get_window_title(last_hwnd).lower()
            if proc_name == "msedge.exe" or "edge" in last_title:
                b = "edge"
            elif proc_name == "chrome.exe" or "chrome" in last_title:
                b = "chrome"

        try:
            if "edge" in b:
                edge_exe = self._find_executable(
                    ["msedge.exe"],
                    [
                        Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
                        Path("C:/Program Files/Microsoft/Edge/Application/msedge.exe"),
                    ],
                )
                if edge_exe:
                    subprocess.Popen([edge_exe, target_url])
                    return f"YouTube'da '{clean_q}' videosi Edge'da ochildi:\n{target_url}"

            if "chrome" in b:
                chrome_exe = self._find_executable(
                    ["chrome.exe"],
                    [
                        Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
                        Path("C:/Program Files (x86)/Google/Chrome/Application/chrome.exe"),
                    ],
                )
                if chrome_exe:
                    subprocess.Popen([chrome_exe, target_url])
                    return f"YouTube'da '{clean_q}' videosi Chrome'da ochildi:\n{target_url}"

            os.startfile(target_url)
            return f"YouTube'da '{clean_q}' videosi standart brauzerda ochildi:\n{target_url}"
        except Exception as e:
            return f"Xatolik: Brauzerni ochishda xato: {e}"

    def send_telegram_message(
        self,
        username: str,
        message: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        clean_user = re.sub(r"[^a-zA-Z0-9_]", "", username.strip().lstrip("@"))
        if not clean_user:
            return "Xatolik: Yaroqli Telegram username ko'rsatilmadi."

        if not self.guard.is_autonomy_mode():
            approved = self.guard.request_confirmation(
                "Telegram xabar yuborish (Qizil zona)",
                f"Qabul qiluvchi: @{clean_user}\nXabar: {message}\n\nYuborilsinmi?",
                cancel_event=cancel_event,
            )
            if not approved:
                return "Bekor qilindi: foydalanuvchi Telegram xabarini tasdiqlamadi."

        try:
            encoded_msg = urllib.parse.quote(message, safe="")
            use_clipboard_fallback = len(encoded_msg) > 1400
            if use_clipboard_fallback:
                os.startfile(f"tg://resolve?domain={clean_user}")
            else:
                os.startfile(f"tg://resolve?domain={clean_user}&text={encoded_msg}")

            deadline = time.monotonic() + 6.0
            tg_active = False
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return "Buyruq to'xtatildi."
                if get_process_name_by_hwnd(get_foreground_hwnd()) == "telegram.exe":
                    tg_active = True
                    break
                time.sleep(0.25)

            if not tg_active:
                return (
                    "Xatolik: Telegram oynasi faol bo'lmadi, "
                    "begona dasturga ketib qolmasligi uchun Enter bosilmadi."
                )

            settle_end = time.monotonic() + 1.8
            while time.monotonic() < settle_end:
                if cancel_event is not None and cancel_event.is_set():
                    return "Buyruq to'xtatildi."
                time.sleep(0.1)

            if get_process_name_by_hwnd(get_foreground_hwnd()) != "telegram.exe":
                return "Xatolik: Fokus Telegram'dan chiqib ketgani uchun xabar yuborilmadi."

            if use_clipboard_fallback:
                _paste_text_safely(message, press_enter=True)
            else:
                _release_modifier_keys()
                _send_vk_key(VK_RETURN, with_ctrl=False)
                time.sleep(0.2)

            return f"@{clean_user} chatiga xabar yuborildi: '{message}'"
        except Exception as e:
            return f"Xatolik: Telegram xabarini yuborishda xato: {e}"

    # ================= GUI BOSHQARUVI VA KUTISH =================
    def gui_click(
        self, x_norm: int, y_norm: int, button: str = "left", double_click: bool = False
    ) -> str:
        bounds = get_primary_monitor_bounds()
        px = bounds["left"] + int(max(0, min(1000, x_norm)) / 1000.0 * bounds["width"])
        py = bounds["top"] + int(max(0, min(1000, y_norm)) / 1000.0 * bounds["height"])

        if self._hide_overlay_cb is not None:
            self._hide_overlay_cb()
            time.sleep(0.14)

        try:
            user32.SetCursorPos(px, py)
            time.sleep(0.08)

            if button.lower() == "right":
                down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
            else:
                down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

            clicks = 2 if double_click else 1
            for _ in range(clicks):
                user32.mouse_event(down, 0, 0, 0, 0)
                user32.mouse_event(up, 0, 0, 0, 0)
                time.sleep(0.06)

            time.sleep(0.18)
            clicked_hwnd = get_foreground_hwnd()
            if (
                clicked_hwnd
                and not is_system_window(clicked_hwnd)
                and self._set_last_hwnd_cb is not None
            ):
                self._set_last_hwnd_cb(clicked_hwnd)
        finally:
            if self._show_overlay_cb is not None:
                self._show_overlay_cb()

        return f"Sichqoncha ({px}, {py}) nuqtasiga bosildi."

    def gui_scroll(self, clicks: int = -5, x_norm: int = 500, y_norm: int = 500) -> str:
        bounds = get_primary_monitor_bounds()
        px = bounds["left"] + int(max(0, min(1000, x_norm)) / 1000.0 * bounds["width"])
        py = bounds["top"] + int(max(0, min(1000, y_norm)) / 1000.0 * bounds["height"])
        delta = ctypes.c_ulong((int(clicks) * 120) & 0xFFFFFFFF).value

        if self._hide_overlay_cb is not None:
            self._hide_overlay_cb()
            time.sleep(0.1)
        try:
            user32.SetCursorPos(px, py)
            time.sleep(0.05)
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta, 0)
            time.sleep(0.15)
        finally:
            if self._show_overlay_cb is not None:
                self._show_overlay_cb()

        direction = "yuqoriga" if clicks > 0 else "pastga"
        return f"Sahifa {direction} ({abs(clicks)} qadam) aylantirildi."

    def gui_type_text(self, text: str, press_enter: bool = False) -> str:
        hwnd = self.get_last_hwnd()
        if not hwnd or is_system_window(hwnd):
            return "Xatolik: Matn yozish uchun faol tashqi oyna topilmadi."
        restore_window_focus(hwnd)
        _paste_text_safely(text, press_enter=press_enter)
        return f"Matn kiritildi: '{text[:60]}'"

    def gui_press_hotkey(
        self,
        keys: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        clean_keys = keys.strip().lower()
        if not clean_keys:
            return "Xatolik: Tugma ko'rsatilmadi."

        if self.guard.is_dangerous_hotkey(clean_keys):
            approved = self.guard.request_confirmation(
                "Xavfli klaviatura tugmasi (Qizil zona)",
                f"Quyidagi tizim kombinatsiyasi bosilsinmi?\n\nTugma: {clean_keys.upper()}",
                cancel_event=cancel_event,
            )
            if not approved:
                return f"Bekor qilindi: '{clean_keys}' tugmasiga ruxsat berilmadi."

        hwnd = self.get_last_hwnd()
        if hwnd and not is_system_window(hwnd):
            restore_window_focus(hwnd)
        _release_modifier_keys()

        normalized = "+".join(p.strip() for p in clean_keys.split("+") if p.strip())
        if normalized in LAYOUT_SAFE_HOTKEYS:
            vk_code, with_ctrl = LAYOUT_SAFE_HOTKEYS[normalized]
            _send_vk_key(vk_code, with_ctrl=with_ctrl)
        else:
            keyboard.send(clean_keys)
        time.sleep(0.12)
        return f"Klaviatura tugmasi bosildi: {clean_keys}"

    def wait_seconds(
        self,
        seconds: float = 2.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        dur = max(0.2, min(30.0, float(seconds)))
        end = time.monotonic() + dur
        while time.monotonic() < end:
            if cancel_event is not None and cancel_event.is_set():
                return "Buyruq to'xtatildi."
            time.sleep(min(0.2, max(0.02, end - time.monotonic())))
        return f"{dur:.1f} soniya kutildi."

    # ================= TIZIM VA KUZATUV =================
    def install_app_winget(
        self,
        app_query: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        clean_query = app_query.strip()
        if not clean_query:
            return "Xatolik: Dastur nomi ko'rsatilmadi."

        approved = self.guard.request_confirmation(
            "Dastur o'rnatish — winget (Qizil zona)",
            f"Rasmiy Windows winget orqali quyidagi dastur o'rnatilsinmi?\n\nDastur: {clean_query}",
            cancel_event=cancel_event,
        )
        if not approved:
            return "Bekor qilindi: foydalanuvchi o'rnatishni tasdiqlamadi."

        winget_exe = self._find_executable(["winget.exe", "winget"])
        if not winget_exe:
            return "Xatolik: Bu kompyuterda 'winget' o'rnatilmagan."

        cmd = [
            winget_exe,
            "install",
            clean_query,
            "--accept-package-agreements",
            "--accept-source-agreements",
            "--silent",
        ]
        code, out, err, canceled = self._run_cancelable_process(
            cmd, timeout=240.0, cancel_event=cancel_event
        )
        if canceled:
            return "O'rnatish to'xtatildi."
        output = (out or err or "").strip()
        if code == 0:
            return f"'{clean_query}' muvaffaqiyatli o'rnatildi!\n{output[-300:]}"
        return f"Xatolik: winget kodi ({code}):\n{output[-400:]}"

    def run_terminal_command(
        self,
        command: str,
        cwd: str = "",
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        clean_cmd = command.strip()
        if not clean_cmd:
            return "Xatolik: Buyruq bo'sh."

        work_dir = self._resolve_user_path(cwd) if cwd.strip() else get_desktop_dir()
        auto_ok = self.guard.is_autonomy_mode() and self.guard.is_safe_dev_command(clean_cmd)

        if not auto_ok:
            approved = self.guard.request_confirmation(
                "Terminal buyrug'i (Qizil zona)",
                f"Papka: {work_dir}\n\n> {clean_cmd}",
                cancel_event=cancel_event,
            )
            if not approved:
                return "Bekor qilindi: foydalanuvchi terminal buyrug'iga ruxsat bermadi."

        ps_exe = self._find_executable(["powershell.exe", "pwsh.exe"]) or "powershell.exe"
        cmd = [ps_exe, "-NoProfile", "-Command", clean_cmd]
        code, out, err, canceled = self._run_cancelable_process(
            cmd, timeout=60.0, cwd=work_dir, cancel_event=cancel_event
        )
        if canceled:
            return "Terminal buyrug'i to'xtatildi."
        combined = (out + ("\n" + err if err else "")).strip()
        prefix = f"Exit code: {code}"
        if code != 0:
            prefix = f"Xatolik (Exit code: {code})"
        if not combined:
            return prefix
        return f"{prefix}\n{combined[:2000]}"

    def start_background_monitor(self, instruction: str, interval_sec: int = 25) -> str:
        if self._start_monitor_cb is None:
            return "Xatolik: Fon kuzatuvchisi ulanmagan."
        return self._start_monitor_cb(instruction, interval_sec)

    def stop_background_monitor(self) -> str:
        if self._stop_monitor_cb is None:
            return "Xatolik: Fon kuzatuvchisi ulanmagan."
        return self._stop_monitor_cb()