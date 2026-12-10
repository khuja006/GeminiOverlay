from typing import Callable

def _is_gemini_generating(page):
    try:
        return page.evaluate("""() => {
            const stopBtn = document.querySelector(
                'button[aria-label*="Stop"], button[aria-label*="To\'xtatish"], button[aria-label*="??????????"], .stop-icon, mat-icon[fonticon="stop"]'
            );
            if (stopBtn && stopBtn.offsetParent !== null) return true;
            const thinking = document.querySelector('thinking-panel, .thinking-indicator, [aria-busy="true"]');
            if (thinking && thinking.offsetParent !== null) return true;
            return false;
        }""")
    except Exception:
        return False

import logging
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Optional
import urllib.request

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

logger = logging.getLogger("GeminiOverlay")

MODE_KEYWORDS: dict[str, list[str]] = {
    "auto": ["avtomatik", "auto", "????"],
    "fast": ["hydrogen", "kundalik", "tezkor", "fast", "flash", "?????"],
    "thinking": ["neon", "chuqurroq", "fikrlash", "o'ylash", "o?ylash", "thinking", "???????"],
    "pro": ["neon", "chuqurroq", "pro", "advanced", "argon", "carbon"],
    "hydrogen": ["hydrogen", "kundalik"],
    "neon": ["neon", "chuqurroq"],
    "thinking_low": ["past"],
    "thinking_med": ["o'rtacha", "o?rtacha", "o?rtacha"],
    "thinking_high": ["yuqori"],
}

JS_CHECK_INPUT = """
() => {
    const sels = [
        'div.ql-editor[contenteditable="true"]',
        'rich-textarea div[contenteditable="true"]',
        'div[contenteditable="true"][role="textbox"]'
    ];
    for (const s of sels) {
        const els = document.querySelectorAll(s);
        for (let i = els.length - 1; i >= 0; i--) {
            const r = els[i].getBoundingClientRect();
            if (r.width > 0 && r.height > 0) return true;
        }
    }
    return false;
}
"""

JS_OPEN_MODE_MENU = """
(targetKeywords) => {
    const knownWords = [
        'avtomatik', 'kundalik', 'chuqurroq', 'tezkor', 'fikrlash', "o'ylash", 'o\u2018ylash',
        "o'rtacha", 'o\u2018rtacha', 'o\u02bbrtacha', 'past', 'yuqori',
        'hydrogen', 'argon', 'carbon', 'neon',
        'fast', 'auto', 'thinking', 'pro', 'flash',
        'model', 'rejim', 'mode', '2.5', '3.0', '3.5', '4',
        '?????', '????', '???????'
    ];

    const isVisible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) return false;
        const st = window.getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden';
    };

    const queryAllDeep = (selector, root = document) => {
        const out = Array.from(root.querySelectorAll(selector));
        const all = root.querySelectorAll('*');
        for (const el of all) {
            if (el.shadowRoot) {
                out.push(...queryAllDeep(selector, el.shadowRoot));
            }
        }
        return out;
    };

    const getLabel = (el) => {
        return [
            el.innerText,
            el.textContent,
            el.getAttribute('aria-label'),
            el.getAttribute('mattooltip'),
            el.getAttribute('data-tooltip'),
            el.getAttribute('title')
        ]
        .filter(Boolean)
        .join(' ')
        .replace(/\\s+/g, ' ')
        .trim();
    };

    const directSels = [
        'bard-mode-switcher button',
        'bard-mode-switcher [role="button"]',
        '[data-test-id*="bard-mode"] button',
        '[data-test-id*="bard-mode"]',
        '[data-test-id*="model-picker"]',
        'button.gds-mode-switch-button',
        'input-area-v2 button.input-area-switch',
        'input-area-v2 [aria-haspopup="menu"]',
        'input-area-v2 [aria-haspopup="listbox"]',
        'button[aria-label*="model" i]',
        'button[aria-label*="rejim" i]',
        'button[aria-label*="mode" i]'
    ];

    let btn = null;
    for (const sel of directSels) {
        const els = queryAllDeep(sel);
        for (let i = els.length - 1; i >= 0; i--) {
            if (!els[i].closest('bard-sidenav, side-navigation-v2, nav') && isVisible(els[i])) {
                btn = els[i];
                break;
            }
        }
        if (btn) break;
    }

    const allEls = queryAllDeep('button, [role="button"], .input-area-switch, [data-test-id*="mode"]')
        .filter(el => !el.closest('bard-sidenav, side-navigation-v2, nav') && isVisible(el));

    if (!btn) {
        const micBtn = queryAllDeep('button[aria-label*="mikrofon" i], button[aria-label*="mic" i], button:has(mat-icon[fonticon="mic"])')
            .find(isVisible);
        if (micBtn && micBtn.parentElement) {
            const sibBtns = Array.from(micBtn.parentElement.querySelectorAll('button, [role="button"]'))
                .filter(el => el !== micBtn && isVisible(el));
            if (sibBtns.length > 0) {
                btn = sibBtns[0];
            }
        }
    }

    if (!btn) {
        for (let i = allEls.length - 1; i >= 0; i--) {
            const b = allEls[i];
            const txt = getLabel(b).toLowerCase();
            if (!txt || txt.length > 180.0) continue;
            if (knownWords.some(w => txt.includes(w))) {
                btn = b;
                break;
            }
        }
    }

    if (!btn) {
        const debugLabels = allEls
            .map(b => getLabel(b).slice(0, 45))
            .filter(Boolean)
            .slice(-12);
        return { status: 'not_found', label: '', debug: debugLabels };
    }

    const curLabel = getLabel(btn).slice(0, 50);
    const curLower = curLabel.toLowerCase();
    if (targetKeywords.some(k => curLower.includes(k))) {
        return { status: 'already', label: curLabel, debug: [] };
    }

    btn.click();
    return { status: 'opened', label: curLabel, debug: [] };
}
"""

