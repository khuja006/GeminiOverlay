# GeminiOverlay

An autonomous Windows desktop overlay, browser automation bridge, and multi-agent supervisor powered by Gemini.

## Architecture

```text
[User / Hotkeys / Voice]
          |
          v
+-------------------+      +------------------+
|   ui_overlay.py   | <--> |  brain_router.py |
+-------------------+      +--------+---------+
          |                         |
          v                         +---> web_bridge.py (CDP / Browser)
+-------------------+               +---> agent_manager.py (Sub-Agents)
| security_guard.py |               +---> pc_tools.py (Desktop / OS)
+-------------------+               +---> voice_recorder.py
```

## Quick Start

1. Clone or open `GeminiOverlay-OpenSource`.
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Copy `config.example.json` to `%APPDATA%/GeminiOverlay/config.json` and add your Gemini API key.
4. Run the overlay:
   ```bash
   python main.py
   ```

## Meta-Proof: Autonomously Prepared by GeminiOverlay Itself

This open-source repository structure, sanitization pass, and verification workflow were prepared autonomously using the GeminiOverlay supervisor and tool pipeline without modifying the original reference workspace.

## Beta Collaboration & Support

- Telegram: @b27rs
- USDT (TRC20): TTiXLG6KjDxfhij8Yiohribc9URHWBufTv
- TON: UQDi05_9rh2qMvAHCu8xNvDc975Ax13RHofoPLtPboHE0yyg