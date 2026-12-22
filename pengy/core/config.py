"""Configuration management for Pengy."""
from __future__ import annotations

import getpass
import json
import os
import platform
import shutil
import socket
import tempfile
from datetime import date
from pathlib import Path

# Global override for config directory (set via --config-dir)
_config_dir_override: str | None = None

def set_config_dir(path: str) -> None:
    """Override the config directory (e.g. from --config-dir flag)."""
    global _config_dir_override
    _config_dir_override = path

def get_config_dir() -> Path:
    """Return the current config directory.

    Resolution order (highest priority first):
      1. ``_config_dir_override`` — set via :func:`set_config_dir` (CLI --config-dir, test fixtures)
      2. ``PENGY_CONFIG_DIR`` env var — CI / global test baseline
      3. ``~/.config/pengy`` — default user config directory
    """
    if _config_dir_override:
        return Path(_config_dir_override).expanduser().resolve()
    env = os.environ.get("PENGY_CONFIG_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return Path.home() / ".config" / "pengy"

CONFIG_FILE = Path("settings.json")
CHATS_FILE = Path("chats.json")
TASKS_FILE = Path("tasks.json")

def _config_path(*parts: str) -> Path:
    """Resolve a path relative to the config directory."""
    return get_config_dir().joinpath(*parts)

DEFAULT_SYSTEM_MESSAGE = (
    "You are a helpful assistant named Pengy. "
    "The current date is {date} and the user is {username} on host {hostname} which is {osinfo}."
)
# What Pengy calls itself, and the glyphs the shipped label templates use.
# The glyphs live in the templates, not in the renderer: a label string is
# rendered verbatim, so dropping the emoji is a settings edit.
AGENT_NAME = "Pengy"
_USER_GLYPH = "\U0001F9D1"
_ASSISTANT_GLYPH = "\U0001F916"


DEFAULTS = {
    # A local server, not a hosted API.  Pengy's audience runs Ollama or
    # llama.cpp on their own machine, so the default endpoint is the one those
    # users already have: Ollama's OpenAI-compatible port.  It needs no API key.
    "base_url": "http://127.0.0.1:11434/v1",
    "api_key": "",
    # Deliberately empty: a local server ships no model of its own (Ollama has
    # none bundled -- `ollama list` on a fresh install is empty), so naming one
    # would only be a lie that fails on the user's first message.  An empty
    # model produces Pengy's own "pick a model" instructions instead
    # (llm_client.no_model_help).
    "model": "",
    "system_message": DEFAULT_SYSTEM_MESSAGE,
    "tool_confirmation": "none",  # "all" | "safe" | "none"
    # Render `[YYYY-MM-DD HH:MM:SS] ` from each message's stored `ts` into the
    # provider view so the model can reason about elapsed time between tool
    # calls. "off" | "tools" | "tools+user". Recording `ts` is unconditional
    # (free local metadata, same as the Rust GUI's user/assistant stamps);
    # this flag only gates rendering. The stamp is a pure function of the
    # stored ts, so stamped history is byte-stable and cache-safe (design
    # doc §2 I2 — never derive a stamp from "now" at render time).
    "timestamps_in_provider_view": "tools",
    "reasoning_effort": "",  # "" (provider default) | "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"
    "preserve_reasoning": False,
    # Live streaming for the Python frontends: text deltas paint as the model
    # writes, settled markdown blocks format as they complete, and the
    # persisted message is identical either way. On by default; turn it off
    # for the classic render (whole reply at once) -- some proxies mishandle
    # server-sent events, and the batch path is the known-good transport.
    "stream": True,
    "context_keep_turns": 0,
    "auto_context_recovery": True,
    "recovery_keep_turns": 3,
    "output_token_limit": 0,  # 0 omits provider output limit
    "output_token_parameter": "max_tokens",  # or max_completion_tokens
    "context_window": 0,
    "context_windows": {},
    "context_window_modes": {},
    "context_window_auto": False,
    "compact_at_percent": 75,
    "empty_reply_thinking_off": "",
    "empty_reply_thinking_off_models": {},
    "ui_scale": 100,
    "theme_mode": "system",  # "system" | "light" | "dark"
    "theme_accent": "default",  # "default" | "blue" | "teal" | "green" | "orange" | "red" | "pink" | "purple"
    "status_dot_style": "circle",  # "circle" | "gel" — how the sidebar status dot is drawn
    "user_agent": "PengyAgent/1.0",
    "llm_timeout": 300,
    "tool_timeout": 300,
    "tool_output_max_chars": 250000,  # chars — snipped (head+tail) if exceeded
    "download_max_mb": 100,           # MB — default download size cap; 0 = unlimited
    "image_max_dimension": 4096,   # px — Anthropic limit is 8000, 4096 is safe
    "image_max_mb": 4.5,            # MB — Anthropic limit is 5
    "image_quality": 85,             # JPEG quality 0–100
    "attachment_context_keep_turns": 4, # recent user turns whose media is sent again
    # Skills folder. Empty means the documented default (~/skills), which is
    # also what PengyOS images seed through /etc/skel/skills. Set it to point at
    # a shared/synced tree instead — only one path is ever consulted, and
    # Settings → Extras shows and edits this value.
    "skills_dir": "",
    # Chat role labels. The label is the whole string that gets rendered: the
    # renderer no longer appends a glyph, so deleting the emoji, moving it in front of
    # the name, or renaming the agent are all settings edits, not code edits.
    # {username} and {hostname} expand the way they do in the system-message
    # template, so there is no new vocabulary to learn; leaving a token out of a
    # label simply omits it. {hostname} expands to ' (host)' only when
    # show_node_in_label names the machine -- it matters because chats are shared
    # between machines.
    #
    # Two fields, one per role, and nothing else to keep straight: the human side is
    # not stored on its own, because it is just {username} in the label, and
    # {username} is the login name the system prompt already uses. Someone who wants
    # their own name shown writes it into the label. Labels are derived at render
    # time and never written to the chat file.
    "user_label": f"You {_USER_GLYPH}",
    "assistant_label": f"{AGENT_NAME}{{hostname}} {_ASSISTANT_GLYPH}",
    "show_node_in_label": True,
}


def _expand_label(template: str, username: str, hostname_slot: str) -> str:
    """Fill ``{username}`` / ``{hostname}`` in a label template.

    Same placeholder vocabulary as the system-message template, so nothing new has
    to be learned. Leaving a token out of a template simply omits that value --
    there is no hidden appending.
    """
    return (template.replace("{username}", username)
            .replace("{hostname}", hostname_slot)).strip()


def _label_text(config: dict, key: str) -> str:
    """The configured label, falling back to the shipped default.

    Stripped before the fallback test, so a whitespace-only value counts as blank
    and cannot render an empty label.
    """
    return (config.get(key) or "").strip() or DEFAULTS[key]


def chat_identity(config: dict) -> tuple[str, str]:
    """Return ``(human label, assistant label)`` for the chat role labels.

    Both labels are complete strings taken from config and rendered verbatim: the
    glyph is in the string, not added by the renderer, so deleting it, moving it
    before the name, or renaming the agent are all settings edits. A blank field
    falls back to the shipped default, so a cleared field can never render an
    empty label.

    ``{username}`` is the login name, the same value the system prompt uses; write
    a name into the field to show one instead.

    Derived at render time from the config of the machine doing the rendering,
    never read from the chat file: the same chat is opened on several machines,
    so "who answered this" is a property of the node, not of the stored message.
    That keeps this display-only -- existing chats need no migration and nothing is
    written to them.
    """
    username = getpass.getuser()
    # A label that names the machine renders as 'Pengy (host)'; with no hostname
    # available it renders as 'Pengy', not 'Pengy ()'. Same guard in the C++ and Rust
    # editions.
    hostname = socket.gethostname()
    host_slot = f" ({hostname})" if (hostname and
                                      config.get("show_node_in_label", DEFAULTS["show_node_in_label"])) else ""
    user = _expand_label(_label_text(config, "user_label"), username, host_slot)
    assistant = _expand_label(_label_text(config, "assistant_label"), username, host_slot)
    return user, assistant


def render_system_message(template: str) -> str:
    """Fill dynamic placeholders in a system message template."""
    return template.format(
        date=date.today().strftime("%B %d, %Y"),
        username=getpass.getuser(),
        hostname=socket.gethostname(),
        osinfo=f"{platform.system()} {platform.release()}",
    )


def _atomic_write(target: Path, data) -> None:
    """Write *data* as JSON to *target* atomically (via temp + rename)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _safe_json_load(path: Path) -> dict | list | None:
    """Load JSON from *path*, returning None if the file is missing or corrupt.

    A corrupt file is renamed to *.corrupt-timestamp* so the user can
    recover data manually, and the caller will start with a fresh default.
    """
    if not path.exists():
        return None
    try:
        # "utf-8-sig" reads a plain UTF-8 file unchanged and tolerates a leading
        # BOM, which PowerShell 5.1's `Set-Content -Encoding utf8` always writes.
        # With plain "utf-8" a BOM raised JSONDecodeError, the user's settings were
        # renamed to settings.json.corrupt-<ts>, and the app came up on defaults.
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        import time
        backup = path.with_name(
            f"{path.name}.corrupt-{int(time.time())}"
        )
        try:
            shutil.move(str(path), str(backup))
        except OSError:
            pass
        return None


def load_config() -> dict:
    """Load configuration from JSON file, with corruption recovery.

    On first run (no file exists), writes defaults to disk so the file
    is immediately available for hand-editing.
    """
    _config_path().mkdir(parents=True, exist_ok=True)
    saved = _safe_json_load(_config_path("settings.json"))
    if saved is not None and isinstance(saved, dict):
        config = {**DEFAULTS, **saved}
        _migrate_config(config, saved)
        return config
    # First run — persist defaults so the file exists for hand-editing
    config = DEFAULTS.copy()
    save_config(config)
    return config


def _migrate_config(config: dict, saved: dict) -> None:
    """Migrate legacy boolean fields to the new tool_confirmation string.

    *saved* is the raw data from disk (before defaults merge), so we can
    detect whether the user had old-style keys.
    """
    # Already migrated — just clean up any stale legacy keys
    if "tool_confirmation" in saved:
        config.pop("yolo_mode", None)
        config.pop("auto_approve_readonly", None)
        config.pop("display_name", None)
        return

    # Old-style keys present — convert them
    yolo = saved.get("yolo_mode", False)
    auto_readonly = saved.get("auto_approve_readonly", False)

    if yolo is True:
        config["tool_confirmation"] = "all"
    elif auto_readonly is True:
        config["tool_confirmation"] = "safe"
    else:
        config["tool_confirmation"] = "none"

    config.pop("yolo_mode", None)
    config.pop("auto_approve_readonly", None)


def save_config(config: dict) -> None:
    """Save configuration to JSON file atomically."""
    _atomic_write(_config_path("settings.json"), config)


def recovery_options(config: dict) -> dict:
    """One settings contract for GUI, CLI and web."""
    keys = ("auto_context_recovery", "recovery_keep_turns", "output_token_limit", "output_token_parameter",
            "context_window", "context_windows", "context_window_modes", "context_window_auto", "compact_at_percent",
            "empty_reply_thinking_off", "empty_reply_thinking_off_models")
    return {key: config.get(key, DEFAULTS[key]) for key in keys}


def compaction_policy(config: dict, model: str) -> tuple[str, int]:
    windows = config.get("context_windows", {}) or {}
    modes = config.get("context_window_modes", {}) or {}
    window = windows.get(model, config.get("context_window", 0))
    mode = modes.get(model)
    if mode not in ("off", "auto", "explicit"):
        mode = ("explicit" if window else "off") if model in windows or window else ("auto" if config.get("context_window_auto", False) else "off")
    return mode, window


def set_compaction_policy(config: dict, model: str, mode: str, window: int = 0, percent: int | None = None):
    """Change only the selected model. Never disable reactive recovery or remove checkpoints."""
    if not model.strip(): raise ValueError("Select a model before changing proactive compaction")
    if mode not in ("off", "auto", "explicit"): raise ValueError("Mode must be off, auto, or explicit")
    if mode == "explicit" and (not isinstance(window, int) or isinstance(window, bool) or not 1 <= window <= 2147483647):
        raise ValueError("Explicit window must be 1–2147483647 tokens")
    if percent is not None and (not isinstance(percent, int) or not 1 <= percent <= 100):
        raise ValueError("Threshold must be 1–100 percent")
    config["context_window_modes"] = {**(config.get("context_window_modes", {}) or {}), model: mode}
    if mode == "explicit": config["context_windows"] = {**(config.get("context_windows", {}) or {}), model: window}
    if percent is not None: config["compact_at_percent"] = percent
