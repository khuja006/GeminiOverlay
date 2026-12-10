import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable, Optional

from PIL import Image

from agent_manager import AgentManager
from config_manager import ConfigManager
from pc_tools import (
    PCToolkit,
    SCREENSHOT_SIGNAL,
    capture_full_screen,
    image_to_jpeg_bytes,
)
from web_bridge import ChromeWebBridge

logger = logging.getLogger("GeminiOverlay")

KNOWN_TOOLS: frozenset[str] = frozenset(
    {
        "insert_code_to_editor",
        "create_file_and_open",
        "read_file",
        "patch_file",
        "list_directory",
        "open_folder_in_vscode",
        "open_notepad_note",
        "open_app",
        "focus_app",
        "open_website",
        "play_youtube_video",
        "inspect_screen",
        "send_telegram_message",
        "gui_click",
        "gui_scroll",
        "gui_type_text",
        "gui_press_hotkey",
        "wait_seconds",
        "install_app_winget",
        "run_terminal_command",
        "start_background_monitor",
        "stop_background_monitor",
        "hire_agent",
        "install_capability",
        "run_plugin",
        "list_capabilities",
        "connect_mcp_server",
        "call_mcp_tool",
    }
)

WEB_AGENT_PROTOCOL = (
    "[BOSH AGENT — SUPERVISOR]\n"
    "Sen Windows kompyuterining Bosh Agentisan. Buyruqni shunchaki o'qib javob berib ketma — "
    "har bir qadamni bajar, tekshir, xato bo'lsa tuzat yoki boshqa agentga topshir.\n"
    "JSON FORMAT:\n"
    '1 ta amal: {"tool":"nomi","args":{...},"done":true|false}\n'
    'Guruhli amal: {"actions":[{"tool":"...","args":{...}},...],"done":true|false}\n'
    "QOIDALAR:\n"
    "- JSON javobni HAR DOIM ```json ... ``` kod bloki ichida yoz (aks holda Markdown __file__ va qoshtirnoqlarni buzadi).\n"
    '- "hire_agent" muvaffaqiyatli hisobot qaytargandan keyin, o\'sha ishni qayta "call_mcp_tool" bilan takrorlama — '
    "hisobotdagi ma'lumotni foydalanuvchiga o'zbek tilida tushunarli qilib yetkaz.\n"
    "- Mutaxassis agentlarni yolla: CoderAgent (kod + test + xato tuzatish), TelegramAgent, BrowserAgent, "
    "AfterEffectsAgent (After Effects), TerminalAgent, WindowsUIAgent.\n"
    "- Agar biror agent ishni bajarmasa, noto'g'ri natija bersa yoki bekorchi bo'lsa, fire_agent(role, reason) bilan "
    "ishdan ol va o'rniga boshqa agent yolla yoki o'zing tuzat.\n"
    "- Kod/fayl/dastur/Telegram/brauzer vazifalarida natijani tekshirmasdan va xato qolgan holda \"done\":true qo'yma.\n"
    "VOSITALAR: hire_agent(role,task,context), fire_agent(role,reason), install_capability(name,description,code,pip_packages), "
    "run_plugin(name,args), list_capabilities(), connect_mcp_server(server_name,command,args), call_mcp_tool(server_name,tool_name,arguments), "
    "play_youtube_video(query,browser), open_app(app_name), focus_app(app_name), open_website(url), "
    "create_file_and_open(file_path,content,editor,open_editor), read_file(file_path,start_line,end_line), "
    "patch_file(file_path,old_text,new_text), list_directory(dir_path,max_depth), open_folder_in_vscode(folder_path), "
    "insert_code_to_editor(code,explanation), open_notepad_note(title,content), send_telegram_message(username,message), "
    "inspect_screen(), gui_click(x_norm,y_norm,button,double_click), gui_scroll(clicks,x_norm,y_norm), "
    "gui_type_text(text,press_enter), gui_press_hotkey(keys), wait_seconds(seconds), "
    "run_terminal_command(command,cwd), install_app_winget(app_query), start_background_monitor(instruction,interval_sec), stop_background_monitor().\n"
    "Oddiy savol bo'lsa o'zbek tilida qisqa javob ber. Buyruq:\n"
)


