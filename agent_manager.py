
def _safe_json_loads(raw_str):
    import json, re
    try:
        return json.loads(raw_str)
    except Exception:
        fixed = re.sub(r'\\(?![\\/"bfnrtu])', r'\\\\', raw_str)
        return json.loads(fixed)

import atexit
from collections import deque
import importlib.util
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Optional

from PIL import Image

from config_manager import ConfigManager
from pc_tools import (
    PCToolkit,
    SCREENSHOT_SIGNAL,
    capture_full_screen,
    image_to_jpeg_bytes,
)
from security_guard import SecurityGuard
from web_bridge import ChromeWebBridge

logger = logging.getLogger("GeminiOverlay")

SPECIALIST_PROFILES: dict[str, str] = {
    "CoderAgent": (
        "Sen katta dasturchi agentisan. Vazifang: loyiha papkasida fayllarni yaratish/tahrirlash "
        "(DesktopCommanderMCP ulangan bo'lsa call_mcp_tool yoki create_file_and_open/patch_file ishlat), "
        "run_terminal_command bilan ishga tushirib tekshirish, xato chiqsa tuzatib qayta test qilish "
        "va oxirida open_folder_in_vscode chaqirish."
    ),
    "TelegramAgent": (
        "Sen Telegram Desktop boshqaruvchi agentisan. Agar telegram MCP ulangan bo'lsa uni ishlat; agar windows_mcp ulangan bo'lsa, HECH QACHON inspect_screen ishlatma ? faqat call_mcp_tool orqali windows_mcp vositalarini (App, Snapshot, Click, Type, Shortcut) ishlat. Eslatma: 4 talik Telegram menyusida user akkaunti maxsus shriftda yozilgan (2-akkaunt qatori, x=105, y=310). Aks holda call_mcp_tool ishlat; "
        "aks holda focus_app('telegram'), inspect_screen(), gui_click/gui_scroll/send_telegram_message bilan ishla."
    ),
    "BrowserAgent": (
        "Sen brauzer va veb-vazifalar agentisan. Playwright MCP ulangan bo'lsa call_mcp_tool ishlat; "
        "aks holda open_website, play_youtube_video, focus_app, inspect_screen va gui vositalari bilan ishla."
    ),
    "TerminalAgent": (
        "Sen Windows tizim va terminal agentisan. DesktopCommanderMCP ulangan bo'lsa call_mcp_tool, "
        "shuningdek run_terminal_command, install_app_winget, list_directory va read_file orqali ishla."
    ),
    "WindowsUIAgent": (
        "Sen Windows oynalari (GUI) agentisan. Windows-MCP ulangan bo'lsa avval call_mcp_tool orqali "
        "UI elementlarini aniq boshqar; aks holda open_app/focus_app, inspect_screen() va gui_click ishlat."
    ),
    "AfterEffectsAgent": (
        "Sen Adobe After Effects agentisan. After Effects MCP ulangan bo'lsa call_mcp_tool ishlat; "
        "aks holda open_app/focus_app, inspect_screen() va gui vositalari orqali boshqar."
    ),
}

SUB_AGENT_PROTOCOL_TEMPLATE = (
    "[SUB-AGENT: {role} | Daraja: {depth}/{max_depth}]\n"
    "{role_desc}\n"
    "MUHIM QOIDALAR:\n"
    "- Hech qachon vosita chaqirmasdan yolg'on hisobot yozma! Avval JSON vositalarni ishga tushir, "
    "natijani tekshir, xato bo'lsa tuzat, keyin boshlig'ingga o'zbek tilida qisqa hisobot ber.\n"
    "- Kod yozishda JSON buzilmasligi uchun satr ichidagi qo'shtirnoqlarni \\\" qilib yoz.\n"
    "Amal bajarish uchun FAQAT bitta JSON yoz:\n"
    '1 ta amal: {{"tool":"nomi","args":{{...}},"done":true|false}}\n'
    'Guruhli amal: {{"actions":[{{"tool":"...","args":{{...}}}},...],"done":true|false}}\n'
    "VOSITALAR: play_youtube_video(query,browser), open_app(app_name), focus_app(app_name), open_website(url), "
    "create_file_and_open(file_path,content,editor,open_editor), read_file(file_path,start_line,end_line), "
    "patch_file(file_path,old_text,new_text), list_directory(dir_path,max_depth), open_folder_in_vscode(folder_path), "
    "insert_code_to_editor(code,explanation), open_notepad_note(title,content), send_telegram_message(username,message), "
    "inspect_screen(), gui_click(x_norm,y_norm,button,double_click), gui_scroll(clicks,x_norm,y_norm), "
    "gui_type_text(text,press_enter), gui_press_hotkey(keys), wait_seconds(seconds), "
    "run_terminal_command(command,cwd), install_app_winget(app_query), start_background_monitor(instruction,interval_sec), "
    "install_capability(name,description,code,pip_packages), run_plugin(name,args), list_capabilities(), "
    "connect_mcp_server(server_name,command,args,env), call_mcp_tool(server_name,tool_name,arguments){hire_line}.\n"
    "{mcp_summary}"
    "Topshiriq:\n"
)


