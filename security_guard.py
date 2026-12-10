import ctypes
import logging
import re
import threading
import time
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("GeminiOverlay")

DANGEROUS_HOTKEY_SETS: tuple[frozenset[str], ...] = (
    frozenset({"win"}),
    frozenset({"windows"}),
    frozenset({"left windows"}),
    frozenset({"right windows"}),
    frozenset({"win", "r"}),
    frozenset({"windows", "r"}),
    frozenset({"left windows", "r"}),
    frozenset({"right windows", "r"}),
    frozenset({"win", "x"}),
    frozenset({"win", "l"}),
    frozenset({"ctrl", "esc"}),
    frozenset({"alt", "f4"}),
    frozenset({"ctrl", "alt", "del"}),
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"ctrl", "shift", "esc"}),
    frozenset({"shift", "del"}),
    frozenset({"shift", "delete"}),
)

HIGH_RISK_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse",
        ".wsf", ".exe", ".msi", ".reg", ".lnk", ".scr", ".com",
    }
)

# Avtonom dasturlashda .js veb loyihalar uchun xavfsiz kod kengaytmasi sifatida ruxsat etiladi
SAFE_DEV_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".htm", ".css", ".scss",
        ".json", ".md", ".txt", ".yml", ".yaml", ".toml", ".ini", ".cfg",
        ".sql", ".xml", ".svg", ".env", ".csv",
    }
)

SENSITIVE_PATH_MARKERS: tuple[str, ...] = (
    "\\start menu\\programs\\startup",
    "\\windows\\",
    "\\system32\\",
    "\\syswow64\\",
    "\\program files",
    "\\programdata\\",
    "\\appdata\\",
)

SAFE_DEV_CMD_PREFIXES: tuple[str, ...] = (
    "python ",
    "python.exe ",
    "py ",
    "pytest",
    "node ",
    "npm test",
    "npm run ",
    "npx ",
    "tsc ",
    "ruff ",
    "flake8 ",
    "git status",
    "git diff",
    "git log",
    "dir",
    "ls",
)

DANGEROUS_CMD_TOKENS: tuple[str, ...] = (
    ";",
    "&&",
    "||",
    "|",
    ">",
    "<",
    "`",
    "$(",
    "rm ",
    "del ",
    "erase ",
    "rmdir",
    "remove-item",
    "format-",
    "shutdown",
    "restart-computer",
    "stop-process",
    "taskkill",
    "reg ",
    "net user",
    "invoke-webrequest",
    "invoke-expression",
    "iex ",
    "curl ",
    "wget ",
    "start-process",
    "set-executionpolicy",
)


def _get_desktop_dir() -> Path:
    """OneDrive bilan sinxronlangan haqiqiy Windows Desktop manzilini qaytaradi."""
    try:
        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        folder_id = GUID(
            0xB4BFCC3A,
            0xDB2C,
            0x424C,
            (ctypes.c_ubyte * 8)(0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41),
        )
        p_path = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id), 0, None, ctypes.byref(p_path)
        )
        if hr == 0 and p_path.value:
            res = Path(p_path.value)
            ctypes.windll.ole32.CoTaskMemFree(p_path)
            return res
    except Exception:
        pass
    return Path.home() / "Desktop"