JS_PICK_MODE_ITEM = """
(targetKeywords) => {
    const isVisible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };

    const queryAllDeep = (selector, root = document) => {
        const out = Array.from(root.querySelectorAll(selector));
        const all = root.querySelectorAll('*');
        for (const el of all) {
            if (el.shadowRoot) {
                out.push(...queryAllDeep(selector, el.shadowRoot));
            }
        }
        return out;
    };

    const items = queryAllDeep(
        '.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane [role="option"], ' +
        '.cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane button, ' +
        'mat-menu-panel button, [role="menu"] [role="menuitem"], [role="listbox"] [role="option"]'
    ).filter(isVisible);

    const available = [];
    const entries = [];
    for (const el of items) {
        const fullText = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();
        if (!fullText) continue;
        const lines = fullText.split('\\n').map(s => s.trim()).filter(Boolean);
        const firstLine = lines[0] || fullText;
        available.push(firstLine);
        entries.push({
            el,
            firstLine,
            firstLower: firstLine.toLowerCase(),
            fullLower: fullText.replace(/\\s+/g, ' ').toLowerCase()
        });
    }

    for (const item of entries) {
        if (targetKeywords.some(k => item.firstLower.includes(k))) {
            item.el.click();
            return { ok: true, picked: item.firstLine, available };
        }
    }
    for (const item of entries) {
        if (targetKeywords.some(k => item.fullLower.includes(k))) {
            item.el.click();
            return { ok: true, picked: item.firstLine, available };
        }
    }

    return { ok: false, picked: '', available };
}
"""

JS_PICK_MODE_ITEM = """
(targetKeywords) => {
    const isVisible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const items = Array.from(document.querySelectorAll(
        '.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane [role="option"], ' +
        '.cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane button, ' +
        'mat-menu-panel button, [role="menu"] [role="menuitem"], [role="listbox"] [role="option"]'
    )).filter(isVisible);

    const available = [];
    const entries = [];
    for (const el of items) {
        const fullText = (el.textContent || el.innerText || '').trim();
        if (!fullText) continue;
        const lines = fullText.split('\\n').map(s => s.trim()).filter(Boolean);
        const firstLine = lines[0] || fullText;
        available.push(firstLine);
        entries.push({
            el,
            firstLine,
            firstLower: firstLine.toLowerCase(),
            fullLower: fullText.replace(/\\s+/g, ' ').toLowerCase()
        });
    }

    for (const item of entries) {
        if (targetKeywords.some(k => item.firstLower.includes(k))) {
            item.el.click();
            return { ok: true, picked: item.firstLine, available };
        }
    }
    for (const item of entries) {
        if (targetKeywords.some(k => item.fullLower.includes(k))) {
            item.el.click();
            return { ok: true, picked: item.firstLine, available };
        }
    }

    return { ok: false, picked: '', available };
}
"""

JS_SET_TEXT = """
(text) => {
    const sels = [
        'div.ql-editor[contenteditable="true"]',
        'rich-textarea div[contenteditable="true"]',
        'div[contenteditable="true"][role="textbox"]'
    ];
    let box = null;
    for (const s of sels) {
        const els = document.querySelectorAll(s);
        for (let i = els.length - 1; i >= 0; i--) {
            const r = els[i].getBoundingClientRect();
            if (r.width > 0 && r.height > 0) { box = els[i]; break; }
        }
        if (box) break;
    }
    if (!box) return { ok: false, len: 0 };
    box.focus();
    const range = document.createRange();
    range.selectNodeContents(box);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    let inserted = false;
    try {
        inserted = document.execCommand('insertText', false, text);
    } catch (e) {}
    if (!inserted || !(box.innerText || '').trim()) {
        box.innerText = text;
        box.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
    }
    return { ok: true, len: (box.innerText || '').trim().length };
}
"""

