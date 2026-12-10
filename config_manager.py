import copy
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("GeminiOverlay")

CURRENT_CONFIG_VERSION = 3

LEGACY_V1_HOTKEYS: dict[str, str] = {
    "toggle_expand": "alt+space",
    "snip_translate": "alt+q",
    "error_doctor": "alt+e",
    "voice_command": "alt+v",
    "toggle_hide": "alt+h",
}

DEFAULT_HOTKEYS: dict[str, str] = {
    "toggle_expand": "ctrl+alt+space",
    "snip_translate": "ctrl+alt+q",
    "error_doctor": "ctrl+alt+e",
    "voice_command": "ctrl+alt+v",
    "toggle_hide": "ctrl+alt+h",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "config_version": CURRENT_CONFIG_VERSION,
    "api_keys": [],
    "active_key_index": 0,
    "model_id": "gemini-3.5-flash",
    "window_x": None,
    "window_y": 24,
    "opacity": 0.94,
    "history_limit": 8,
    "max_tool_steps": 15,
    "web_bridge_cdp_url": "http://127.0.0.1:9222",
    "hotkeys": copy.deepcopy(DEFAULT_HOTKEYS),
}


class ConfigManager:
    """Thread-safe configuration manager with atomic persistence."""

    def __init__(self, app_dir: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        if app_dir is not None:
            self.app_dir = Path(app_dir)
        else:
            appdata = os.getenv("APPDATA") or str(Path.home())
            self.app_dir = Path(appdata) / "GeminiOverlay"
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.app_dir / "config.json"
        self.log_path = self.app_dir / "app.log"
        self.data: dict[str, Any] = self._load()

    def _deep_merge(self, default: dict[str, Any], loaded: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(default)
        for key, value in loaded.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = self._deep_merge(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
        return result

    def _migrate_if_needed(self, merged: dict[str, Any], raw_loaded: dict[str, Any]) -> bool:
        old_version = int(raw_loaded.get("config_version", 1))
        if old_version >= CURRENT_CONFIG_VERSION:
            return False

        if old_version < 2:
            hotkeys = merged.get("hotkeys", {})
            if isinstance(hotkeys, dict):
                for action, legacy_combo in LEGACY_V1_HOTKEYS.items():
                    current_val = str(hotkeys.get(action, "")).strip().lower()
                    if current_val == legacy_combo:
                        hotkeys[action] = DEFAULT_HOTKEYS[action]

        if old_version < 3:
            try:
                if int(merged.get("max_tool_steps", 5)) < 15:
                    merged["max_tool_steps"] = 15
            except (TypeError, ValueError):
                merged["max_tool_steps"] = 15

        merged["config_version"] = CURRENT_CONFIG_VERSION
        return True

    def _load(self) -> dict[str, Any]:
        with self._lock:
            if not self.config_path.exists():
                fresh = copy.deepcopy(DEFAULT_CONFIG)
                self._save_dict_locked(fresh)
                return fresh

            try:
                raw_text = self.config_path.read_text(encoding="utf-8")
                loaded = json.loads(raw_text)
                if not isinstance(loaded, dict):
                    raise ValueError("config.json root must be a JSON object.")
                merged = self._deep_merge(DEFAULT_CONFIG, loaded)
                if self._migrate_if_needed(merged, loaded):
                    self._save_dict_locked(merged)
                return merged
            except Exception as e:
                logger.warning("Failed to read config.json, creating backup: %s", e)
                try:
                    backup_path = self.config_path.with_suffix(".json.bak")
                    if self.config_path.exists():
                        os.replace(self.config_path, backup_path)
                except Exception:
                    pass
                fresh = copy.deepcopy(DEFAULT_CONFIG)
                self._save_dict_locked(fresh)
                return fresh

    def _save_dict_locked(self, data: dict[str, Any]) -> None:
        tmp_path = self.config_path.with_suffix(f".{os.getpid()}.tmp")
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())

        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                os.replace(tmp_path, self.config_path)
                return
            except (PermissionError, OSError) as e:
                last_err = e
                time.sleep(0.06 * (attempt + 1))

        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        if last_err is not None:
            raise last_err

    def save(self) -> None:
        with self._lock:
            self._save_dict_locked(self.data)

    def get_api_keys(self) -> list[str]:
        with self._lock:
            raw = self.data.get("api_keys", [])
            if not isinstance(raw, list):
                return []
            return [k.strip() for k in raw if isinstance(k, str) and k.strip()]

    def set_api_keys(self, keys: list[str]) -> None:
        with self._lock:
            cleaned = [k.strip() for k in keys if isinstance(k, str) and k.strip()]
            self.data["api_keys"] = cleaned
            if not cleaned or int(self.data.get("active_key_index", 0)) >= len(cleaned):
                self.data["active_key_index"] = 0
            self._save_dict_locked(self.data)

    def get_active_index(self) -> int:
        with self._lock:
            keys = self.get_api_keys()
            if not keys:
                return 0
            idx = int(self.data.get("active_key_index", 0))
            return idx % len(keys)

    def set_active_index(self, index: int) -> None:
        with self._lock:
            keys = self.get_api_keys()
            if keys:
                self.data["active_key_index"] = int(index) % len(keys)
                self._save_dict_locked(self.data)

    def get_model_id(self) -> str:
        with self._lock:
            val = str(self.data.get("model_id", "")).strip()
            return val if val else DEFAULT_CONFIG["model_id"]

    def set_model_id(self, model_id: str) -> None:
        with self._lock:
            cleaned = model_id.strip()
            if cleaned:
                self.data["model_id"] = cleaned
                self._save_dict_locked(self.data)

    def get_history_limit(self) -> int:
        with self._lock:
            try:
                return max(0, min(20, int(self.data.get("history_limit", 8))))
            except (TypeError, ValueError):
                return 8

    def get_max_tool_steps(self) -> int:
        with self._lock:
            try:
                return max(1, min(30, int(self.data.get("max_tool_steps", 15))))
            except (TypeError, ValueError):
                return 15

    def get_web_bridge_cdp_url(self) -> str:
        with self._lock:
            val = str(self.data.get("web_bridge_cdp_url", "")).strip()
            return val if val else DEFAULT_CONFIG["web_bridge_cdp_url"]

    def get_opacity(self) -> float:
        with self._lock:
            try:
                val = float(self.data.get("opacity", 0.94))
            except (TypeError, ValueError):
                val = 0.94
            return max(0.5, min(1.0, val))

    def set_opacity(self, value: float) -> None:
        with self._lock:
            self.data["opacity"] = round(max(0.5, min(1.0, float(value))), 2)
            self._save_dict_locked(self.data)

    def get_window_position(self) -> tuple[Optional[int], int]:
        with self._lock:
            wx = self.data.get("window_x")
            wy = self.data.get("window_y", 24)
            return (int(wx) if wx is not None else None, int(wy))

    def save_position(self, x: int, y: int) -> None:
        with self._lock:
            self.data["window_x"] = int(x)
            self.data["window_y"] = int(y)
            self._save_dict_locked(self.data)

    def get_hotkeys(self) -> dict[str, str]:
        with self._lock:
            raw = self.data.get("hotkeys", {})
            merged = copy.deepcopy(DEFAULT_HOTKEYS)
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, str) and v.strip():
                        merged[k] = v.strip().lower()
            return merged