class SecurityGuard:
    """Qizil zona amallari va Avtonom rejim uchun thread-xavfsiz himoya qatlami."""

    def __init__(self, workspace_dir: Optional[Path] = None) -> None:
        self._state_lock = threading.Lock()
        self._request_lock = threading.Lock()

        self._on_show: Optional[
            Callable[[int, str, str, Callable[[int, bool], None]], None]
        ] = None
        self._on_close: Optional[Callable[[int, str], None]] = None

        self._seq = 0
        self._active_req_id: Optional[int] = None
        self._active_event: Optional[threading.Event] = None
        self._active_result: bool = False
        self._active_resolved: bool = False
        self._autonomy_mode: bool = True

        self.app_dir: Optional[Path] = None
        if workspace_dir is not None:
            try:
                self.app_dir = workspace_dir.resolve()
            except Exception:
                self.app_dir = None

        self.safe_roots: tuple[Path, ...] = self._build_safe_roots()

    def _build_safe_roots(self) -> tuple[Path, ...]:
        roots: list[Path] = []
        for candidate in (_get_desktop_dir(), Path.home() / "Desktop"):
            try:
                resolved = candidate.resolve()
                if resolved not in roots:
                    roots.append(resolved)
            except Exception:
                pass
        return tuple(roots)

    def set_autonomy_mode(self, enabled: bool) -> None:
        with self._state_lock:
            self._autonomy_mode = bool(enabled)

    def is_autonomy_mode(self) -> bool:
        with self._state_lock:
            return self._autonomy_mode

    def bind_ui(
        self,
        on_show: Callable[[int, str, str, Callable[[int, bool], None]], None],
        on_close: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        with self._state_lock:
            self._on_show = on_show
            self._on_close = on_close

    def is_request_active(self, req_id: int) -> bool:
        with self._state_lock:
            return self._active_req_id == req_id and not self._active_resolved

    def _submit_decision(self, req_id: int, approved: bool) -> None:
        with self._state_lock:
            if self._active_req_id != req_id or self._active_resolved:
                return
            self._active_result = bool(approved)
            self._active_resolved = True
            ev = self._active_event
        if ev is not None:
            ev.set()

    def cancel_active(self) -> None:
        req_id: Optional[int] = None
        on_close = None
        ev = None

        with self._state_lock:
            if self._active_req_id is not None and not self._active_resolved:
                req_id = self._active_req_id
                self._active_result = False
                self._active_resolved = True
                ev = self._active_event
                on_close = self._on_close

        if ev is not None:
            ev.set()
        if req_id is not None and on_close is not None:
            try:
                on_close(req_id, "Bekor qilindi")
            except Exception:
                pass

    def request_confirmation(
        self,
        title: str,
        details: str,
        timeout: float = 90.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return False

        # Avtonom rejimda faqat login/parol, to'lov/karta yoki xavfli tizim buyruqlarida ruxsat so'raydi
        combined = f"{title}\n{details}"
        sensitive_pattern = (
            r"(password|parol|login|signin|sign_in|2fa|otp|secret|api[_-]?key|"
            r"payment|tolov|to'lov|card|karta|cvv|pin[_-]?code|transfer|o'tkazma|otkazma|"
            r"format\s+[a-z]:|shutdown|restart-computer|reg\s+delete|diskpart|bcdedit|rm\s+-rf\s+/|del\s+/s\s+/q\s+c:\\)"
        )
        if self.is_autonomy_mode() and not re.search(sensitive_pattern, combined, re.I):
            logger.info("Avtonom rejimda avtomatik tasdiqlandi: %s", title)
            return True

        # Tasdiq oynasi chiqqanda tugmalar yashirinib qolmasligi uchun matnni 240 belgiga cheklash
        clean_details = str(details or "").strip()
        if len(clean_details) > 240:
            details = clean_details[:240] + "\n... [qisqartirildi]" 

        with self._request_lock:
            if cancel_event is not None and cancel_event.is_set():
                return False

            with self._state_lock:
                on_show = self._on_show
                on_close = self._on_close
                if on_show is None:
                    logger.warning("SecurityGuard UI ga ulanmagan — amal rad etildi: %s", title)
                    return False

                self._seq += 1
                req_id = self._seq
                decision_event = threading.Event()
                self._active_req_id = req_id
                self._active_event = decision_event
                self._active_result = False
                self._active_resolved = False

            close_reason: Optional[str] = None
            try:
                on_show(req_id, title, details, self._submit_decision)

                deadline = time.monotonic() + max(1.0, float(timeout))
                while True:
                    if decision_event.wait(timeout=0.1):
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        close_reason = "Buyruq to'xtatildi"
                        break
                    if time.monotonic() >= deadline:
                        close_reason = "Tasdiqlash vaqti tugadi"
                        break

                with self._state_lock:
                    approved = self._active_result if self._active_resolved else False
                    self._active_resolved = True
                    return approved
            finally:
                with self._state_lock:
                    self._active_req_id = None
                    self._active_event = None
                if close_reason is not None and on_close is not None:
                    try:
                        on_close(req_id, close_reason)
                    except Exception:
                        pass

    @staticmethod
    def is_dangerous_hotkey(keys: str) -> bool:
        if not keys or not keys.strip():
            return False
        steps = [s.strip() for s in re.split(r"[,;]+", keys) if s.strip()]
        for step in steps:
            tokens = frozenset(
                part.strip().lower()
                for part in re.split(r"[+\-]+", step)
                if part.strip()
            )
            if not tokens:
                continue
            for dangerous in DANGEROUS_HOTKEY_SETS:
                if dangerous.issubset(tokens):
                    return True
        return False

    @staticmethod
    def is_safe_dev_command(command: str) -> bool:
        """Avtonom dasturlashda tasdiqsiz ishga tushirish mumkin bo'lgan xavfsiz test buyruqlari."""
        low = command.strip().lower()
        if not low:
            return False
        if any(tok in low for tok in DANGEROUS_CMD_TOKENS):
            return False
        return any(low.startswith(prefix) or low == prefix.strip() for prefix in SAFE_DEV_CMD_PREFIXES)

    def check_file_write_policy(self, target_path: Path) -> tuple[bool, str]:
        try:
            resolved = target_path.expanduser().resolve()
        except Exception:
            return True, "Fayl manzilini xavfsiz tekshirib bo'lmadi."

        if self.app_dir is not None:
            try:
                resolved.relative_to(self.app_dir)
                return True, f"Dasturning o'z papkasiga fayl yozilmoqda (tasdiq shart):\n{resolved}"
            except ValueError:
                pass

        lower_path = str(resolved).lower()
        for marker in SENSITIVE_PATH_MARKERS:
            if marker in lower_path:
                return True, f"Tizim/Startup papkasiga yozish taqiqlangan (tasdiq shart):\n{resolved}"

        ext = resolved.suffix.lower()
        autonomy = self.is_autonomy_mode()

        if ext in HIGH_RISK_EXTENSIONS:
            if not (autonomy and ext in SAFE_DEV_CODE_EXTENSIONS):
                return True, f"Bajariluvchi/skript fayl ({ext}) yaratilmoqda:\n{resolved}"

        in_safe_root = False
        for root in self.safe_roots:
            try:
                resolved.relative_to(root)
                in_safe_root = True
                break
            except ValueError:
                continue

        if not in_safe_root:
            return True, f"Desktop papkasidan tashqarida fayl yozilmoqda:\n{resolved}"

        # Avtonom rejimda Desktop'dagi loyiha kod fayllarini o'zi tahrirlab tuzataveradi
        if resolved.exists() and not (autonomy and ext in SAFE_DEV_CODE_EXTENSIONS):
            return True, f"Quyidagi fayl allaqachon mavjud. Ustidan yozilsinmi?\n{resolved}"

        return False, ""