JS_CLICK_SEND = """
() => {
    const buttons = document.querySelectorAll('button');
    for (let i = buttons.length - 1; i >= 0; i--) {
        const b = buttons[i];
        if (b.closest('bard-sidenav, side-navigation-v2, nav')) continue;
        const r = b.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        if (b.disabled || b.getAttribute('aria-disabled') === 'true') continue;
        const label = (b.getAttribute('aria-label') || b.getAttribute('mattooltip') || '').toLowerCase();
        const cls = (b.className || '').toString().toLowerCase();
        const isStop = cls.includes('stop') || label.includes('stop') || label.includes('to\\x27xtat') || label.includes('to\\u2019xtat') || label.includes('to\\u02bbxtat') || label.includes('останов');
        if (isStop) continue;
        if (
            cls.includes('send-button') ||
            label.includes('send') ||
            label.includes('yubor') ||
            label.includes('jo\\x27nat') ||
            label.includes('отправ')
        ) {
            b.click();
            return true;
        }
    }
    return false;
}
"""

JS_CLICK_STOP = """
() => {
    const buttons = document.querySelectorAll('button');
    for (let i = buttons.length - 1; i >= 0; i--) {
        const b = buttons[i];
        if (b.closest('bard-sidenav, side-navigation-v2, nav')) continue;
        const r = b.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        const label = (b.getAttribute('aria-label') || b.getAttribute('mattooltip') || '').toLowerCase();
        const cls = (b.className || '').toString().toLowerCase();
        const hasStopIcon = !!b.querySelector('mat-icon[fonticon="stop"], mat-icon[data-mat-icon-name="stop"], .stop-icon');
        if (
            hasStopIcon ||
            cls.includes('stop') ||
            label.includes('stop') ||
            label.includes('to\\x27xtat') ||
            label.includes('to\\u2019xtat') ||
            label.includes('to\\u02bbxtat') ||
            label.includes('останов')
        ) {
            b.click();
            return true;
        }
    }
    return false;
}
"""

JS_CLICK_UPLOAD = """
() => {
    const isVisible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) return false;
        const st = window.getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden';
    };

    const keywords = [
        'upload', 'add file', 'add files', 'attach', 'image',
        'yukla', 'fayl', 'rasm', 'qo\\x27sh', 'qo\\u2018sh', 'добав', 'загруз', 'файл'
    ];
    const iconNames = ['add', 'add_2', 'add_circle', 'attach_file', 'upload', 'upload_file', 'image'];

    const candidates = Array.from(
        document.querySelectorAll('button, [role="button"], [role="menuitem"]')
    ).filter(el => !el.closest('bard-sidenav, side-navigation-v2, nav') && isVisible(el));

    for (let i = candidates.length - 1; i >= 0; i--) {
        const el = candidates[i];
        const label = (
            el.getAttribute('aria-label') ||
            el.getAttribute('mattooltip') ||
            el.getAttribute('data-tooltip') ||
            el.innerText ||
            ''
        ).toLowerCase();
        if (keywords.some(k => label.includes(k))) {
            el.click();
            return true;
        }
        const icon = el.querySelector('mat-icon');
        if (icon) {
            const ic = (
                icon.getAttribute('fonticon') ||
                icon.getAttribute('data-mat-icon-name') ||
                icon.textContent ||
                ''
            ).trim().toLowerCase();
            if (iconNames.includes(ic)) {
                el.click();
                return true;
            }
        }
    }
    return false;
}
"""