class PersistentMCPClient:
    """Doimiy ochiq turadigan Stdio MCP (JSON-RPC 2.0) mijoz sinfi."""

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str],
        env: Optional[dict[str, str]] = None,
    ) -> None:
        self.name = name
        self.command = command
        self.args = list(args)
        self.env = dict(env or {})

        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._req_id = 0
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._stderr_tail: deque[str] = deque(maxlen=25)
        self._initialized = False

    @staticmethod
    def _build_launch_cmd(command: str, args: list[str]) -> list[str]:
        resolved = shutil.which(command) or command
        if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
            return ["cmd.exe", "/c", resolved, *args]
        return [resolved, *args]

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _start_readers(self, proc: subprocess.Popen[str]) -> None:
        def _read_stdout() -> None:
            assert proc.stdout is not None
            try:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line or not line.startswith("{"):
                        continue
                    try:
                        msg = _safe_json_loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg_id = msg.get("id")
                    if msg_id is not None:
                        with self._lock:
                            q = self._pending.get(msg_id)
                        if q is not None:
                            try:
                                q.put_nowait(msg)
                            except queue.Full:
                                pass
            except Exception as e:
                logger.debug("MCP [%s] stdout oqimi yopildi: %s", self.name, e)
            finally:
                with self._lock:
                    for q in self._pending.values():
                        try:
                            q.put_nowait({"_eof": True})
                        except queue.Full:
                            pass

        def _read_stderr() -> None:
            assert proc.stderr is not None
            try:
                for raw_line in proc.stderr:
                    txt = raw_line.strip()
                    if txt:
                        self._stderr_tail.append(txt)
            except Exception:
                pass

        threading.Thread(
            target=_read_stdout, name=f"MCP-Out-{self.name}", daemon=True
        ).start()
        threading.Thread(
            target=_read_stderr, name=f"MCP-Err-{self.name}", daemon=True
        ).start()

    def ensure_started(self, timeout_sec: float = 35.0) -> None:
        with self._lock:
            if self.is_alive() and self._initialized:
                return
            self.close()
            self._stderr_tail.clear()

            launch_cmd = self._build_launch_cmd(self.command, self.args)
            full_env = os.environ.copy()
            full_env.update({str(k): str(v) for k, v in self.env.items()})

            self._proc = subprocess.Popen(
                launch_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=full_env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._start_readers(self._proc)

        # JSON-RPC 2.0 handshake
        init_resp = self._send_request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "GeminiOverlay", "version": "2.1"},
            },
            timeout_sec=timeout_sec,
        )
        if "error" in init_resp:
            self.close()
            raise RuntimeError(f"MCP initialize xatosi: {init_resp['error']}")

        self._send_notification("notifications/initialized")
        with self._lock:
            self._initialized = True

    def _send_notification(self, method: str, params: Optional[dict[str, Any]] = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        with self._lock:
            if not self.is_alive() or self._proc is None or self._proc.stdin is None:
                return
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()

    def _send_request(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        timeout_sec: float = 35.0,
    ) -> dict[str, Any]:
        with self._lock:
            if not self.is_alive() or self._proc is None or self._proc.stdin is None:
                err_tail = " | ".join(list(self._stderr_tail)[-4:])
                raise RuntimeError(f"MCP jarayoni faol emas. {err_tail}".strip())
            self._req_id += 1
            req_id = self._req_id
            resp_q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[req_id] = resp_q
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params if params is not None else {},
            }
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()

        try:
            resp = resp_q.get(timeout=timeout_sec)
            if resp.get("_eof"):
                err_tail = " | ".join(list(self._stderr_tail)[-5:])
                raise RuntimeError(f"MCP server kutilmaganda yopildi. {err_tail}".strip())
            return resp
        except queue.Empty:
            err_tail = " | ".join(list(self._stderr_tail)[-5:])
            raise TimeoutError(
                f"MCP '{self.name}' ({method}) {int(timeout_sec)}s ichida javob bermadi. {err_tail}".strip()
            )
        finally:
            with self._lock:
                self._pending.pop(req_id, None)

    def list_tools(self, timeout_sec: float = 30.0) -> list[dict[str, Any]]:
        self.ensure_started(timeout_sec=max(35.0, timeout_sec))
        resp = self._send_request("tools/list", {}, timeout_sec=timeout_sec)
        if "error" in resp:
            raise RuntimeError(f"tools/list xatosi: {resp['error']}")
        raw_tools = (resp.get("result") or {}).get("tools", [])
        result: list[dict[str, Any]] = []
        for t in raw_tools:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            schema = t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {}
            props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            result.append(
                {
                    "name": str(t["name"]),
                    "desc": str(t.get("description") or "").strip().splitlines()[0][:3600.0]
                    if t.get("description")
                    else "",
                    "params": list(props.keys())[:8],
                }
            )
        return result

    def call_tool(
        self,
        tool_name: str,
        arguments: Optional[dict[str, Any]] = None,
        timeout_sec: float = 45.0,
    ) -> dict[str, Any]:
        self.ensure_started(timeout_sec=35.0)
        try:
            return self._send_request(
                "tools/call",
                {"name": tool_name, "arguments": arguments or {}},
                timeout_sec=timeout_sec,
            )
        except RuntimeError:
            # Jarayon uzilib qolgan bo'lsa 1 marta qayta ishga tushirib urinib ko'ramiz
            self.close()
            self.ensure_started(timeout_sec=35.0)
            return self._send_request(
                "tools/call",
                {"name": tool_name, "arguments": arguments or {}},
                timeout_sec=timeout_sec,
            )

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._initialized = False
            self._pending.clear()

        if proc is None:
            return
        try:
            if proc.poll() is None:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=4,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                else:
                    proc.terminate()
                    proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