class BrainRouter:
    """Ierarxik Bosh Agent (Supervisor), Sub-Agentlar va MCP qo'llab-quvvatlovchi marshrutizator."""

    def __init__(self, config: ConfigManager, toolkit: PCToolkit) -> None:
        self.config = config
        self.toolkit = toolkit
        self.web_bridge = ChromeWebBridge(cdp_url=config.get_web_bridge_cdp_url())

        self._state_lock = threading.Lock()
        self._agent_busy_lock = threading.Lock()
        self._pending_new_chat = False
        self._web_mode = "fast"
        self._capture_screen_cb: Optional[Callable[[], Optional[Image.Image]]] = None

        self._monitor_stop_ev = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        self._monitor_instruction: str = ""
        self._on_monitor_status: Optional[Callable[[bool, str], None]] = None
        self._on_monitor_log: Optional[Callable[[str], None]] = None

        self.agent_manager = AgentManager(
            config=self.config,
            toolkit=self.toolkit,
            guard=self.toolkit.guard,
            web_bridge=self.web_bridge,
            known_tools=KNOWN_TOOLS,
            parse_payload_fn=self._parse_web_tool_payload,
            save_temp_fn=self._save_temp_bytes,
            cleanup_temp_fn=self._cleanup_temp_file,
        )

        self.toolkit.bind_monitor_handlers(self.start_monitor, self.stop_monitor)

    def bind_screen_capturer(self, cb: Callable[[], Optional[Image.Image]]) -> None:
        self._capture_screen_cb = cb
        self.agent_manager.bind_runtime(capture_cb=cb, get_mode_cb=self.get_web_mode)

    def bind_monitor_callbacks(
        self,
        on_status: Callable[[bool, str], None],
        on_log: Callable[[str], None],
    ) -> None:
        self._on_monitor_status = on_status
        self._on_monitor_log = on_log

    def get_web_mode(self) -> str:
        with self._state_lock:
            return self._web_mode

    def set_web_mode(self, mode: str) -> None:
        cleaned = (mode or "fast").strip().lower()
        with self._state_lock:
            self._web_mode = cleaned

    def switch_web_mode(
        self,
        mode: str,
        open_new_chat: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        self.set_web_mode(mode)
        if open_new_chat:
            with self._state_lock:
                self._pending_new_chat = False
        self.web_bridge.set_cdp_url(self.config.get_web_bridge_cdp_url())
        return self.web_bridge.switch_mode(
            mode=self.get_web_mode(),
            open_new_chat=open_new_chat,
            cancel_event=cancel_event,
        )

    def clear_history(self) -> None:
        with self._state_lock:
            self._pending_new_chat = True

    def _consume_new_chat_flag(self) -> bool:
        with self._state_lock:
            flag = self._pending_new_chat
            self._pending_new_chat = False
            return flag

    # ================= ORQA FON KUZATUVCHISI =================
    def start_monitor(self, instruction: str, interval_sec: int = 25) -> str:
        clean_inst = instruction.strip()
        if not clean_inst:
            return "Xatolik: Kuzatish vazifasi ko'rsatilmadi."

        interval = max(15, min(600, int(interval_sec)))
        self.stop_monitor(silent=True)

        stop_ev = threading.Event()
        with self._state_lock:
            self._monitor_stop_ev = stop_ev
            self._monitor_instruction = clean_inst

        def _loop() -> None:
            logger.info("Fon kuzatuvi boshlandi (%ds): %s", interval, clean_inst)
            while not stop_ev.is_set():
                end_wait = time.monotonic() + interval
                while time.monotonic() < end_wait:
                    if stop_ev.is_set():
                        return
                    time.sleep(0.3)

                if stop_ev.is_set():
                    return

                if not self._agent_busy_lock.acquire(blocking=False):
                    continue
                try:
                    tick_prompt = (
                        f"[AVTONOM KUZATUV TEKSHIRUVI]\n"
                        f"Vazifa: {clean_inst}\n"
                        "Holatni tekshir (kerak bo'lsa TelegramAgent yoki boshqa agent yolla). "
                        "Yangi xabar/ish bo'lsa darhol bajarib hisobot ber. "
                        'Yangilik bo\'lmasa FAQAT "YANGILIK_YOQ" deb yoz.'
                    )
                    res = self._ask_web_agent_locked(
                        prompt=tick_prompt,
                        enable_tools=True,
                        cancel_event=stop_ev,
                    )
                    if (
                        res
                        and "YANGILIK_YOQ" not in res.upper()
                        and res != "Buyruq to'xtatildi."
                        and self._on_monitor_log is not None
                    ):
                        self._on_monitor_log(res)
                except Exception as e:
                    logger.warning("Kuzatuv siklida xato: %s", e)
                finally:
                    self._agent_busy_lock.release()

        t = threading.Thread(target=_loop, name="AutonomousMonitor", daemon=True)
        with self._state_lock:
            self._monitor_thread = t
        t.start()

        if self._on_monitor_status is not None:
            try:
                self._on_monitor_status(True, f"{clean_inst[:45]} ({interval}s)")
            except Exception:
                pass
        return f"Avtonom kuzatuv yoqildi (har {interval}s): {clean_inst}"

    def stop_monitor(self, silent: bool = False) -> str:
        with self._state_lock:
            self._monitor_stop_ev.set()
            was_running = self._monitor_thread is not None and self._monitor_thread.is_alive()
            self._monitor_instruction = ""

        if self._on_monitor_status is not None:
            try:
                self._on_monitor_status(False, "")
            except Exception:
                pass

        if silent:
            return ""
        return "Avtonom kuzatuv to'xtatildi." if was_running else "Faol kuzatuv yo'q edi."

    # ================= YORDAMCHI FUNKSIYALAR =================
    @staticmethod
    def _save_temp_bytes(data: bytes, suffix: str) -> Path:
        fd, tmp_name = tempfile.mkstemp(prefix="gem_ovl_", suffix=suffix)
        os.close(fd)
        p = Path(tmp_name)
        p.write_bytes(data)
        return p

    @staticmethod
    def _cleanup_temp_file(path: Optional[Path]) -> None:
        if path is not None:
            try:
                if path.exists():
                    path.unlink()
            except Exception:
                pass

    @staticmethod
    def _parse_web_tool_payload(
        raw_text: str,
    ) -> Optional[tuple[list[tuple[str, dict[str, Any]]], bool]]:
        if not raw_text:
            return None

        decoder = json.JSONDecoder()
        idx = 0
        length = len(raw_text)

        while idx < length:
            brace_pos = raw_text.find("{", idx)
            if brace_pos == -1:
                break
            try:
                obj, end_pos = decoder.raw_decode(raw_text, brace_pos)
            except json.JSONDecodeError:
                idx = brace_pos + 1
                continue

            if isinstance(obj, dict):
                is_done = bool(obj.get("done", False))
                actions: list[tuple[str, dict[str, Any]]] = []

                if isinstance(obj.get("actions"), list):
                    for item in obj["actions"]:
                        if isinstance(item, dict):
                            t_name = str(item.get("tool") or "").strip()
                            if t_name in KNOWN_TOOLS:
                                t_args = item.get("args")
                                actions.append((t_name, t_args if isinstance(t_args, dict) else {}))
                    if actions:
                        return actions, is_done

                t_name = str(obj.get("tool") or "").strip()
                if t_name in KNOWN_TOOLS:
                    t_args = obj.get("args")
                    return [(t_name, t_args if isinstance(t_args, dict) else {})], is_done

            idx = max(brace_pos + 1, end_pos)

        return None

    # ================= BOSH AGENT SIKLI =================
    def _ask_web_agent(
        self,
        prompt: str,
        image: Optional[Image.Image] = None,
        audio_wav: Optional[bytes] = None,
        enable_tools: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        with self._agent_busy_lock:
            return self._ask_web_agent_locked(
                prompt=prompt,
                image=image,
                audio_wav=audio_wav,
                enable_tools=enable_tools,
                cancel_event=cancel_event,
            )

    def _ask_web_agent_locked(
        self,
        prompt: str,
        image: Optional[Image.Image] = None,
        audio_wav: Optional[bytes] = None,
        enable_tools: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        if cancel_event is not None and cancel_event.is_set():
            return "Buyruq to'xtatildi."

        self.web_bridge.set_cdp_url(self.config.get_web_bridge_cdp_url())
        temp_files: list[Path] = []
        open_new_chat = self._consume_new_chat_flag()
        active_mode = self.get_web_mode()

        try:
            initial_file: Optional[str] = None
            if image is not None:
                jpg_path = self._save_temp_bytes(
                    image_to_jpeg_bytes(image, max_side=1280, quality=75), ".jpg"
                )
                temp_files.append(jpg_path)
                initial_file = str(jpg_path)
            elif audio_wav is not None:
                wav_path = self._save_temp_bytes(audio_wav, ".wav")
                temp_files.append(wav_path)
                initial_file = str(wav_path)

            max_steps = self.config.get_max_tool_steps() if enable_tools else 1
            called_tools: list[str] = []
            last_results_text = ""
            current_prompt = prompt
            current_file = initial_file

            for step in range(max_steps):
                if cancel_event is not None and cancel_event.is_set():
                    return "Buyruq to'xtatildi."

                raw_reply = self.web_bridge.ask_web_gemini(
                    prompt=current_prompt,
                    file_path=current_file,
                    new_chat=(open_new_chat and step == 0),
                    mode=active_mode,
                    system_prefix=(WEB_AGENT_PROTOCOL if (enable_tools and step == 0) else ""),
                    cancel_event=cancel_event,
                )
                current_file = None

                if cancel_event is not None and cancel_event.is_set():
                    return "Buyruq to'xtatildi."

                if not enable_tools:
                    return raw_reply

                parsed = self._parse_web_tool_payload(raw_reply)
                if parsed is None:
                    if ('"tool"' in raw_reply or '"actions"' in raw_reply) and step < max_steps - 1:
                        current_prompt = (
                            "XATO: Yuborgan JSON koding yarim yo'lda uzilib qoldi va yopilmadi. "
                            "Faqat bitta to'liq va yaroqli JSON obyekt yoz!"
                        )
                        continue
                    prefix = f"⚙ [{', '.join(called_tools)}]\n" if called_tools else ""
                    return (prefix + raw_reply).strip()

                actions, is_done = parsed
                step_logs: list[str] = []
                had_error = False
                requested_screenshot = False

                for tool_name, tool_args in actions:
                    if cancel_event is not None and cancel_event.is_set():
                        return "Buyruq to'xtatildi."

                    if tool_name == "hire_agent":
                        role_label = str(tool_args.get("role") or "Agent")
                        called_tools.append(f"hire_agent:{role_label}")
                    else:
                        called_tools.append(tool_name)

                    result_str = self.toolkit.execute_tool(
                        tool_name, tool_args, cancel_event=cancel_event
                    )

                    if cancel_event is not None and cancel_event.is_set():
                        return "Buyruq to'xtatildi."

                    if result_str == SCREENSHOT_SIGNAL:
                        requested_screenshot = True
                        img = (
                            self._capture_screen_cb()
                            if self._capture_screen_cb is not None
                            else capture_full_screen()
                        )
                        if img is not None:
                            snap_path = self._save_temp_bytes(
                                image_to_jpeg_bytes(img, max_side=1280, quality=75), ".jpg"
                            )
                            temp_files.append(snap_path)
                            current_file = str(snap_path)
                            step_logs.append("inspect_screen -> Hozirgi ekran rasmi ilova qilindi.")
                        else:
                            had_error = True
                            step_logs.append("inspect_screen -> Xatolik: Ekran rasmini olib bo'lmadi.")
                    else:
                        if result_str.startswith("Xatolik"):
                            had_error = True
                        step_logs.append(f"{tool_name} -> {result_str}")

                last_results_text = "\n".join(step_logs)

                if is_done and not requested_screenshot and not had_error:
                    return f"⚙ [{', '.join(called_tools)}]\n{last_results_text}"

                if requested_screenshot and current_file is not None:
                    current_prompt = (
                        f"Bajarilgan amallar:\n{last_results_text}\n\n"
                        "Mana yangi ekran tasviri. Keyingi qadamni bajaring (JSON) yoki hamma ish tugagan bo'lsa o'zbek tilida yakuniy hisobot bering."
                    )
                else:
                    current_prompt = (
                        f"Natija:\n{last_results_text}\n\n"
                        "Keyingi bosqich kerak bo'lsa (yoki boshqa mutaxassis agent yollash kerak bo'lsa) JSON bilan davom et; "
                        "barcha talablar bajarilgan bo'lsa o'zbek tilida yakuniy qisqa hisobot yoz."
                    )

            prefix = f"⚙ [{', '.join(called_tools)}]\n" if called_tools else ""
            return f"{prefix}{last_results_text or 'Amallar bajarildi.'}"
        except Exception as e:
            logger.exception("BrainRouter xatoligi:")
            return f"Xatolik: {e}"
        finally:
            for tf in temp_files:
                self._cleanup_temp_file(tf)

    def translate_image(
        self,
        image: Image.Image,
        is_region: bool = False,
        use_web_bridge: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        if is_region:
            prompt = (
                "Rasmdagi matnni o'zbek tiliga aniq va tabiiy tarjima qil. "
                "Kod yoki texnik atama bo'lsa, asl shaklini saqlab qisqa izoh ber."
            )
        else:
            prompt = (
                "Ekrandagi asosiy xorijiy matnlarni tartibli qilib o'zbek tiliga tarjima qil. "
                "Soat va taskbar kabi tizim elementlarini tashlab ket."
            )
        return self._ask_web_agent(
            prompt=prompt,
            image=image,
            enable_tools=False,
            cancel_event=cancel_event,
        )

    def diagnose_error(
        self,
        image: Image.Image,
        clipboard_text: str = "",
        use_web_bridge: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        extra = f"\n\nBuferdagi matn:\n{clipboard_text}" if clipboard_text else ""
        prompt = (
            "Ekrandagi xatolikni (Error / Warning / Traceback) topib tahlil qil.\n"
            "Javobni 2 qismda ber:\n"
            "1. Sababi: qisqa tushuntirish.\n"
            "2. Yechim: aniq qadamlar yoki buyruq."
            f"{extra}"
        )
        return self._ask_web_agent(
            prompt=prompt,
            image=image,
            enable_tools=False,
            cancel_event=cancel_event,
        )

    def process_voice_command(
        self,
        audio_wav: bytes,
        use_web_bridge: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        prompt = (
            "Ilova qilingan ovozli buyruqni eshit va Bosh Agent sifatida barcha bosqichlarini oxirigacha bajar."
        )
        return self._ask_web_agent(
            prompt=prompt,
            audio_wav=audio_wav,
            enable_tools=True,
            cancel_event=cancel_event,
        )




    def handle_external_web_json(self, raw_reply: str) -> None:
        """Brauzerdagi gemini.google.com chatidan tutilgan JSON buyruqni bajaradi va natijani chatga qaytaradi."""
        parsed = self._parse_web_tool_payload(raw_reply)
        if parsed is None:
            return
        actions, is_done = parsed
        step_logs: list[str] = []
        for tool_name, tool_args in actions:
            res = self.toolkit.execute_tool(tool_name, tool_args)
            if res == SCREENSHOT_SIGNAL:
                res = "Ekran rasmi olindi."
            step_logs.append(f"{tool_name} -> {res}")

        if not is_done and step_logs:
            reply_back = (
                "Natija:\n" + "\n".join(step_logs) +
                "\nKeyingi bosqich kerak bo'lsa JSON bilan davom et; tugagan bo'lsa yakuniy qisqa hisobot yoz."
            )
            self.web_bridge.send_chat_reply(reply_back)

    def start_bidirectional_web_bridge(self) -> None:
        self.web_bridge.enable_incoming_listener(self.handle_external_web_json)

    def chat(
        self,
        prompt: str,
        image: Optional[Image.Image] = None,
        use_web_bridge: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        return self._ask_web_agent(
            prompt=prompt,
            image=image,
            enable_tools=True,
            cancel_event=cancel_event,
        )

# LANGUAGE MIRRORING RULE: Always detect the user's input language automatically. Keep internal JSON tool calls and keys strictly in English, but ALWAYS write final answers, reports, and questions in the exact language the user wrote in.