JS_READ_STATE = """
() => {
    const turns = document.querySelectorAll('model-response');
    const count = turns.length;
    let text = '';
    let hasActions = false;

    if (count > 0) {
        const last = turns[count - 1];
        const msgEl =
            last.querySelector('message-content .markdown') ||
            last.querySelector('.model-response-text .markdown') ||
            last.querySelector('message-content');
        if (msgEl) {
            text = (msgEl.innerText || '').trim();
        } else {
            const clone = last.cloneNode(true);
            clone.querySelectorAll('model-thoughts, .thoughts-container, message-actions').forEach(el => el.remove());
            text = (clone.innerText || '').trim();
        }

        const act = last.querySelector('message-actions, copy-button, button[data-test-id="copy-button"]');
        if (act) {
            const r = act.getBoundingClientRect();
            if (r.width > 0 && r.height > 0) hasActions = true;
        }
    }

    let generating = false;
    const buttons = document.querySelectorAll('button');
    for (let i = buttons.length - 1; i >= 0; i--) {
        const b = buttons[i];
        if (b.closest('bard-sidenav, side-navigation-v2, nav')) continue;
        const r = b.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        const st = window.getComputedStyle(b);
        if (st.display === 'none' || st.visibility === 'hidden') continue;
        const label = (b.getAttribute('aria-label') || b.getAttribute('mattooltip') || '').toLowerCase();
        const cls = (b.className || '').toString().toLowerCase();
        const hasStopIcon = !!b.querySelector('mat-icon[fonticon="stop"], mat-icon[data-mat-icon-name="stop"], .stop-icon');
        if (
            hasStopIcon ||
            cls.includes('stop') ||
            label.includes('stop') ||
            label.includes('to\\x27xtat') ||
            label.includes('to\\u2019xtat') ||
            label.includes('to\\u02bbxtat') ||
            label.includes('останов')
        ) {
            generating = true;
            break;
        }
    }

    let inputLen = 0;
    const box = document.querySelector('div.ql-editor[contenteditable="true"], rich-textarea div[contenteditable="true"]');
    if (box) inputLen = (box.innerText || '').trim().length;

    return { count, text, generating, hasActions, inputLen };
}
"""

JS_IS_UPLOADING = """
() => {
    const bars = document.querySelectorAll('input-area-v2 mat-progress-bar, input-area-v2 mat-progress-spinner, .input-area [role="progressbar"]');
    for (const el of bars) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) return true;
    }
    return false;
}
"""


