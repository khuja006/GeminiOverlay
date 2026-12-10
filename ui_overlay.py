import ctypes
import logging
import os
import queue
import threading
import time
import tkinter as tk
from typing import Callable, Optional

import customtkinter as ctk
import keyboard
import pyperclip
from PIL import Image

from brain_router import BrainRouter
from config_manager import ConfigManager
from pc_tools import (
    capture_full_screen,
    capture_region,
    get_clipboard_text,
    get_foreground_hwnd,
    get_hwnd_pid,
    get_virtual_screen_bounds,
    is_system_window,
)
from security_guard import SecurityGuard
from voice_recorder import VoiceRecorder

logger = logging.getLogger("GeminiOverlay")

user32 = ctypes.windll.user32
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020

COLOR_BG = "#0B0B0E"
COLOR_CARD = "#141419"
COLOR_INPUT = "#1C1C24"
COLOR_GOLD = "#D4AF37"
COLOR_GOLD_HOVER = "#E6C55A"
COLOR_TEXT = "#EAEAEA"
COLOR_MUTED = "#8E8E93"
COLOR_DANGER = "#C0392B"
COLOR_DANGER_HOVER = "#E74C3C"
COLOR_OK = "#2ECC71"
COLOR_OK_HOVER = "#27AE60"
COLOR_WEB = "#4EA8DE"


class SnippingOverlay(tk.Toplevel):
    """Ekranning kerakli qismini sichqoncha bilan belgilash (Snipping) oynasi."""

    def __init__(
        self,
        master: tk.Misc,
        on_selected: Callable[[tuple[int, int, int, int]], None],
        on_cancel: Callable[[], None],
    ) -> None:
        super().__init__(master)
        self.on_selected = on_selected
        self.on_cancel = on_cancel
        self.bounds = get_virtual_screen_bounds()

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.32)
        self.configure(bg="black")
        self.geometry(
            f"{self.bounds['width']}x{self.bounds['height']}"
            f"{self.bounds['left']:+d}{self.bounds['top']:+d}"
        )

        self.canvas = tk.Canvas(self, cursor="cross", bg="black", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

        self.canvas.create_text(
            self.bounds["width"] // 2,
            36,
            text="Tarjima qilish uchun hududni belgilang  |  Bekor qilish: ESC yoki o'ng tugma",
            fill=COLOR_GOLD,
            font=("Segoe UI", 13, "bold"),
        )

        self.start_x = 0
        self.start_y = 0
        self.rect_id: Optional[int] = None

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._cancel)
        self.bind("<Escape>", self._cancel)

        self.focus_force()
        self.grab_set()

    def _on_press(self, event: tk.Event) -> None:
        self.start_x = event.x
        self.start_y = event.y
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        self.rect_id = self.canvas.create_rectangle(
            self.start_x,
            self.start_y,
            self.start_x,
            self.start_y,
            outline=COLOR_GOLD,
            width=2,
            fill="#222222",
            stipple="gray25",
        )

    def _on_drag(self, event: tk.Event) -> None:
        if self.rect_id:
            self.canvas.coords(
                self.rect_id, self.start_x, self.start_y, event.x, event.y
            )

    def _on_release(self, event: tk.Event) -> None:
        x1, y1 = min(self.start_x, event.x), min(self.start_y, event.y)
        x2, y2 = max(self.start_x, event.x), max(self.start_y, event.y)
        w, h = x2 - x1, y2 - y1

        self.grab_release()
        self.destroy()

        if w < 12 or h < 12:
            self.on_cancel()
            return

        abs_left = self.bounds["left"] + x1
        abs_top = self.bounds["top"] + y1
        self.on_selected((abs_left, abs_top, w, h))

    def _cancel(self, _event: Optional[tk.Event] = None) -> None:
        self.grab_release()
        self.destroy()
        self.on_cancel()


class SettingsDialog(ctk.CTkToplevel):
    """Shaffoflik, brauzer profili va tezkor tugmalar sozlamalari."""

    def __init__(
        self,
        master: "GeminiOverlayApp",
        config: ConfigManager,
        on_saved: Callable[[], None],
    ) -> None:
        super().__init__(master)
        self.config = config
        self.on_saved = on_saved

        self.title("GeminiOverlay — Sozlamalar")
        self.geometry("440x295")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self.configure(fg_color=COLOR_BG)

        ctk.CTkLabel(
            self,
            text="✦ Brauzer Pro Rejimi (API kalitsiz Avtonom Agent)",
            text_color=COLOR_GOLD,
            font=("Segoe UI", 13, "bold"),
        ).pack(anchor="w", padx=16, pady=(16, 4))

        cdp_url = self.config.get_web_bridge_cdp_url()
        steps = self.config.get_max_tool_steps()
        ctk.CTkLabel(
            self,
            text=f"Orqa fon brauzer: {cdp_url} | Maks qadamlar: {steps}\nSessiya avtomatik ravishda saqlanadi.",
            text_color=COLOR_MUTED,
            font=("Segoe UI", 11),
            justify="left",
        ).pack(anchor="w", padx=16, pady=(0, 14))

        alpha_row = ctk.CTkFrame(self, fg_color="transparent")
        alpha_row.pack(fill="x", padx=16, pady=6)

        ctk.CTkLabel(
            alpha_row, text="Oyna shaffofligi:", text_color=COLOR_TEXT, font=("Segoe UI", 12)
        ).pack(side="left")

        self.alpha_slider = ctk.CTkSlider(
            alpha_row,
            from_=0.6,
            to=1.0,
            number_of_steps=20,
            progress_color=COLOR_GOLD,
            button_color=COLOR_GOLD,
            button_hover_color=COLOR_GOLD_HOVER,
            width=220,
        )
        self.alpha_slider.set(self.config.get_opacity())
        self.alpha_slider.pack(side="right")

        hk = self.config.get_hotkeys()
        hk_text = (
            "Tezkor tugmalar:\n"
            f"• {hk['toggle_expand'].upper()} — Oynani ochish/yig'ish\n"
            f"• {hk['voice_command'].upper()} — Ovozli buyruq\n"
            f"• {hk['snip_translate'].upper()} — Hududni tarjima | "
            f"{hk['error_doctor'].upper()} — Xato tahlili\n"
            f"• {hk['toggle_hide'].upper()} — Yashirish/ko'rsatish"
        )
        ctk.CTkLabel(
            self,
            text=hk_text,
            text_color=COLOR_MUTED,
            font=("Segoe UI", 10.5),
            wraplength=400,
            justify="left",
        ).pack(anchor="w", padx=16, pady=(10, 14))

        ctk.CTkButton(
            self,
            text="Saqlash",
            fg_color=COLOR_GOLD,
            hover_color=COLOR_GOLD_HOVER,
            text_color="black",
            font=("Segoe UI", 13, "bold"),
            height=36,
            command=self._save,
        ).pack(fill="x", padx=16, pady=(4, 14))

        self.grab_set()
        self.focus_force()

    def _save(self) -> None:
        self.config.set_opacity(float(self.alpha_slider.get()))
        self.on_saved()
        self.destroy()