class AgentManager:
    """Ierarxik Sub-Agent yollash, dinamik Python plaginlar va doimiy MCP serverlar boshqaruvchisi."""

    def __init__(
        self,
        config: ConfigManager,
        toolkit: PCToolkit,
        guard: SecurityGuard,
        web_bridge: ChromeWebBridge,
        known_tools: frozenset[str],
        parse_payload_fn: Callable[[str], Optional[tuple[list[tuple[str, dict[str, Any]]], bool]]],
        save_temp_fn: Callable[[bytes, str], Path],
        cleanup_temp_fn: Callable[[Optional[Path]], None],
    ) -> None:
        self.config = config
        self.toolkit = toolkit
        self.guard = guard
        self.web_bridge = web_bridge
        self.known_tools = known_tools
        self._parse_payload = parse_payload_fn
        self._save_temp = save_temp_fn
        self._cleanup_temp = cleanup_temp_fn

        self.max_depth = 3
        self.plugins_dir = self.config.app_dir / "plugins"
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.mcp_config_path = self.config.app_dir / "mcp_servers.json"

        self._mcp_clients_lock = threading.Lock()
        self._mcp_clients: dict[str, PersistentMCPClient] = {}
        atexit.register(self.shutdown_mcp_servers)

        self._capture_screen_cb: Optional[Callable[[], Optional[Image.Image]]] = None
        self._get_mode_cb: Callable[[], str] = lambda: "fast"

        self.toolkit.bind_agent_handlers(
            hire_cb=self.hire_agent,
            install_cap_cb=self.install_capability,
            run_plugin_cb=self.run_plugin,
            list_caps_cb=self.list_capabilities,
            connect_mcp_cb=self.connect_mcp_server,
            call_mcp_cb=self.call_mcp_tool,
        )

    def bind_runtime(
        self,
        capture_cb: Optional[Callable[[], Optional[Image.Image]]],
        get_mode_cb: Callable[[], str],
    ) -> None:
        self._capture_screen_cb = capture_cb
        self._get_mode_cb = get_mode_cb

    def shutdown_mcp_servers(self) -> None:
        with self._mcp_clients_lock:
            clients = list(self._mcp_clients.values())
            self._mcp_clients.clear()
        for c in clients:
            try:
                c.close()
            except Exception:
                pass

    def _build_mcp_prompt_summary(self) -> str:
        servers = self._load_mcp_servers()
        if not servers:
            return ""
        lines = ["ULANGAN MCP SERVERLAR (call_mcp_tool orqali ishlat):"]
        for s_name, cfg in servers.items():
            if not isinstance(cfg, dict):
                continue
            raw_tools = cfg.get("tools", [])
            names: list[str] = []
            for item in raw_tools[:15]:
                if isinstance(item, dict) and item.get("name"):
                    params = ",".join(item.get("params", [])[:4])
                    names.append(f"{item['name']}({params})" if params else str(item["name"]))
                elif isinstance(item, str):
                    names.append(item)
            suffix = " ..." if len(raw_tools) > 15 else ""
            lines.append(f"- {s_name}: {', '.join(names)}{suffix}")
        return "\n".join(lines) + "\n"

    # ================= 1. IERARXIK SUB-AGENT YOLLASH =================
    def hire_agent(
        self,
        role: str,
        task: str,
        context: str = "",
        depth: int = 1,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        clean_role = re.sub(r"[^a-zA-Z0-9_ -]", "", role.strip()) or "SpecialistAgent"
        clean_task = task.strip()
        if not clean_task:
            return "Xatolik: Ishga olinayotgan agent uchun vazifa (task) bo'sh."

        if depth > self.max_depth:
            return (
                f"Xatolik: Maksimal agentlar ierarxiyasi chuqurligiga ({self.max_depth}) yetildi. "
                "Vazifani o'zingiz mavjud vositalar bilan bajaring."
            )

        if cancel_event is not None and cancel_event.is_set():
            return "Buyruq to'xtatildi."

        role_desc = SPECIALIST_PROFILES.get(
            clean_role,
            f"Sen '{clean_role}' mutaxassis agentisan. Topshiriqni eng tezkor va aniq usulda oxirigacha bajar.",
        )
        can_hire_more = depth < self.max_depth
        hire_line = (
            ", hire_agent(role,task,context) [yordamchi agent yollash]"
            if can_hire_more
            else ""
        )

        sys_prefix = SUB_AGENT_PROTOCOL_TEMPLATE.format(
            role=clean_role,
            depth=depth,
            max_depth=self.max_depth,
            role_desc=role_desc,
            hire_line=hire_line,
            mcp_summary=self._build_mcp_prompt_summary(),
        )

        prompt_body = clean_task
        if context.strip():
            prompt_body += f"\n\nBoshliq bergan kontekst:\n{context.strip()}"

        max_sub_steps = min(10, max(4, self.config.get_max_tool_steps() - 2))
        temp_files: list[Path] = []
        sub_tools_used: list[str] = []
        last_step_summary = ""
        current_prompt = prompt_body
        current_file: Optional[str] = None
        active_mode = self._get_mode_cb()
        sub_tab_role = f"subagent_{depth}"

        logger.info(
            "Sub-Agent ishga olindi: %s (daraja %d) -> %s",
            clean_role,
            depth,
            clean_task[:80],
        )

        try:
            for step in range(max_sub_steps):
                if cancel_event is not None and cancel_event.is_set():
                    return f"[{clean_role}] Buyruq to'xtatildi."

                raw_reply = self.web_bridge.ask_web_gemini(
                    prompt=current_prompt,
                    file_path=current_file,
                    new_chat=(step == 0),
                    tab_role=sub_tab_role,
                    mode=active_mode,
                    system_prefix=(sys_prefix if step == 0 else ""),
                    cancel_event=cancel_event,
                )
                current_file = None

                if cancel_event is not None and cancel_event.is_set():
                    return f"[{clean_role}] Buyruq to'xtatildi."

                parsed = self._parse_payload(raw_reply)
                if parsed is None:
                    if not sub_tools_used and step < max_sub_steps - 1:
                        current_prompt = (
                            "XATO: Sen hali BIRORTA HAM JSON vosita chaqirmading va fayl/amal bajarmading!\n"
                            "Matnli hisobot yozma. Vazifani haqiqatda bajarish uchun hozir FAQAT JSON vosita chaqir "
                            '(masalan: {"actions":[{"tool":"call_mcp_tool","args":{...}}],"done":false}).'
                        )
                        continue
                    tools_note = (
                        f" (vositalar: {', '.join(sub_tools_used)})"
                        if sub_tools_used
                        else ""
                    )
                    return f"[{clean_role} hisoboti{tools_note}]:\n{raw_reply.strip()}"

                actions, is_done = parsed
                step_logs: list[str] = []
                had_error = False
                requested_screenshot = False

                for tool_name, tool_args in actions:
                    if cancel_event is not None and cancel_event.is_set():
                        return f"[{clean_role}] Buyruq to'xtatildi."

                    sub_tools_used.append(tool_name)

                    if tool_name == "hire_agent":
                        res = self.hire_agent(
                            role=str(tool_args.get("role") or "HelperAgent"),
                            task=str(tool_args.get("task") or ""),
                            context=str(tool_args.get("context") or ""),
                            depth=depth + 1,
                            cancel_event=cancel_event,
                        )
                    else:
                        res = self.toolkit.execute_tool(
                            tool_name, tool_args, cancel_event=cancel_event
                        )

                    if res == SCREENSHOT_SIGNAL:
                        requested_screenshot = True
                        img = (
                            self._capture_screen_cb()
                            if self._capture_screen_cb is not None
                            else capture_full_screen()
                        )
                        if img is not None:
                            snap = self._save_temp(
                                image_to_jpeg_bytes(img, max_side=1280, quality=75),
                                ".jpg",
                            )
                            temp_files.append(snap)
                            current_file = str(snap)
                            step_logs.append(
                                "inspect_screen -> Ekran rasmi ilova qilindi."
                            )
                        else:
                            had_error = True
                            step_logs.append(
                                "inspect_screen -> Xatolik: Ekran rasmi olinmadi."
                            )
                    else:
                        if res.startswith("Xatolik"):
                            had_error = True
                        step_logs.append(f"{tool_name} -> {res}")

                last_step_summary = "\n".join(step_logs)

                if is_done and not requested_screenshot and not had_error:
                    return f"[{clean_role} bajardi]:\n{last_step_summary}"

                if requested_screenshot and current_file is not None:
                    current_prompt = (
                        f"Bajarilgan amallar:\n{last_step_summary}\n\n"
                        "Mana yangi ekran tasviri. Vazifangni davom ettir (JSON) yoki tugagan bo'lsa boshlig'ingga hisobot yoz."
                    )
                else:
                    current_prompt = (
                        f"Amallar natijasi:\n{last_step_summary}\n\n"
                        "Agar xato bo'lsa tuzatib qayta tekshir; ish tugagan bo'lsa boshlig'ingga qisqa o'zbekcha hisobot yoz."
                    )

            return f"[{clean_role} yakuni]:\n{last_step_summary or 'Amallar bajarildi.'}"
        except Exception as e:
            logger.exception("Sub-Agent (%s) xatosi:", clean_role)
            return f"Xatolik ({clean_role}): {e}"
        finally:
            for tf in temp_files:
                self._cleanup_temp(tf)

    # ================= 2. DINAMIK PYTHON PLAGIN YUKLASH =================
    def install_capability(
        self,
        name: str,
        description: str,
        code: str,
        pip_packages: Optional[list[str]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        safe_name = re.sub(r"[^a-zA-Z0-9_]", "_", name.strip().lower()).strip("_")
        if not safe_name:
            return "Xatolik: Plagin nomi yaroqsiz."
        if not code.strip():
            return "Xatolik: Plagin kodi bo'sh."

        pkgs = [
            re.sub(r"[^a-zA-Z0-9_.\-\[\]<>=!]", "", str(p).strip())
            for p in (pip_packages or [])
            if str(p).strip()
        ]

        if pkgs or not self.guard.is_autonomy_mode():
            pkg_line = f"\nPip paketlar: {', '.join(pkgs)}" if pkgs else ""
            approved = self.guard.request_confirmation(
                "Yangi Agent Qobiliyati / Plagin o'rnatish",
                f"Plagin: {safe_name}\nVazifasi: {description}{pkg_line}\n\nO'rnatilsinmi?",
                cancel_event=cancel_event,
            )
            if not approved:
                return f"Bekor qilindi: '{safe_name}' plaginini o'rnatishga ruxsat berilmadi."

        if pkgs:
            if getattr(sys, "frozen", False):
                return (
                    "Xatolik: .exe rejimida ichki pip mavjud emas. "
                    "Kutubxonalarsiz Python plagin yozing yoki tashqi MCP server ulang."
                )
            cmd = [sys.executable, "-m", "pip", "install", "--quiet", *pkgs]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=3600.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()[-400:]
                return f"Xatolik: pip install muvaffaqiyatsiz:\n{err}"

        clean_code = re.sub(
            r"^```[a-zA-Z0-9_+-]*\n([\s\S]*?)\n```$", r"\1", code.strip()
        )
        plugin_file = self.plugins_dir / f"{safe_name}.py"
        header = f'"""PLUGIN_DESCRIPTION: {description.strip()}"""\n\n'
        plugin_file.write_text(header + clean_code + "\n", encoding="utf-8")

        return (
            f"Yangi qobiliyat o'rnatildi: '{safe_name}' ({plugin_file.name}). "
            f"Endi run_plugin(name='{safe_name}', args={{...}}) orqali ishlatishingiz mumkin."
        )

    def run_plugin(self, name: str, args: Optional[dict[str, Any]] = None) -> str:
        safe_name = re.sub(r"[^a-zA-Z0-9_]", "_", name.strip().lower()).strip("_")
        plugin_file = self.plugins_dir / f"{safe_name}.py"
        if not plugin_file.exists():
            return f"Xatolik: '{safe_name}' plagini topilmadi. Avval install_capability bilan yarating."

        try:
            spec = importlib.util.spec_from_file_location(
                f"gem_plugin_{safe_name}", plugin_file
            )
            if spec is None or spec.loader is None:
                return f"Xatolik: '{safe_name}' modulini yuklab bo'lmadi."
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            run_fn = getattr(module, "run", None)
            if not callable(run_fn):
                return f"Xatolik: '{safe_name}.py' ichida 'def run(args: dict) -> str:' funksiyasi yo'q."
            result = run_fn(args or {})
            return str(result)
        except Exception as e:
            logger.exception("Plugin (%s) xatosi:", safe_name)
            return f"Xatolik (plugin '{safe_name}'): {e}"

    def list_capabilities(self) -> str:
        lines: list[str] = ["=== TAYYOR MUTAXASSIS AGENTLAR ==="]
        for r, d in SPECIALIST_PROFILES.items():
            lines.append(f"- {r}: {d[:95]}...")

        lines.append("\n=== O'RNATILGAN DINAMIK PLAGINLAR ===")
        py_files = sorted(self.plugins_dir.glob("*.py"))
        if not py_files:
            lines.append("- Hozircha qo'shimcha plagin yo'q.")
        else:
            for pf in py_files:
                first_line = pf.read_text(
                    encoding="utf-8", errors="ignore"
                ).splitlines()[:1]
                desc = (
                    first_line[0]
                    .replace('"""', "")
                    .replace("PLUGIN_DESCRIPTION:", "")
                    .strip()
                    if first_line
                    else ""
                )
                lines.append(f"- {pf.stem}: {desc}")

        lines.append("\n=== ULANGAN MCP SERVERLAR ===")
        servers = self._load_mcp_servers()
        if not servers:
            lines.append("- Hozircha ulangan MCP server yo'q.")
        else:
            for s_name, cfg in servers.items():
                raw_tools = cfg.get("tools", []) if isinstance(cfg, dict) else []
                tool_names = [
                    str(t["name"]) if isinstance(t, dict) and t.get("name") else str(t)
                    for t in raw_tools
                ]
                status = "faol" if (s_name in self._mcp_clients and self._mcp_clients[s_name].is_alive()) else "tayyor"
                preview = ", ".join(tool_names[:12]) or "vositalar ro'yxati olinmagan"
                if len(tool_names) > 12:
                    preview += f" (+{len(tool_names) - 12} ta)"
                lines.append(f"- {s_name} [{status}]: {preview}")

        return "\n".join(lines)

    # ================= 3. DOIMIY MCP SERVERLAR =================
    def _load_mcp_servers(self) -> dict[str, Any]:
        if not self.mcp_config_path.exists():
            return {}
        try:
            data = _safe_json_loads(self.mcp_config_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_mcp_servers(self, data: dict[str, Any]) -> None:
        self.mcp_config_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _get_or_create_mcp_client(
        self, server_name: str, cfg: dict[str, Any]
    ) -> PersistentMCPClient:
        with self._mcp_clients_lock:
            existing = self._mcp_clients.get(server_name)
            if existing is not None:
                return existing
            client = PersistentMCPClient(
                name=server_name,
                command=str(cfg["command"]),
                args=[str(a) for a in cfg.get("args", [])],
                env=cfg.get("env") if isinstance(cfg.get("env"), dict) else {},
            )
            self._mcp_clients[server_name] = client
            return client

    def connect_mcp_server(
        self,
        server_name: str,
        command: str,
        args: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "_", server_name.strip().lower()).strip("_")
        clean_cmd = command.strip()
        clean_args = [str(a) for a in (args or [])]
        clean_env = {str(k): str(v) for k, v in (env or {}).items()} if isinstance(env, dict) else {}

        if not clean_name or not clean_cmd:
            return "Xatolik: MCP server nomi va buyrug'i (command) ko'rsatilishi shart."

        env_note = f"\nEnv kalitlar: {', '.join(clean_env.keys())}" if clean_env else ""
        approved = self.guard.request_confirmation(
            "MCP Server ulash (Qizil zona)",
            f"Server: {clean_name}\nBuyruq: {clean_cmd} {' '.join(clean_args)}{env_note}\n\nUlansinmi?",
            cancel_event=cancel_event,
        )
        if not approved:
            return f"Bekor qilindi: '{clean_name}' MCP serverini ulashga ruxsat berilmadi."

        # Eski mijoz bo'lsa yopamiz
        with self._mcp_clients_lock:
            old_client = self._mcp_clients.pop(clean_name, None)
        if old_client is not None:
            old_client.close()

        client = PersistentMCPClient(clean_name, clean_cmd, clean_args, clean_env)
        try:
            tools_info = client.list_tools(timeout_sec=1800.0)
        except Exception as e:
            client.close()
            return f"Xatolik: MCP server '{clean_name}' ishga tushmadi: {e}"

        with self._mcp_clients_lock:
            self._mcp_clients[clean_name] = client

        servers = self._load_mcp_servers()
        servers[clean_name] = {
            "command": clean_cmd,
            "args": clean_args,
            "env": clean_env,
            "tools": tools_info,
        }
        self._save_mcp_servers(servers)

        tool_names = [t["name"] for t in tools_info]
        tools_str = ", ".join(tool_names[:20]) if tool_names else "vositalar topilmadi"
        if len(tool_names) > 20:
            tools_str += f" (+{len(tool_names) - 20} ta)"
        return f"MCP server '{clean_name}' doimiy rejimda ulandi ({len(tool_names)} ta vosita): {tools_str}"

    def call_mcp_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: Optional[dict[str, Any]] = None,
    ) -> str:
        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "_", server_name.strip().lower()).strip("_")
        servers = self._load_mcp_servers()
        cfg = servers.get(clean_name)
        if not isinstance(cfg, dict):
            return f"Xatolik: '{clean_name}' nomli MCP server ulanmagan."

        passthrough_targets = {"Click", "Type", "Scroll", "Move", "Shortcut", "Screenshot", "Snapshot"}
        use_passthrough = clean_name == "windows_mcp" and tool_name in passthrough_targets
        if use_passthrough:
            self.toolkit.set_overlay_passthrough(True)
            time.sleep(0.06)

        client = self._get_or_create_mcp_client(clean_name, cfg)
        try:
            resp = client.call_tool(tool_name, arguments or {}, timeout_sec=1800.0)
            if "error" in resp:
                return f"MCP xatosi ({clean_name}/{tool_name}): {resp['error']}"

            result_obj = resp.get("result", {})
            content_items = (
                result_obj.get("content", [])
                if isinstance(result_obj, dict)
                else []
            )
            texts: list[str] = []
            for item in content_items:
                if isinstance(item, dict):
                    if item.get("text"):
                        texts.append(str(item["text"]))
                    elif item.get("type") == "image":
                        texts.append("[MCP rasm ma'lumoti qaytarildi]")
            out = "\n".join(texts) if texts else json.dumps(result_obj, ensure_ascii=False)
            if len(out) > 4500:
                out = out[:4500] + "\n... [qisqartirildi]"
            return out
        except Exception as e:
            logger.exception("MCP (%s/%s) xatosi:", clean_name, tool_name)
            return f"Xatolik (MCP '{clean_name}/{tool_name}'): {e}"
        finally:
            if use_passthrough:
                self.toolkit.set_overlay_passthrough(False)

# LANGUAGE MIRRORING RULE: Always detect the user's input language automatically. Keep internal JSON tool calls and keys strictly in English, but ALWAYS write final answers, reports, and questions in the exact language the user wrote in.