class ChromeWebBridge:
    """Alohida tablar ('main' / 'subagent') va tezkor JS dvigatelli gemini.google.com ko'prigi."""

    def __init__(self, cdp_url: str = "http://127.0.0.1:9222") -> None:
        self.cdp_url = cdp_url.strip() or "http://127.0.0.1:9222"
        self._bridge_lock = threading.Lock()
        self._job_queue: queue.Queue[tuple[dict[str, Any], threading.Event, dict[str, str]]] = queue.Queue()
        self._worker_started = False
        self._worker_init_lock = threading.Lock()

        self._pw = None
        self._browser = None
        self._pages: dict[str, Any] = {}
        self._primed_chats: dict[str, int] = {}
        self._applied_modes: dict[str, str] = {}

        appdata = os.getenv("APPDATA") or str(Path.home())
        self.profile_dir = Path(appdata) / "GeminiOverlay" / "BrowserProfile"
        self.profile_dir.mkdir(parents=True, exist_ok=True)

    def set_cdp_url(self, cdp_url: str) -> None:
        cleaned = cdp_url.strip()
        if cleaned:
            self.cdp_url = cleaned

    @staticmethod
    def _is_canceled(cancel_event: Optional[threading.Event]) -> bool:
        return cancel_event is not None and cancel_event.is_set()

    @staticmethod
    def _has_unclosed_json(text: str) -> bool:
        if "{" not in text:
            return False
        return text.count("{") > text.count("}")

    @staticmethod
    def _sleep_cancelable(seconds: float, cancel_event: Optional[threading.Event]) -> bool:
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            if cancel_event is not None and cancel_event.is_set():
                return True
            remaining = end - time.monotonic()
            time.sleep(min(0.12, max(0.01, remaining)))
        return cancel_event is not None and cancel_event.is_set()

    def _is_cdp_alive(self) -> bool:
        try:
            url = self.cdp_url.rstrip("/") + "/json/version"
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                return resp.status == 200
        except Exception:
            return False

    @staticmethod
    def _find_browser_exe() -> Optional[str]:
        candidates = [
            shutil.which("msedge.exe"),
            shutil.which("msedge"),
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            shutil.which("chrome.exe"),
            shutil.which("chrome"),
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
        for path in candidates:
            if path and Path(path).exists():
                return str(path)
        return None

    def ensure_debug_browser(
        self, cancel_event: Optional[threading.Event] = None
    ) -> tuple[bool, str]:
        if self._is_cdp_alive():
            return True, ""

        browser_exe = self._find_browser_exe()
        if not browser_exe:
            return False, "Kompyuterda Microsoft Edge yoki Google Chrome topilmadi."

        port = self.cdp_url.rstrip("/").split(":")[-1]
        if not port.isdigit():
            port = "9222"

        cmd = [
            browser_exe,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.profile_dir}",
            "--disable-notifications",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--no-first-run",
            "--no-default-browser-check",
            "https://gemini.google.com/app",
        ]
        try:
            subprocess.Popen(cmd)
        except Exception as e:
            return False, f"Brauzerni ishga tushirishda xato: {e}"

        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if self._is_canceled(cancel_event):
                return False, "Buyruq to'xtatildi."
            if self._is_cdp_alive():
                return True, ""
            time.sleep(0.25)

        return False, "Brauzer debug porti (9222) o'z vaqtida ochilmadi."

    def _ensure_worker_started(self) -> None:
        with self._worker_init_lock:
            if self._worker_started:
                return
            self._worker_started = True
            threading.Thread(
                target=self._playwright_worker_loop,
                name="PlaywrightBridgeWorker",
                daemon=True,
            ).start()

    def _reset_connection(self) -> None:
        self._pages.clear()
        self._applied_modes.clear()
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None

    def _ensure_page(
        self,
        new_chat: bool,
        tab_role: str,
        cancel_event: Optional[threading.Event],
    ) -> tuple[Any, str]:
        role = (tab_role or "main").strip().lower()
        if self._pw is None:
            self._pw = sync_playwright().start()

        cached_page = self._pages.get(role)
        if cached_page is not None:
            try:
                if not cached_page.is_closed() and cached_page.evaluate("1") == 1:
                    if new_chat:
                        cached_page.goto(
                            "https://gemini.google.com/app",
                            wait_until="domcontentloaded",
                            timeout=15000,
                        )
                        self._applied_modes.pop(role, None)
                        if self._sleep_cancelable(1.1, cancel_event):
                            return None, "Buyruq to'xtatildi."
                    return cached_page, ""
            except Exception:
                self._pages.pop(role, None)

        ok, err = self.ensure_debug_browser(cancel_event=cancel_event)
        if not ok:
            return None, err

        if self._browser is None or not self._browser.is_connected():
            try:
                self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url, timeout=4500)
            except Exception as e:
                self._reset_connection()
                return None, f"Brauzerga ulanib bo'lmadi: {e}"

        contexts = self._browser.contexts
        if not contexts:
            return None, "Brauzer konteksti topilmadi."
        context = contexts[0]

        used_pages = set(self._pages.values())
        page = None
        for tab in context.pages:
            if tab in used_pages:
                continue
            try:
                if "gemini.google.com" in (tab.url or ""):
                    page = tab
                    break
            except Exception:
                continue

        if page is None:
            page = context.new_page()
            page.goto(
                "https://gemini.google.com/app",
                wait_until="domcontentloaded",
                timeout=20000,
            )
            self._applied_modes.pop(role, None)
            if self._sleep_cancelable(1.5, cancel_event):
                return None, "Buyruq to'xtatildi."
        elif new_chat:
            page.goto(
                "https://gemini.google.com/app",
                wait_until="domcontentloaded",
                timeout=15000,
            )
            self._applied_modes.pop(role, None)
            if self._sleep_cancelable(1.1, cancel_event):
                return None, "Buyruq to'xtatildi."

        self._pages[role] = page
        return page, ""

    def _wait_input_ready(
        self, page, cancel_event: Optional[threading.Event]
    ) -> bool:
        wait_end = time.monotonic() + 5.0
        while time.monotonic() < wait_end:
            if self._is_canceled(cancel_event):
                return False
            try:
                if page.evaluate(JS_CHECK_INPUT):
                    return True
            except Exception:
                pass
            time.sleep(0.2)
        return False

    def _apply_mode_on_page(
        self, page, role: str, mode: str, cancel_event: Optional[threading.Event]
    ) -> tuple[bool, str]:
        clean_mode = (mode or "").strip().lower()
        if not clean_mode:
            return True, ""

        keywords = MODE_KEYWORDS.get(clean_mode, [clean_mode])
        trigger_rx = re.compile(
            r"^(Avtomatik|Hydrogen.*|4 Hydrogen|Neon.*|4 Neon|Kundalik yordam|Chuqurroq tahlil|Tezkor|Fikrlash|Pro|Fast|Auto|Thinking)$",
            re.IGNORECASE,
        )

        trigger = None
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self._is_canceled(cancel_event):
                return False, "Buyruq to'xtatildi."
            loc = page.get_by_text(trigger_rx)
            cnt = loc.count()
            for i in range(cnt - 1, -1, -1):
                cand = loc.nth(i)
                try:
                    if not cand.is_visible():
                        continue
                    box = cand.bounding_box()
                    if box and box["y"] > 120:
                        trigger = cand
                        break
                except Exception:
                    continue
            if trigger is not None:
                break
            time.sleep(0.25)

        if trigger is None:
            return False, "Gemini sahifasida model tugmasi (Avtomatik/Hydrogen/Neon) topilmadi."

        try:
            cur_label = (trigger.inner_text() or "").strip().replace(chr(10), " ")
        except Exception:
            cur_label = ""

        if any(k in cur_label.lower() for k in keywords):
            self._applied_modes[role] = clean_mode
            return True, cur_label or mode

        try:
            trigger.click(timeout=2500)
        except Exception as e:
            return False, f"Model menyusini ochib bo'lmadi: {e}"

        if self._sleep_cancelable(0.35, cancel_event):
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            return False, "Buyruq to'xtatildi."

        for kw in keywords:
            item_loc = page.get_by_text(re.compile(re.escape(kw), re.IGNORECASE))
            icnt = item_loc.count()
            for i in range(icnt - 1, -1, -1):
                cand = item_loc.nth(i)
                try:
                    if not cand.is_visible():
                        continue
                    txt = (cand.inner_text() or "").strip().replace(chr(10), " ")
                    if txt and txt.lower() != cur_label.lower():
                        cand.click(timeout=2500)
                        self._applied_modes[role] = clean_mode
                        time.sleep(0.15)
                        return True, txt.split("  ")[0][:35]
                except Exception:
                    continue

        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return False, f"Menyuda '{mode}' opsiyasi topilmadi."

    def _attach_file(
        self, page, file_path: Optional[str], cancel_event: Optional[threading.Event]
    ) -> tuple[bool, str]:
        if not file_path:
            return True, ""
        p = Path(file_path)
        if not p.exists():
            return False, f"Ilova fayli topilmadi: {p}"

        try:
            file_inputs = page.locator('input[type="file"]')
            if file_inputs.count() == 0:
                # 1-bosqich: '+' (add) tugmasini bosib menyuni ochamiz
                page.evaluate(JS_CLICK_UPLOAD)
                if self._sleep_cancelable(0.35, cancel_event):
                    return False, "Buyruq to'xtatildi."

                file_inputs = page.locator('input[type="file"]')

            if file_inputs.count() == 0:
                # 2-bosqich: Ochilgan menyudagi 'Fayllarni yuklash / Upload files' bandini bosamiz
                upload_rx = re.compile(r"(fayl|rasm|yuklash|kompyuter|upload|file|image|computer)", re.IGNORECASE)
                menu_items = page.locator(
                    '.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button, [role="menu"] [role="menuitem"]'
                )
                clicked_item = None
                for i in range(menu_items.count()):
                    cand = menu_items.nth(i)
                    try:
                        if cand.is_visible() and upload_rx.search(cand.inner_text() or ""):
                            clicked_item = cand
                            break
                    except Exception:
                        continue

                if clicked_item is not None:
                    try:
                        with page.expect_file_chooser(timeout=2500) as fc_info:
                            clicked_item.click(timeout=2000)
                        fc_info.value.set_files(str(p))
                        if self._sleep_cancelable(0.8, cancel_event):
                            return False, "Buyruq to'xtatildi."
                        return True, ""
                    except Exception:
                        pass

                file_inputs = page.locator('input[type="file"]')

            if file_inputs.count() == 0:
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
                return False, "Gemini sahifasida fayl yuklash maydoni topilmadi."

            target_input = file_inputs.nth(file_inputs.count() - 1)
            target_input.set_input_files(str(p), timeout=5000)

            if self._sleep_cancelable(0.8, cancel_event):
                return False, "Buyruq to'xtatildi."

            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if self._is_canceled(cancel_event):
                    return False, "Buyruq to'xtatildi."
                if not page.evaluate(JS_IS_UPLOADING):
                    break
                time.sleep(0.15)
            return True, ""
        except Exception as e:
            return False, f"Faylni yuklashda xato: {e}"

    def _execute_switch_mode(self, req: dict[str, Any]) -> str:
        mode: str = req["mode"]
        new_chat: bool = req["new_chat"]
        cancel_event: Optional[threading.Event] = req["cancel_event"]

        if self._is_canceled(cancel_event):
            return "Buyruq to'xtatildi."

        page, err = self._ensure_page(
            new_chat=new_chat, tab_role="main", cancel_event=cancel_event
        )
        if page is None:
            return err

        if not self._wait_input_ready(page, cancel_event):
            return (
                "Brauzerda Google akkauntga kirilmagan yoki sahifa yuklanmadi."
                if not self._is_canceled(cancel_event)
                else "Buyruq to'xtatildi."
            )

        ok, detail = self._apply_mode_on_page(page, "main", mode, cancel_event)
        if not ok:
            return f"Ogohlantirish: {detail}"

        if new_chat:
            return f"Yangi chat ochildi va '{detail}' rejimi faollashtirildi."
        return f"Gemini rejimi o'zgartirildi: '{detail}'."

    def _execute_ask(self, req: dict[str, Any]) -> str:
        cancel_event = req.get("cancel_event")
        last_res = ""
        for attempt in range(3):
            last_res = self._execute_ask_once(req)
            low = str(last_res or "").strip().lower()
            if (
                "i encountered an error doing what you asked" in low
                or "something went wrong" in low
                or "there was an error generating" in low
            ):
                if self._sleep_cancelable(3.5 * (attempt + 1), cancel_event):
                    return last_res
                continue
            return last_res
        return last_res

    def _execute_ask_once(self, req: dict[str, Any]) -> str:
        prompt: str = req["prompt"]
        file_path: Optional[str] = req["file_path"]
        new_chat: bool = req["new_chat"]
        tab_role: str = req.get("tab_role") or "main"
        mode: str = req["mode"]
        system_prefix: str = req["system_prefix"]
        timeout_sec: int = req["timeout_sec"]
        cancel_event: Optional[threading.Event] = req["cancel_event"]

        t0 = time.monotonic()
        if self._is_canceled(cancel_event):
            return "Buyruq to'xtatildi."

        page, err = self._ensure_page(
            new_chat=new_chat, tab_role=tab_role, cancel_event=cancel_event
        )
        if page is None:
            return err

        if not self._wait_input_ready(page, cancel_event):
            if self._is_canceled(cancel_event):
                return "Buyruq to'xtatildi."
            return (
                "Brauzer profilida Google akkauntga kirilmagan!\n"
                "Vaqtincha web_bridge.py dan qatorini olib, "
                "gemini.google.com ga login qiling."
            )

        if mode and (new_chat or self._applied_modes.get(tab_role) != mode.strip().lower()):
            ok_mode, mode_msg = self._apply_mode_on_page(page, tab_role, mode, cancel_event)
            if not ok_mode:
                logger.info("Avto-rejim o'tkazishda eslatma: %s", mode_msg)

        chat_url_before = (page.url or "").split("?")[0]
        final_prompt = prompt
        used_prefix = False
        if system_prefix:
            turns_since_prime = self._primed_chats.get(chat_url_before, 999)
            if new_chat or turns_since_prime >= 8 or "/app/" not in chat_url_before:
                final_prompt = system_prefix + prompt
                used_prefix = True

        prev_state = page.evaluate(JS_READ_STATE)
        prev_count = int(prev_state.get("count", 0))
        prev_text = str(prev_state.get("text", ""))

        attached_ok, attach_err = self._attach_file(page, file_path, cancel_event)
        if not attached_ok:
            return attach_err

        if self._is_canceled(cancel_event):
            return "Buyruq to'xtatildi."

        set_res = page.evaluate(JS_SET_TEXT, final_prompt)
        if not set_res or not set_res.get("ok") or set_res.get("len", 0) == 0:
            page.keyboard.insert_text(final_prompt)
        time.sleep(0.08)

        sent = page.evaluate(JS_CLICK_SEND)
        if not sent:
            page.keyboard.press("Enter")

        t_sent = time.monotonic()
        saw_new = False
        retried_enter = False
        last_text = ""
        stable_since: Optional[float] = None

        while time.monotonic() - t_sent < timeout_sec:
            if self._sleep_cancelable(0.15, cancel_event):
                try:
                    page.evaluate(JS_CLICK_STOP)
                except Exception:
                    pass
                return "Buyruq to'xtatildi."

            state = page.evaluate(JS_READ_STATE)
            cur_count = int(state.get("count", 0))
            cur_text = str(state.get("text", ""))
            generating = bool(state.get("generating", False))
            has_actions = bool(state.get("hasActions", False))
            input_len = int(state.get("inputLen", 0))

            if (
                not saw_new
                and not generating
                and not retried_enter
                and input_len > 0
                and (time.monotonic() - t_sent) > 2.5
            ):
                retried_enter = True
                if not page.evaluate(JS_CLICK_SEND):
                    page.keyboard.press("Enter")
                continue

            if cur_count > prev_count or (cur_text and cur_text != prev_text):
                saw_new = True

            if not saw_new:
                continue

            now = time.monotonic()
            if cur_text != last_text:
                last_text = cur_text
                stable_since = None
                continue

            if generating or not last_text or self._has_unclosed_json(last_text):
                stable_since = None
                continue

            if stable_since is None:
                stable_since = now
                continue

            req_window = 0.75 if has_actions else 1.6
            if now - stable_since >= req_window:
                chat_url_after = (page.url or "").split("?")[0]
                if system_prefix:
                    if used_prefix:
                        self._primed_chats[chat_url_after] = 1
                    else:
                        self._primed_chats[chat_url_after] = (
                            self._primed_chats.get(chat_url_after, 0) + 1
                        )
                logger.info(
                    "WebBridge [%s] yakunlandi: jami %.2fs",
                    tab_role,
                    now - t0,
                )
                return last_text

        if last_text:
            return last_text
        return "Brauzerdan javob kelishi juda uzoq cho'zildi."


    def enable_incoming_listener(self, callback: Callable[[str], None]) -> None:
        self._incoming_cb = callback
        self._last_seen_web_reply = ""
        self._ensure_worker_started()

    def send_chat_reply(self, text: str) -> None:
        self._pending_web_reply = text

    def _poll_incoming_chat_once(self) -> None:
        cb = getattr(self, "_incoming_cb", None)
        if cb is None:
            return
        # Avval navbatda turgan javob bo'lsa, chatga yozib yuboramiz
        pending = getattr(self, "_pending_web_reply", None)
        if pending:
            self._pending_web_reply = None
            page, _ = self._ensure_page(role="main", cancel_event=None)
            if page is not None and self._wait_input_ready(page, None):
                box = page.query_selector('div[contenteditable="true"], textarea')
                if box:
                    box.fill(pending)
                    page.keyboard.press("Enter")
            return

        # Chrome CDP orqali gemini.google.com sahifasini tekshiramiz
        if not self._is_cdp_alive():
            return
        page, _ = self._ensure_page(role="main", cancel_event=None)
        if page is None or page.is_closed():
            return
        if _is_gemini_generating(page):
            return

        latest = page.evaluate("""() => {
            const nodes = document.querySelectorAll('model-response, .model-response-text, message-content');
            if (!nodes.length) return '';
            return (nodes[nodes.length - 1].innerText || '').trim();
        }""")
        if not latest or latest == getattr(self, "_last_seen_web_reply", ""):
            return
        self._last_seen_web_reply = latest
        low_latest = latest.lower()
        if "i encountered an error doing what you asked" in low_latest or "something went wrong" in low_latest:
            retries = getattr(self, "_web_err_retries", 0)
            if retries < 3:
                self._web_err_retries = retries + 1
                self._last_seen_web_reply = f"__retry_{retries}__"
                self.send_chat_reply("Server xatosi bo'ldi. Oldingi qadamni qayta bajarib, ```json ... ``` kod bloki ichida javob ber.")
            return
        self._web_err_retries = 0
        if '"tool"' in latest or '"actions"' in latest:
            threading.Thread(target=cb, args=(latest,), daemon=True).start()

    def _playwright_worker_loop(self) -> None:
        while True:
            req, done_ev, box = self._job_queue.get()
            handler = (
                self._execute_switch_mode
                if req.get("type") == "switch_mode"
                else self._execute_ask
            )
            try:
                box["result"] = handler(req)
            except Exception as e:
                logger.warning("Playwright qayta ulanishga urinmoqda: %s", e)
                self._reset_connection()
                try:
                    box["result"] = handler(req)
                except Exception as e2:
                    logger.exception("Web Bridge yakuniy xatosi:")
                    box["result"] = f"Web Bridge xatoligi: {e2}"
            finally:
                done_ev.set()

    def _submit_job(self, req: dict[str, Any]) -> str:
        if sync_playwright is None:
            return (
                "Playwright o'rnatilmagan.\n"
                "Terminalda 'pip install playwright' buyrug'ini ishga tushiring."
            )

        acquired = self._bridge_lock.acquire(timeout=2.0)
        if not acquired:
            return "Brauzer Pro boshqa so'rov bilan band. Bir oz kuting yoki ⏹ bilan to'xtating."

        try:
            self._ensure_worker_started()
            done_ev = threading.Event()
            box: dict[str, str] = {}
            self._job_queue.put((req, done_ev, box))
            done_ev.wait()
            return box.get("result", "Javob olinmadi.")
        finally:
            self._bridge_lock.release()

    def switch_mode(
        self,
        mode: str,
        open_new_chat: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        if self._is_canceled(cancel_event):
            return "Buyruq to'xtatildi."
        return self._submit_job(
            {
                "type": "switch_mode",
                "mode": mode,
                "new_chat": open_new_chat,
                "cancel_event": cancel_event,
            }
        )

    def ask_web_gemini(
        self,
        prompt: str,
        file_path: Optional[str] = None,
        new_chat: bool = False,
        tab_role: str = "main",
        mode: str = "",
        system_prefix: str = "",
        timeout_sec: int = 180.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        if self._is_canceled(cancel_event):
            return "Buyruq to'xtatildi."
        return self._submit_job(
            {
                "type": "ask",
                "prompt": prompt,
                "file_path": file_path,
                "new_chat": new_chat,
                "tab_role": tab_role,
                "mode": mode,
                "system_prefix": system_prefix,
                "timeout_sec": timeout_sec,
                "cancel_event": cancel_event,
            }
        )