class GeminiOverlayApp(ctk.CTk):
    ICON_SIZE = 44
    EXPANDED_W = 460
    EXPANDED_H = 505

    def __init__(
        self,
        config: ConfigManager,
        router: BrainRouter,
        guard: SecurityGuard,
    ) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")

        self.config = config
        self.router = router
        self.guard = guard
        self.recorder = VoiceRecorder(max_duration_sec=45.0)
        self.own_pid = os.getpid()
        self.last_external_hwnd = 0

        self.is_expanded = False
        self.is_hidden = False
        self.is_busy = False
        self._capturing = False
        self.use_web_bridge = True
        self.last_reply = ""

        self._web_mode_map: dict[str, str] = {
            "⚡ Fastkor": "fast",
            "✨ O'rtacha": "auto",
            "💎 Neon": "neon",
            "🧠 Pro": "pro",
            "💭 Fikrlash": "thinking",
        }
        self._current_mode_label = "⚡ Fastkor"

        self._task_seq = 0
        self._task_start_mono = 0.0
        self._base_status_text = ""
        self._cancel_event = threading.Event()
        self._voice_session_active = False
        self._pending_confirm_id: Optional[int] = None
        self._pending_confirm_cb: Optional[Callable[[int, bool], None]] = None
        self._hotkey_queue: queue.Queue[str] = queue.Queue()

        self._drag_x = 0
        self._drag_y = 0
        self._press_root_x = 0
        self._press_root_y = 0
        self._was_dragged = False

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", self.config.get_opacity())
        self.configure(fg_color=COLOR_BG)

        self._place_initial_window()
        self._build_ui()
        self.router.bind_monitor_callbacks(self.on_monitor_status, self.on_monitor_log)
        self._register_hotkeys()
        self._poll_hotkey_queue()
        self._track_active_window()
        self._tick_busy_timer()
        self._enable_capture_stealth()

    def _safe_after(self, ms: int, fn: Callable[[], None]) -> None:
        try:
            self.after(ms, fn)
        except Exception:
            pass

    def _tick_busy_timer(self) -> None:
        if self.is_busy and self._task_start_mono > 0.0 and self._base_status_text:
            elapsed = max(0.0, time.monotonic() - self._task_start_mono)
            self.status_lbl.configure(
                text=f"Holat: {self._base_status_text} ({elapsed:.1f}s)"
            )
        self._safe_after(250, self._tick_busy_timer)

    def _track_active_window(self) -> None:
        hwnd = get_foreground_hwnd()
        if hwnd and get_hwnd_pid(hwnd) != self.own_pid and not is_system_window(hwnd):
            self.last_external_hwnd = hwnd
        self._safe_after(400, self._track_active_window)

    def get_last_external_hwnd(self) -> int:
        return self.last_external_hwnd

    def set_last_external_hwnd(self, hwnd: int) -> None:
        if hwnd and get_hwnd_pid(hwnd) != self.own_pid and not is_system_window(hwnd):
            self.last_external_hwnd = hwnd

    def _get_top_hwnd(self) -> int:
        try:
            frame_hex = self.wm_frame()
            if frame_hex:
                hwnd = int(frame_hex, 16)
                if hwnd:
                    return hwnd
        except Exception:
            pass
        try:
            wid = int(self.winfo_id())
            parent = int(user32.GetParent(wid))
            return parent if parent else wid
        except Exception:
            return 0

    def _do_hide_overlay(self) -> None:
        if self.is_hidden:
            return
        hwnd = self._get_top_hwnd()
        if hwnd:
            user32.ShowWindow(hwnd, SW_HIDE)
        else:
            self.withdraw()
        self.update_idletasks()

    def _do_show_overlay_no_activate(self) -> None:
        if self.is_hidden:
            return
        hwnd = self._get_top_hwnd()
        if hwnd:
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            user32.SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
        else:
            self.deiconify()
            self.attributes("-topmost", True)
        self.update_idletasks()


    def _enable_capture_stealth(self) -> None:
        hwnd = self._get_top_hwnd()
        if not hwnd:
            return
        try:
            user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            logger.debug("SetWindowDisplayAffinity xatosi", exc_info=True)

    def _apply_passthrough_style(self, enabled: bool) -> None:
        hwnd = self._get_top_hwnd()
        if not hwnd:
            return
        try:
            get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
            set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
            ex_style = int(get_long(hwnd, GWL_EXSTYLE))
            new_style = (ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT) if enabled else (ex_style & ~WS_EX_TRANSPARENT)
            if new_style != ex_style:
                set_long(hwnd, GWL_EXSTYLE, new_style)
                user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | 0x0020)
        except Exception:
            logger.debug("Passthrough stil xatosi", exc_info=True)

    def set_mcp_passthrough(self, enabled: bool) -> None:
        flag = bool(enabled)
        if threading.current_thread() is threading.main_thread():
            self._apply_passthrough_style(flag)
            return
        ev = threading.Event()
        self._safe_after(0, lambda: (self._apply_passthrough_style(flag), ev.set()))
        ev.wait(timeout=1.5)

    def hide_overlay_sync(self) -> None:
        if threading.current_thread() is threading.main_thread():
            self._do_hide_overlay()
            return
        ev = threading.Event()
        self._safe_after(0, lambda: (self._do_hide_overlay(), ev.set()))
        ev.wait(timeout=1.5)

    def show_overlay_sync(self) -> None:
        if threading.current_thread() is threading.main_thread():
            self._do_show_overlay_no_activate()
            return
        ev = threading.Event()
        self._safe_after(0, lambda: (self._do_show_overlay_no_activate(), ev.set()))
        ev.wait(timeout=1.5)

    def capture_screen_clean(self) -> Optional[Image.Image]:
        self.hide_overlay_sync()
        time.sleep(0.14)
        try:
            return capture_full_screen()
        finally:
            self.show_overlay_sync()

    def _place_initial_window(self) -> None:
        bounds = get_virtual_screen_bounds()
        v_left, v_top = bounds["left"], bounds["top"]
        v_right = v_left + bounds["width"]
        v_bottom = v_top + bounds["height"]

        saved_x, saved_y = self.config.get_window_position()
        if saved_x is None:
            screen_w = self.winfo_screenwidth()
            x = max(10, screen_w - self.ICON_SIZE - 24)
        else:
            x = max(v_left, min(saved_x, v_right - self.ICON_SIZE))
        y = max(v_top, min(saved_y, v_bottom - self.ICON_SIZE))

        self.geometry(f"{self.ICON_SIZE}x{self.ICON_SIZE}{x:+d}{y:+d}")

    def _build_ui(self) -> None:
        self.mini_frame = ctk.CTkFrame(
            self,
            width=self.ICON_SIZE,
            height=self.ICON_SIZE,
            fg_color=COLOR_CARD,
            border_width=1.8,
            border_color=COLOR_GOLD,
            corner_radius=22,
        )
        self.mini_frame.pack(fill="both", expand=True)
        self.mini_frame.pack_propagate(False)

        self.mini_icon = ctk.CTkLabel(
            self.mini_frame,
            text="✦",
            text_color=COLOR_GOLD,
            font=("Segoe UI", 20, "bold"),
            cursor="hand2",
        )
        self.mini_icon.place(relx=0.5, rely=0.5, anchor="center")

        for w in (self.mini_frame, self.mini_icon):
            w.bind("<ButtonPress-1>", self._on_mini_press)
            w.bind("<B1-Motion>", self._on_mini_drag)
            w.bind("<ButtonRelease-1>", self._on_mini_release)

        self.main_frame = ctk.CTkFrame(
            self,
            fg_color=COLOR_CARD,
            border_width=1.5,
            border_color=COLOR_GOLD,
            corner_radius=14,
        )

        self.top_bar = ctk.CTkFrame(self.main_frame, fg_color="transparent", height=40)
        self.top_bar.pack(fill="x", padx=8, pady=2)

        self.status_dot = ctk.CTkLabel(
            self.top_bar, text="●", text_color=COLOR_OK, font=("Segoe UI", 11)
        )
        self.status_dot.pack(side="left", padx=(2, 4))

        self.title_lbl = ctk.CTkLabel(
            self.top_bar,
            text="✦ GEMINI PRO",
            text_color=COLOR_GOLD,
            font=("Segoe UI", 12, "bold"),
            cursor="fleur",
        )
        self.title_lbl.pack(side="left", padx=(0, 6))

        for widget in (self.top_bar, self.title_lbl, self.status_dot):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._on_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)

        btn_style = dict(
            width=26,
            height=26,
            fg_color=COLOR_INPUT,
            hover_color="#2A2A35",
            text_color=COLOR_GOLD,
            corner_radius=8,
            font=("Segoe UI", 12),
        )

        self.close_btn = ctk.CTkButton(
            self.top_bar,
            text="✕",
            width=24,
            height=26,
            fg_color="transparent",
            hover_color="#3A1515",
            text_color=COLOR_MUTED,
            corner_radius=8,
            command=self.quit_app,
        )
        self.close_btn.pack(side="right", padx=(2, 0))

        self.collapse_btn = ctk.CTkButton(
            self.top_bar, text="▲", command=self.toggle_expand, **btn_style
        )
        self.collapse_btn.pack(side="right", padx=2)

        self.settings_btn = ctk.CTkButton(
            self.top_bar, text="⚙", command=self.open_settings, **btn_style
        )
        self.settings_btn.pack(side="right", padx=2)

        self.error_btn = ctk.CTkButton(
            self.top_bar, text="🩺", command=self.start_error_doctor, **btn_style
        )
        self.error_btn.pack(side="right", padx=2)

        self.full_scan_btn = ctk.CTkButton(
            self.top_bar, text="👁", command=self.start_full_translate, **btn_style
        )
        self.full_scan_btn.pack(side="right", padx=2)

        self.snip_btn = ctk.CTkButton(
            self.top_bar, text="✂", command=self.start_snip_translate, **btn_style
        )
        self.snip_btn.pack(side="right", padx=2)

        self.mic_btn = ctk.CTkButton(
            self.top_bar, text="🎤", command=self.toggle_voice_recording, **btn_style
        )
        self.mic_btn.pack(side="right", padx=2)

        self.body_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        self.body_frame.pack(fill="both", expand=True)

        # ---- MODEL, AVTONOM REJIM VA YANGI CHAT PANELI ----
        mode_bar = ctk.CTkFrame(self.body_frame, fg_color="transparent")
        mode_bar.pack(fill="x", padx=8, pady=(2, 4))

        self.web_mode_var = ctk.StringVar(value=self._current_mode_label)
        self.web_mode_menu = ctk.CTkOptionMenu(
            mode_bar,
            values=list(self._web_mode_map.keys()),
            variable=self.web_mode_var,
            width=132,
            height=26,
            fg_color=COLOR_INPUT,
            button_color="#2A2A35",
            button_hover_color="#3A3A48",
            dropdown_fg_color=COLOR_CARD,
            text_color=COLOR_GOLD,
            font=("Segoe UI", 11, "bold"),
            command=self._on_web_mode_selected,
        )
        self.web_mode_menu.pack(side="left")

        self.autonomy_btn = ctk.CTkButton(
            mode_bar,
            text="🔒 Safe",
            width=96,
            height=26,
            fg_color=COLOR_INPUT,
            hover_color="#2A2A35",
            border_width=1,
            border_color="#3A3A48",
            text_color=COLOR_MUTED,
            font=("Segoe UI", 11, "bold"),
            corner_radius=8,
            command=self.toggle_autonomy_mode,
        )
        self.autonomy_btn.pack(side="left", padx=(6, 0))

        self.new_chat_btn = ctk.CTkButton(
            mode_bar,
            text="＋ Yangi",
            width=82,
            height=26,
            fg_color=COLOR_INPUT,
            hover_color="#2A2A35",
            border_width=1,
            border_color=COLOR_GOLD,
            text_color=COLOR_GOLD,
            font=("Segoe UI", 11, "bold"),
            corner_radius=8,
            command=self.start_new_web_chat,
        )
        self.new_chat_btn.pack(side="right")

        # ---- FAOL ORQA FON KUZATUVCHISI PANELI ----
        self.monitor_frame = ctk.CTkFrame(
            self.body_frame,
            fg_color="#12221B",
            border_width=1,
            border_color=COLOR_OK,
            corner_radius=8,
        )
        self.monitor_lbl = ctk.CTkLabel(
            self.monitor_frame,
            text="👁 Kuzatuv faol",
            text_color=COLOR_OK,
            font=("Segoe UI", 10.5, "bold"),
            anchor="w",
        )
        self.monitor_lbl.pack(side="left", fill="x", expand=True, padx=(8, 4), pady=4)

        ctk.CTkButton(
            self.monitor_frame,
            text="⏹ To'xtatish",
            width=82,
            height=22,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            text_color="white",
            font=("Segoe UI", 10, "bold"),
            corner_radius=6,
            command=self.stop_background_monitor,
        ).pack(side="right", padx=6, pady=4)

        self.chat_box = ctk.CTkTextbox(
            self.body_frame,
            fg_color=COLOR_BG,
            text_color=COLOR_TEXT,
            font=("Segoe UI", 12),
            wrap="word",
            corner_radius=10,
            border_width=1,
            border_color="#252530",
        )
        self.chat_box.pack(fill="both", expand=True, padx=8, pady=(2, 6))

        hk = self.config.get_hotkeys()
        self._append_log(
            "Tizim",
            "Tayyor! (Avtonom Brauzer Pro Agent)\n"
            f"• 🎤 ({hk['voice_command'].upper()}) — Ovozli buyruq | ✂ ({hk['snip_translate'].upper()}) — Tarjima | 🩺 ({hk['error_doctor'].upper()}) — Xato\n"
            "• Ko'p faylli VS Code loyihalari yoki avto-javob uchun tepadan '🤖 Autonomous' rejimini yoqing",
        )

        # ---- QIZIL ZONA TASDIQLASH PANELI ----
        self.confirm_frame = ctk.CTkFrame(
            self.body_frame,
            fg_color="#241515",
            border_width=1.2,
            border_color=COLOR_DANGER,
            corner_radius=10,
        )
        self.confirm_title = ctk.CTkLabel(
            self.confirm_frame,
            text="⚠ Approve kerak",
            text_color=COLOR_GOLD,
            font=("Segoe UI", 12, "bold"),
            anchor="w",
        )
        self.confirm_title.pack(fill="x", padx=10, pady=(6, 2))

        self.confirm_desc = ctk.CTkLabel(
            self.confirm_frame,
            text="",
            text_color=COLOR_TEXT,
            font=("Segoe UI", 11),
            justify="left",
            wraplength=410,
            anchor="w",
        )
        self.confirm_desc.pack(fill="x", padx=10, pady=(0, 6))

        confirm_btns = ctk.CTkFrame(self.confirm_frame, fg_color="transparent")
        confirm_btns.pack(fill="x", padx=10, pady=(0, 8))

        ctk.CTkButton(
            confirm_btns,
            text="✓ Approve",
            height=28,
            fg_color=COLOR_OK,
            hover_color=COLOR_OK_HOVER,
            text_color="black",
            font=("Segoe UI", 11, "bold"),
            command=lambda: self._resolve_confirmation(True),
        ).pack(side="left", expand=True, fill="x", padx=(0, 4))

        ctk.CTkButton(
            confirm_btns,
            text="✕ Bekor qilish",
            height=28,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            text_color="white",
            font=("Segoe UI", 11, "bold"),
            command=lambda: self._resolve_confirmation(False),
        ).pack(side="right", expand=True, fill="x", padx=(4, 0))

        self.tools_row = ctk.CTkFrame(self.body_frame, fg_color="transparent")
        self.tools_row.pack(fill="x", padx=8, pady=(0, 6))

        self.status_lbl = ctk.CTkLabel(
            self.tools_row,
            text=f"Holat: Tayyor ({self._current_mode_label})",
            text_color=COLOR_MUTED,
            font=("Segoe UI", 11),
        )
        self.status_lbl.pack(side="left")

        ctk.CTkButton(
            self.tools_row,
            text="Clear",
            width=66,
            height=22,
            fg_color=COLOR_INPUT,
            hover_color="#2A2A35",
            text_color=COLOR_MUTED,
            font=("Segoe UI", 10),
            command=self.clear_chat,
        ).pack(side="right", padx=(4, 0))

        ctk.CTkButton(
            self.tools_row,
            text="Copy",
            width=72,
            height=22,
            fg_color=COLOR_INPUT,
            hover_color="#2A2A35",
            text_color=COLOR_GOLD,
            font=("Segoe UI", 10),
            command=self.copy_last_reply,
        ).pack(side="right")

        input_row = ctk.CTkFrame(self.body_frame, fg_color="transparent")
        input_row.pack(fill="x", padx=8, pady=(0, 8))

        self.entry = ctk.CTkEntry(
            input_row,
            placeholder_text="Buyruq yozing yoki 🎤 bosing...",
            fg_color=COLOR_INPUT,
            border_color=COLOR_GOLD,
            border_width=1,
            text_color=COLOR_TEXT,
            height=34,
        )
        self.entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.entry.bind("<Return>", lambda _e: self.send_text_prompt())

        self.send_btn = ctk.CTkButton(
            input_row,
            text="➤",
            width=38,
            height=34,
            fg_color=COLOR_GOLD,
            hover_color=COLOR_GOLD_HOVER,
            text_color="black",
            font=("Segoe UI", 14, "bold"),
            command=self._on_send_or_stop,
        )
        self.send_btn.pack(side="right")

    # ---- Avtonom rejim va Kuzatuvchi boshqaruvi ----
    def toggle_autonomy_mode(self) -> None:
        new_state = not self.guard.is_autonomy_mode()
        self.guard.set_autonomy_mode(new_state)
        if new_state:
            self.autonomy_btn.configure(
                text="🤖 Autonomous",
                fg_color="#173022",
                border_color=COLOR_OK,
                text_color=COLOR_OK,
            )
            self._set_status("🤖 Autonomous rejim yoqildi", COLOR_OK, busy=self.is_busy)
        else:
            self.autonomy_btn.configure(
                text="🔒 Safe",
                fg_color=COLOR_INPUT,
                border_color="#3A3A48",
                text_color=COLOR_MUTED,
            )
            self._set_status("🔒 Safe rejim yoqildi", COLOR_GOLD, busy=self.is_busy)

    def on_monitor_status(self, active: bool, desc: str) -> None:
        def _upd() -> None:
            if active:
                self.monitor_lbl.configure(text=f"👁 Kuzatuv: {desc}")
                self.monitor_frame.pack(fill="x", padx=8, pady=(0, 4), before=self.chat_box)
            else:
                self.monitor_frame.pack_forget()

        self._safe_after(0, _upd)

    def on_monitor_log(self, text: str) -> None:
        def _log() -> None:
            self.last_reply = text
            self._append_log("Avto-Kuzatuv", text)

        self._safe_after(0, _log)

    def stop_background_monitor(self) -> None:
        msg = self.router.stop_monitor()
        if msg:
            self._append_log("Tizim", f"⏹ {msg}")

    # ---- Model almashtirish va Yangi chat ----
    def _on_web_mode_selected(self, label: str) -> None:
        if self.is_busy or self._capturing:
            self.web_mode_var.set(self._current_mode_label)
            return
        self._current_mode_label = label
        mode_key = self._web_mode_map.get(label, "fast")
        self._run_async(
            lambda ev, m=mode_key: self.router.switch_web_mode(
                m, open_new_chat=False, cancel_event=ev
            ),
            f"Rejim o'zgartirilmoqda ({label})",
        )

    def start_new_web_chat(self) -> None:
        if self.is_busy or self._capturing:
            return
        label = self.web_mode_var.get()
        self._current_mode_label = label
        mode_key = self._web_mode_map.get(label, "fast")

        self.chat_box.configure(state="normal")
        self.chat_box.delete("1.0", "end")
        self.chat_box.configure(state="disabled")
        self.last_reply = ""

        self._run_async(
            lambda ev, m=mode_key: self.router.switch_web_mode(
                m, open_new_chat=True, cancel_event=ev
            ),
            f"Yangi chat ochilmoqda ({label})",
        )

    # ---- Yuborish / To'xtatish boshqaruvi ----
    def _on_send_or_stop(self) -> None:
        if self.is_busy:
            self.cancel_current_task()
        else:
            self.send_text_prompt()

    def cancel_current_task(self) -> None:
        elapsed = (
            max(0.0, time.monotonic() - self._task_start_mono)
            if self._task_start_mono > 0.0
            else 0.0
        )
        self._task_seq += 1
        self._task_start_mono = 0.0
        self._base_status_text = ""
        self._cancel_event.set()
        self._voice_session_active = False
        self._capturing = False
        self.guard.cancel_active()

        if self.recorder.is_recording:
            self.recorder.discard()
            self.mic_btn.configure(fg_color=COLOR_INPUT, text="🎤", text_color=COLOR_GOLD)
            self.mini_icon.configure(text="✦", text_color=COLOR_GOLD)

        self._hide_confirm_panel()
        self._append_log("Tizim", f"⏹ Buyruq to'xtatildi ({elapsed:.1f}s).")
        self._set_status(f"Tayyor ({self._current_mode_label})", COLOR_OK, busy=False)

    # ---- Ovozli buyruq yozish ----
    def toggle_voice_recording(self) -> None:
        if (self.is_busy or self._capturing) and not self._voice_session_active:
            return

        if not self._voice_session_active:
            if not self.recorder.is_available():
                self.toggle_expand(force_open=True)
                self._append_log(
                    "Xato",
                    "Ovoz yozish uchun 'sounddevice' kerak: pip install sounddevice",
                )
                return
            try:
                self._voice_session_active = True
                self.recorder.start(
                    on_auto_stop=lambda: self._hotkey_queue.put("voice_auto_stop")
                )
                self.mic_btn.configure(fg_color=COLOR_DANGER, text="⏹", text_color="white")
                self.mini_icon.configure(text="🎤", text_color=COLOR_DANGER)
                self._task_start_mono = time.monotonic()
                self._set_status("Eshitmoqdaman... (maks 45s)", COLOR_DANGER, busy=True)
            except Exception as e:
                self._voice_session_active = False
                self.toggle_expand(force_open=True)
                self._append_log("Xato", f"Mikrofon xatosi: {e}")
        else:
            self._finish_voice_recording()

    def _finish_voice_recording(self) -> None:
        if not self._voice_session_active:
            return
        self._voice_session_active = False

        result = self.recorder.stop_and_get_result()
        self.mic_btn.configure(fg_color=COLOR_INPUT, text="🎤", text_color=COLOR_GOLD)
        self.mini_icon.configure(text="✦", text_color=COLOR_GOLD)

        if not result.wav_bytes:
            self._task_start_mono = 0.0
            self._set_status(result.reason or "Ovoz yozilmadi", COLOR_MUTED, busy=False)
            return

        self.is_hidden = False
        self.deiconify()
        self.toggle_expand(force_open=True)
        note = " (45s limit)" if result.limit_reached else ""
        self._append_log(
            "Siz", f"🎤 [Ovozli buyruq — {result.duration_sec:.1f}s{note}]"
        )
        self._run_async(
            lambda ev, b=result.wav_bytes: self.router.process_voice_command(
                b, use_web_bridge=True, cancel_event=ev
            ),
            "Ovozli buyruq bajarilmoqda",
        )

    # ---- SecurityGuard UI tasdiqlash ----
    def show_confirmation_request(
        self,
        req_id: int,
        title: str,
        details: str,
        submit_cb: Callable[[int, bool], None],
    ) -> None:
        def _open() -> None:
            if not self.guard.is_request_active(req_id):
                return
            self.toggle_expand(force_open=True)
            self._pending_confirm_id = req_id
            self._pending_confirm_cb = submit_cb
            self.confirm_title.configure(text=f"⚠ {title}")
            self.confirm_desc.configure(text=details)
            self.confirm_frame.pack(fill="x", padx=8, pady=(0, 6), before=self.tools_row)
            self._set_status("Approve kutilmoqda", COLOR_DANGER, busy=True)

        self._safe_after(0, _open)

    def close_confirmation_request(self, req_id: int, reason: str) -> None:
        def _close() -> None:
            if self._pending_confirm_id == req_id:
                self._hide_confirm_panel()
                if reason:
                    self._set_status(reason, COLOR_MUTED, busy=self.is_busy)

        self._safe_after(0, _close)

    def _hide_confirm_panel(self) -> None:
        self.confirm_frame.pack_forget()
        self._pending_confirm_id = None
        self._pending_confirm_cb = None

    def _resolve_confirmation(self, approved: bool) -> None:
        req_id = self._pending_confirm_id
        cb = self._pending_confirm_cb
        self._hide_confirm_panel()
        if req_id is not None and cb is not None:
            cb(req_id, approved)
            self._set_status(
                "Bajarilmoqda" if approved else "Bekor qilindi",
                COLOR_GOLD if approved else COLOR_MUTED,
                busy=self.is_busy,
            )

    # ---- Kichkina ikonka uchun Bosish / Surish ----
    def _on_mini_press(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.winfo_x()
        self._drag_y = event.y_root - self.winfo_y()
        self._press_root_x = event.x_root
        self._press_root_y = event.y_root
        self._was_dragged = False

    def _on_mini_drag(self, event: tk.Event) -> None:
        if (
            abs(event.x_root - self._press_root_x) > 4
            or abs(event.y_root - self._press_root_y) > 4
        ):
            self._was_dragged = True
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        self.geometry(f"{x:+d}{y:+d}")

    def _on_mini_release(self, _event: tk.Event) -> None:
        if self._was_dragged:
            self.config.save_position(self.winfo_x(), self.winfo_y())
        else:
            self.toggle_expand(force_open=True)
            self.focus_force()
            self.entry.focus_set()

    # ---- Global Tezkor Tugmalar ----
    def _register_hotkeys(self) -> None:
        hk = self.config.get_hotkeys()
        mappings = [
            (hk["toggle_expand"], "toggle_expand"),
            (hk["snip_translate"], "snip_translate"),
            (hk["error_doctor"], "error_doctor"),
            (hk["voice_command"], "voice_command"),
            (hk["toggle_hide"], "toggle_hide"),
        ]
        for combo, action in mappings:
            try:
                keyboard.add_hotkey(
                    combo, lambda a=action: self._hotkey_queue.put(a), suppress=False
                )
            except Exception as e:
                logger.warning("Hotkey (%s) ulanmadi: %s", combo, e)

    def _poll_hotkey_queue(self) -> None:
        try:
            while True:
                action = self._hotkey_queue.get_nowait()
                if action == "toggle_expand":
                    self._handle_expand_hotkey()
                elif action == "snip_translate":
                    self.start_snip_translate()
                elif action == "error_doctor":
                    self.start_error_doctor()
                elif action == "voice_command":
                    self.toggle_voice_recording()
                elif action == "voice_auto_stop":
                    if self._voice_session_active:
                        self._finish_voice_recording()
                elif action == "toggle_hide":
                    self.toggle_hide()
        except queue.Empty:
            pass
        self._safe_after(50, self._poll_hotkey_queue)

    def _handle_expand_hotkey(self) -> None:
        if self.is_hidden:
            self.is_hidden = False
            self.deiconify()
        self.toggle_expand(force_open=True)
        self.focus_force()
        self.entry.focus_set()

    # ---- Oynani surish va yig'ish ----
    def _start_drag(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.winfo_x()
        self._drag_y = event.y_root - self.winfo_y()

    def _on_drag(self, event: tk.Event) -> None:
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        self.geometry(f"{x:+d}{y:+d}")

    def _end_drag(self, _event: tk.Event) -> None:
        self.config.save_position(self.winfo_x(), self.winfo_y())

    def toggle_hide(self) -> None:
        if self.is_hidden:
            self.deiconify()
            self.attributes("-topmost", True)
            self.is_hidden = False
        else:
            self.withdraw()
            self.is_hidden = True

    def toggle_expand(self, force_open: bool = False) -> None:
        if self.is_hidden:
            self.deiconify()
            self.is_hidden = False

        if force_open and self.is_expanded:
            return

        self.is_expanded = True if force_open else (not self.is_expanded)
        x, y = self.winfo_x(), self.winfo_y()
        bounds = get_virtual_screen_bounds()
        v_left, v_top = bounds["left"], bounds["top"]
        v_right = v_left + bounds["width"]
        v_bottom = v_top + bounds["height"]

        if self.is_expanded:
            self.mini_frame.pack_forget()
            self.main_frame.pack(fill="both", expand=True)
            open_x = max(v_left, min(x, v_right - self.EXPANDED_W - 8))
            open_y = max(v_top, min(y, v_bottom - self.EXPANDED_H - 8))
            self.geometry(f"{self.EXPANDED_W}x{self.EXPANDED_H}{open_x:+d}{open_y:+d}")
        else:
            self.main_frame.pack_forget()
            self.mini_frame.pack(fill="both", expand=True)
            saved_x, saved_y = self.config.get_window_position()
            icon_x = saved_x if saved_x is not None else x
            icon_y = saved_y if saved_y is not None else y
            icon_x = max(v_left, min(icon_x, v_right - self.ICON_SIZE))
            icon_y = max(v_top, min(icon_y, v_bottom - self.ICON_SIZE))
            self.geometry(f"{self.ICON_SIZE}x{self.ICON_SIZE}{icon_x:+d}{icon_y:+d}")

    # ---- Chat va Holat ----
    def _set_status(self, text: str, color: str = COLOR_OK, busy: bool = False) -> None:
        self.is_busy = busy
        self._base_status_text = text if busy else ""
        self.status_dot.configure(text_color=color)
        if not self._voice_session_active:
            self.mini_icon.configure(text_color=COLOR_GOLD if not busy else COLOR_OK)
        self.status_lbl.configure(text=f"Holat: {text}")

        if busy:
            self.send_btn.configure(
                text="⏹",
                fg_color=COLOR_DANGER,
                hover_color=COLOR_DANGER_HOVER,
                text_color="white",
            )
        else:
            self.send_btn.configure(
                text="➤",
                fg_color=COLOR_GOLD,
                hover_color=COLOR_GOLD_HOVER,
                text_color="black",
            )

    def _append_log(self, sender: str, message: str) -> None:
        self.chat_box.configure(state="normal")
        prefix = (
            f"\n[{sender}]\n"
            if self.chat_box.get("1.0", "end").strip()
            else f"[{sender}]\n"
        )
        self.chat_box.insert("end", f"{prefix}{message}\n")
        self.chat_box.see("end")
        self.chat_box.configure(state="disabled")

    def clear_chat(self) -> None:
        self.chat_box.configure(state="normal")
        self.chat_box.delete("1.0", "end")
        self.chat_box.configure(state="disabled")
        self.last_reply = ""
        self.router.clear_history()
        self._set_status("Chat tozalandi (keyingi so'rov yangi chatda)", COLOR_OK, busy=self.is_busy)

    def copy_last_reply(self) -> None:
        if not self.last_reply:
            return
        try:
            pyperclip.copy(self.last_reply)
            self._set_status("Nusxalandi!", COLOR_OK, busy=self.is_busy)
        except Exception:
            pass

    def open_settings(self) -> None:
        self.toggle_expand(force_open=True)
        SettingsDialog(self, self.config, on_saved=self._on_settings_saved)

    def _on_settings_saved(self) -> None:
        self.attributes("-alpha", self.config.get_opacity())
        self._set_status("Sozlamalar saqlandi", COLOR_OK, busy=self.is_busy)

    # ---- Asosiy funksiyalar ----
    def start_snip_translate(self) -> None:
        if self.is_busy or self._capturing:
            return
        self._capturing = True
        self.withdraw()
        self.update_idletasks()
        self._safe_after(
            120,
            lambda: SnippingOverlay(
                self,
                on_selected=self._on_region_selected,
                on_cancel=self._on_snip_canceled,
            ),
        )

    def _on_snip_canceled(self) -> None:
        self._capturing = False
        if not self.is_hidden:
            self.deiconify()

    def _on_region_selected(self, rect: tuple[int, int, int, int]) -> None:
        self._safe_after(140, lambda: self._capture_and_run_region(rect))

    def _capture_and_run_region(self, rect: tuple[int, int, int, int]) -> None:
        self._capturing = False
        try:
            img = capture_region(*rect)
        except Exception as e:
            self.deiconify()
            self.toggle_expand(force_open=True)
            self._append_log("Xato", f"Hududni olishda xato: {e}")
            return

        self.is_hidden = False
        self.deiconify()
        self.toggle_expand(force_open=True)
        self._append_log("Siz", "✂ [Belgilangan hudud tarjimasi]")
        self._run_async(
            lambda ev: self.router.translate_image(
                img, is_region=True, use_web_bridge=True, cancel_event=ev
            ),
            "Tarjima qilinmoqda",
        )

    def start_full_translate(self) -> None:
        if self.is_busy or self._capturing:
            return
        self._capturing = True
        self.withdraw()
        self.update_idletasks()
        self._safe_after(180, self._capture_and_run_full)

    def _capture_and_run_full(self) -> None:
        self._capturing = False
        try:
            img = capture_full_screen()
        except Exception as e:
            self.deiconify()
            self.toggle_expand(force_open=True)
            self._append_log("Xato", f"Ekranni olishda xato: {e}")
            return

        self.is_hidden = False
        self.deiconify()
        self.toggle_expand(force_open=True)
        self._append_log("Siz", "👁 [To'liq ekran tarjimasi]")
        self._run_async(
            lambda ev: self.router.translate_image(
                img, is_region=False, use_web_bridge=True, cancel_event=ev
            ),
            "Ekran tarjima qilinmoqda",
        )

    def start_error_doctor(self) -> None:
        if self.is_busy or self._capturing:
            return
        self._capturing = True
        self.withdraw()
        self.update_idletasks()
        self._safe_after(180, self._capture_and_run_error_doctor)

    def _capture_and_run_error_doctor(self) -> None:
        self._capturing = False
        try:
            img = capture_full_screen()
            clip_text = get_clipboard_text()
        except Exception as e:
            self.deiconify()
            self.toggle_expand(force_open=True)
            self._append_log("Xato", f"Ekranni skanerlashda xato: {e}")
            return

        self.is_hidden = False
        self.deiconify()
        self.toggle_expand(force_open=True)
        self._append_log("Siz", "🩺 [Error Doctor — Xatolik tahlili]")
        self._run_async(
            lambda ev: self.router.diagnose_error(
                img, clip_text, use_web_bridge=True, cancel_event=ev
            ),
            "Xato tahlil qilinmoqda",
        )

    def send_text_prompt(self) -> None:
        if self.is_busy or self._capturing:
            return
        prompt = self.entry.get().strip()
        if not prompt:
            return
        self.entry.delete(0, "end")
        self._append_log("Siz", prompt)
        self._run_async(
            lambda ev, p=prompt: self.router.chat(
                p, use_web_bridge=True, cancel_event=ev
            ),
            f"Bajarilmoqda ({self._current_mode_label})",
        )

    def _run_async(
        self, task: Callable[[threading.Event], str], status_text: str
    ) -> None:
        self._task_seq += 1
        my_seq = self._task_seq
        self._task_start_mono = time.monotonic()
        cancel_ev = threading.Event()
        self._cancel_event = cancel_ev
        self._set_status(status_text, COLOR_GOLD, busy=True)

        def worker() -> None:
            try:
                result = task(cancel_ev)
                if my_seq == self._task_seq and not cancel_ev.is_set():
                    self._safe_after(
                        0, lambda res=result, s=my_seq: self._on_task_done(res, s)
                    )
            except Exception as e:
                err_msg = str(e)
                logger.exception("Fon jarayonida xato:")
                if my_seq == self._task_seq and not cancel_ev.is_set():
                    self._safe_after(
                        0, lambda msg=err_msg, s=my_seq: self._on_task_error(msg, s)
                    )

        threading.Thread(target=worker, daemon=True).start()

    def _on_task_done(self, result: str, seq: int) -> None:
        if seq != self._task_seq:
            return
        elapsed = (
            max(0.1, time.monotonic() - self._task_start_mono)
            if self._task_start_mono > 0.0
            else 0.0
        )
        self._task_start_mono = 0.0
        self.last_reply = result
        self._append_log(f"Gemini • {elapsed:.1f}s", result)
        self._set_status(
            f"Tayyor ({self._current_mode_label}) • {elapsed:.1f}s",
            COLOR_OK,
            busy=False,
        )

    def _on_task_error(self, error_msg: str, seq: int) -> None:
        if seq != self._task_seq:
            return
        elapsed = (
            max(0.1, time.monotonic() - self._task_start_mono)
            if self._task_start_mono > 0.0
            else 0.0
        )
        self._task_start_mono = 0.0
        self._append_log(f"Xato • {elapsed:.1f}s", error_msg)
        self._set_status(f"Xatolik • {elapsed:.1f}s", COLOR_DANGER, busy=False)

    def quit_app(self) -> None:
        self._cancel_event.set()
        self._voice_session_active = False
        self._capturing = False
        self.router.stop_monitor(silent=True)
        self.guard.cancel_active()
        self.recorder.discard()

        if not self.is_expanded:
            try:
                self.config.save_position(self.winfo_x(), self.winfo_y())
            except Exception:
                pass
        try:
            keyboard.unhook_all()
        except Exception:
            pass
        try:
            logging.shutdown()
        except Exception:
            pass
        try:
            self.withdraw()
            self.destroy()
        except Exception:
            pass
        os._exit(0)