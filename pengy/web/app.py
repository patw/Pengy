"""Pengy Web UI — Flask server-side-rendered chat interface."""

import json
import mimetypes
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import base64
import html
import io
import zipfile
from datetime import datetime
from pathlib import Path

import markdown as _md
import markdown.extensions
import markdown.treeprocessors
from flask import Flask, Response, jsonify, redirect, render_template, request, send_file, url_for
from pygments.formatters import HtmlFormatter

from pengy.core.about import (
    CATBEE_BLURB, CATBEE_URL, DESCRIPTION, GITHUB_URL, LICENSE_NAME, LICENSE_URL,
    WEBSITE_URL, copyright_line, edition_line,
)
from pengy.core.config import recovery_options, set_compaction_policy
from pengy.core.config import DEFAULTS, load_config, save_config, render_system_message
from pengy.core.stream_markdown import stream_markdown_prefix
from pengy.core.model_cache import cached_models_for, load_model_cache, save_model_cache
from pengy.core.llm_client import LLMClient
from pengy.core.chat_title import generate_title
from pengy.core.chat_search import search_chats
from pengy.core.chat_manager import (
    create_chat, delete_chat, get_chat, load_index, save_chat, save_chat_progress,
    clean_dangling_tool_calls, elide_old_tool_results, redact_last_message, add_usage,
    TITLE_SOURCES, TITLE_SOURCE_MODEL, TITLE_SOURCE_USER, now_ts,
)
from pengy.core.image_utils import preprocess as preprocess_image
from pengy.core.attachments import derivative_path, import_image_bytes, resolve_history, attachment_label
from pengy.core.text_attach import budget_for_model, read_text_attachment_bytes
from pengy.core import tools
from pengy.core import task_manager


app = Flask(__name__)

_workers: dict[str, "WebWorker"] = {}
_workers_lock = threading.Lock()

# Prompt lease (see WebWorker._await_user): a confirm/question/sudo prompt waits
# indefinitely while a browser is attached, is announced each minute when nobody
# is, and the run is stopped with a notice after the lease expires.
_PROMPT_POLL_SECONDS = 25.0
_PROMPT_NOTICE_SECONDS = 60.0
_PROMPT_LEASE_SECONDS = 1800.0

# Completed streams remain available briefly so a reconnecting browser can
# consume the terminal event.  Persisted chat history is authoritative after
# this grace period.
_EVENT_LOG_GRACE_SECONDS = 10 * 60

# ─── Request origin guard ─────────────────────────────────────────────────────
#
# Pengy Web has no authentication: anything that can reach it can run tools as
# the current user. Two browser-driven attacks defeat a loopback bind, since
# both are issued by the user's own browser:
#
#   CSRF          — a page on any origin auto-submits a form to 127.0.0.1 and
#                   rewrites settings (base_url, system_message, YOLO mode).
#   DNS rebinding — an attacker domain re-resolves to 127.0.0.1, so the browser
#                   treats it as same-origin and can *read* replies too.
#
# Two cheap checks close both. Neither uses tokens or sessions, so there is
# nothing to thread through templates.

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}

# Set by pengy.web.main from --host. When the operator explicitly binds a
# non-loopback address they are fronting this with a VM boundary, an nginx
# proxy, or their own auth, and Host will legitimately be an arbitrary domain,
# so the Host allowlist is skipped in that case.
_bound_host = "127.0.0.1"

# Extra hostnames accepted in Host *and* Origin, from --trusted-host. Required
# when running behind a reverse proxy on a loopback bind: nginx either forwards
# the public domain as Host (proxy_set_header Host $host) or forwards its own
# upstream address and leaves the browser's public Origin unmatched (nginx's
# default, Host $proxy_host). Naming the public hostname covers both.
_trusted_hosts: set[str] = set()


def set_bound_host(host: str) -> None:
    """Record the interface the server was told to bind (see _bound_host)."""
    global _bound_host
    _bound_host = host


def set_trusted_hosts(hosts) -> None:
    """Record hostnames this server may legitimately be reached as."""
    global _trusted_hosts
    _trusted_hosts = {_host_only(h) for h in hosts if h.strip()}


def _is_allowed_host(host: str) -> bool:
    return host in _LOOPBACK_HOSTS or host in _trusted_hosts


def _host_only(value: str) -> str:
    """Strip any :port from a Host/Origin authority, keeping [::1] intact."""
    value = value.strip()
    if value.startswith("["):                      # bracketed IPv6 literal
        end = value.find("]")
        if end != -1:
            return value[: end + 1].lower()
    # Only strip a trailing :port when it is unambiguous. A bare IPv6 literal
    # such as "::1" (from --host ::1) has many colons and no port.
    if value.count(":") == 1:
        value = value.split(":", 1)[0]
    return value.lower()


@app.before_request
def _guard_request_origin():
    """Reject cross-origin and rebound-DNS requests before any handler runs."""
    host = _host_only(request.host)

    # 1. DNS rebinding: when bound to loopback, the browser should only ever
    #    address us as localhost (or a --trusted-host name, for a proxy). An
    #    attacker-controlled name resolving to 127.0.0.1 arrives with that name
    #    in Host, so it fails here.
    if _host_only(_bound_host) in _LOOPBACK_HOSTS:
        if not _is_allowed_host(host):
            return jsonify({"error": "Invalid Host header"}), 403

    # 2. CSRF: accept an Origin matching the Host the request was actually sent
    #    to, or any --trusted-host (a proxy may forward its own upstream Host
    #    while the browser reports the public origin). An attacker page's
    #    Origin is its own, and never either of those. Origin is absent on
    #    non-browser clients (curl) and on same-origin GETs, so only enforce
    #    it when present.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("Origin")
        if origin:
            origin_host = _host_only(urllib.parse.urlsplit(origin).netloc)
            if origin_host != host and origin_host not in _trusted_hosts:
                return jsonify({"error": "Cross-origin request blocked"}), 403

    return None

# Allowed directories for serving local files via /files route.
# Only files under these directories (after symlink resolution) are served.
_ALLOWED_FILE_ROOTS = [
    Path.home() / "Pictures",
    Path.home() / "Downloads",
    Path.home() / "Desktop",
    Path("/tmp"),
]


def _safe_id(tool_call_id: str) -> str:
    """Convert a tool_call_id to a safe HTML element ID."""
    return "tc_" + re.sub(r"[^a-zA-Z0-9]", "", tool_call_id)

_SUMMARY_SECRET_KEYS = {
    "password", "passwd", "api_key", "apikey", "token", "access_token",
    "refresh_token", "authorization", "secret", "private_key",
}


def _tool_summary(name: str, args: object) -> str:
    """Return a short, non-sensitive description for a collapsed tool card."""
    if not isinstance(args, dict):
        return ""

    def value(key: str) -> str:
        raw = args.get(key, "")
        if key.lower() in _SUMMARY_SECRET_KEYS:
            return "[redacted]"
        if isinstance(raw, (dict, list)):
            return json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
        return str(raw).replace("\n", " ").strip()

    if name in {"read_file", "write_file", "replace_in_file", "directory_tree"}:
        summary = value("path")
    elif name == "read_multiple_files":
        paths = args.get("paths")
        summary = f"{len(paths)} files" if isinstance(paths, list) else ""
    elif name in {"web_search"}:
        summary = value("query")
    elif name == "fetch_url":
        summary = value("url")
    elif name == "download_file":
        summary = value("filename") or value("url")
    elif name == "run_bash":
        summary = value("command")
        if value("host"):
            summary = f"{value('host')}: {summary}"
    elif name == "run_powershell":
        summary = value("command")
    elif name == "run_python":
        summary = value("code")
    elif name in {"search_content", "glob"}:
        pattern = value("pattern")
        path = value("path")
        summary = f"{pattern} in {path}" if pattern and path else pattern or path
    elif name == "apply_changes":
        changes = args.get("changes")
        summary = f"{len(changes)} files" if isinstance(changes, list) else ""
    elif name == "ask_user_question":
        questions = args.get("questions")
        summary = f"{len(questions)} questions" if isinstance(questions, list) else ""
    else:
        for key, raw in args.items():
            if key.lower() in _SUMMARY_SECRET_KEYS:
                continue
            summary = str(raw).replace("\n", " ").strip()
            if summary:
                break
        else:
            summary = ""

    return summary if len(summary) <= 100 else summary[:97].rstrip() + "…"


def _fix_file_urls(html: str) -> str:
    """Replace ``file://`` image URLs with ``/files?path=`` URLs that browsers can load.

    Browsers block ``file://`` URLs from HTTP pages as a security restriction.
    This converts them to a Flask-served route so images generated by tools
    (plot, image-gen, etc.) render correctly in the web UI.
    """
    def _replace(match: re.Match) -> str:
        quote = match.group(1)
        file_url = match.group(2)
        # Strip the file:// prefix
        raw = file_url[7:] if file_url.startswith("file://") else file_url
        # Expand ~ to the user's home directory
        if raw.startswith("~"):
            raw = str(Path.home()) + raw[1:]
        # URL-encode the path so it survives as a query parameter
        quoted = urllib.parse.quote(raw, safe="")
        return f'src={quote}/files?path={quoted}{quote}'

    # Match <img src="file://..."> — capture the quote and the URL separately
    html = re.sub(
        r'src=(["\'])(file://[^"\']+)\1',
        _replace,
        html,
    )
    return html


# URL schemes a rendered link or image may keep.  Scheme-less URLs (relative
# paths, local file paths, #anchors) are always fine; file: is rewritten to
# /files by _fix_file_urls().
_SAFE_URL_SCHEMES = {"http", "https", "mailto", "file"}
_URL_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.-]*):")


class _SafeUrls(_md.treeprocessors.Treeprocessor):
    def run(self, root):
        for el in root.iter():
            attr = {"a": "href", "img": "src"}.get(el.tag)
            if attr is None or el.get(attr) is None:
                continue
            # Browsers ignore whitespace and control characters inside a scheme.
            url = re.sub(r"[\x00-\x20]", "", el.get(attr)).lower()
            m = _URL_SCHEME_RE.match(url)
            if m and m.group(1) not in _SAFE_URL_SCHEMES:
                del el.attrib[attr]


class _SafeHtml(_md.extensions.Extension):
    """Model output is untrusted -- it can echo a fetched page -- and this HTML
    is served in the web UI's own origin, where a script could drive the API
    (/yolo, /send).  So raw HTML renders as text, as in the Rust and C++
    editions, and a link or image with a script-capable scheme
    (javascript:, data:, ...) loses its URL."""

    def extendMarkdown(self, md):
        md.preprocessors.deregister("html_block")
        md.inlinePatterns.deregister("html")
        md.treeprocessors.register(_SafeUrls(md), "safe_urls", 0)


# One reusable parser guarded by a lock; constructing a fresh Markdown() per
# message (as _md.markdown() does) is ~6x slower and this runs for every
# assistant message when a chat page is rendered. The lock keeps concurrent
# Flask request/worker threads from interleaving reset()/convert().
_md_parser = _md.Markdown(
    extensions=["fenced_code", "codehilite", "tables", _SafeHtml()],
    extension_configs={
        "codehilite": {"css_class": "highlight", "guess_lang": True}
    },
)
_md_lock = threading.Lock()


def _render_md(content: str) -> str:
    if not content:
        return ""
    with _md_lock:
        _md_parser.reset()
        html = _md_parser.convert(content)
    return _fix_file_urls(html)


def _render_reasoning_html(reasoning: str, rid) -> str:
    """Collapsible reasoning card for an assistant message, like tool cards.

    Completed turns show it collapsed with a first-line preview (the live
    stream already showed the thinking expanded while the model was writing
    it -- the same collapse-after-done the desktop view does).
    """
    if not reasoning or not str(reasoning).strip():
        return ""
    first_line = str(reasoning).split("\n", 1)[0]
    preview = first_line[:120] + ("…" if len(first_line) > 120 else "")
    rid = re.sub(r"[^a-zA-Z0-9]", "", str(rid))
    return (
        f'<div class="reasoning-card mb-1">'
        f'<div class="reasoning-header" data-bs-toggle="collapse" '
        f'data-bs-target="#reasoning-{rid}" role="button" aria-expanded="false">'
        f'<i class="bi bi-lightbulb text-info" style="font-size:.8rem"></i>'
        f'<span class="fw-semibold">Reasoning</span>'
        f'<span class="reasoning-preview text-muted">{html.escape(preview)}</span>'
        f'<i class="bi bi-chevron-down ms-auto" style="font-size:.7rem"></i>'
        f'</div>'
        f'<div class="collapse" id="reasoning-{rid}">'
        f'<pre class="reasoning-output">{html.escape(str(reasoning))}</pre>'
        f'</div></div>'
    )


def _pygments_css() -> str:
    """Syntax-highlight CSS for both themes, scoped by ``data-bs-theme``.

    Both rule sets are always emitted; the ``data-bs-theme`` attribute on
    <html> decides which one applies, so switching themes needs no reload.
    Styles match the desktop GUI (see ui/theme.py): friendly / monokai.
    """
    light = HtmlFormatter(style="friendly").get_style_defs(
        '[data-bs-theme="light"] .highlight'
    )
    dark = HtmlFormatter(style="monokai").get_style_defs(
        '[data-bs-theme="dark"] .highlight'
    )
    return light + "\n" + dark


def _theme_mode(config: dict) -> str:
    """Return the configured theme mode, validated. 'system' is resolved client-side."""
    mode = config.get("theme_mode", "system")
    return mode if mode in ("system", "light", "dark") else "system"


def _first_cached_model(config: dict) -> str:
    """First model this endpoint last offered, if one was ever fetched.

    Stands in for the (deliberately empty) default model: a local server ships
    no model of its own, so "what this endpoint had last time" is a better guess
    than sending an empty model name.  With no cache either, the guard in
    ``LLMClient.chat`` explains how to choose one.
    """
    models = cached_models_for(config.get("base_url", ""))
    return models[0] if models else ""


def _build_messages(chat: dict, config: dict) -> list[dict]:
    system_msg = config.get("system_message", "")
    messages = []
    if system_msg:
        messages.append({"role": "system", "content": render_system_message(system_msg)})
    raw = clean_dangling_tool_calls(list(chat.get("messages", [])))
    raw = elide_old_tool_results(raw, config.get("context_keep_turns", 0))
    messages.extend(resolve_history(raw, attachment_keep_turns=int(config.get("attachment_context_keep_turns", 4) or 0), max_dimension=config.get("image_max_dimension", 4096), max_mb=config.get("image_max_mb", 4.5), quality=config.get("image_quality", 85)))
    return messages


def _group_messages(raw_messages: list[dict]) -> list[dict]:
    """Convert raw messages list to display-ready turn groups.

    User and assistant turns carry ``index``, the message's position in
    *raw_messages*, which search hits point at.  The repair below can insert
    placeholder tool results, so positions are taken before it.
    """
    positions = {id(m): i for i, m in enumerate(raw_messages)}
    messages = clean_dangling_tool_calls(list(raw_messages))
    turns = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        role = msg.get("role", "")

        if role == "user":
            turns.append({"type": "user", "content": msg.get("content", ""),
                          "index": positions.get(id(msg))})
            i += 1

        elif role == "assistant":
            content = msg.get("content") or ""
            tool_calls = msg.get("tool_calls")

            if tool_calls:
                if content:
                    m_index = positions.get(id(msg))
                    rid = m_index if m_index is not None else f"turn{i}"
                    turns.append({"type": "assistant",
                                  "html": _render_reasoning_html(
                                      msg.get("reasoning_content") or "", rid)
                                      + _render_md(content),
                                  "index": m_index})

                events = []
                for tc in tool_calls:
                    fn = tc.get("function", {})
                    try:
                        args = json.loads(fn.get("arguments", "{}"))
                    except Exception:
                        args = {}
                    tc_id = tc.get("id", "")
                    events.append({
                        "name": fn.get("name", "?"),
                        "args": args,
                        "tool_call_id": tc_id,
                        "safe_id": _safe_id(tc_id),
                        "summary": _tool_summary(fn.get("name", "?"), args),
                        "result": None,
                        "declined": False,
                    })

                i += 1
                while i < len(messages) and messages[i].get("role") == "tool":
                    tc_id = messages[i].get("tool_call_id", "")
                    result = messages[i].get("content", "")
                    for ev in events:
                        if ev["tool_call_id"] == tc_id:
                            ev["result"] = result
                            ev["declined"] = result in (
                                "Tool execution was declined by user.",
                                "Tool execution was cancelled by user.",
                            )
                    i += 1

                turns.append({"type": "tool_use", "events": events})

            else:
                if content:
                    m_index = positions.get(id(msg))
                    rid = m_index if m_index is not None else f"turn{i}"
                    turns.append({"type": "assistant",
                                  "html": _render_reasoning_html(
                                      msg.get("reasoning_content") or "", rid)
                                      + _render_md(content),
                                  "index": m_index})
                i += 1

        elif role in ("tool", "system"):
            i += 1
        else:
            i += 1

    return turns


# ─── WebWorker ────────────────────────────────────────────────────────────────

class WebWorker:
    """Drives the LLMClient generator in a background thread."""

    def __init__(self, chat: dict, config: dict, messages_override: list[dict] | None = None):
        self._chat = {**chat, "messages": list(chat.get("messages", []))}
        self._config = config
        self._messages_override = messages_override  # pre-built API messages
        # Live streaming state: the reply text so far, and the length of its
        # settled-markdown prefix (the part already rendered to HTML).
        self._stream_raw = ""
        self._stream_cut = 0
        # Append-only event log so reconnecting SSE clients can resume from
        # where they left off.  A single queue would drop events if a dead
        # connection happened to consume them during an auto-reconnect.
        self._events: list[dict] = []
        self._events_lock = threading.Lock()
        self._new_event = threading.Condition(self._events_lock)
        self._confirm_event = threading.Event()
        self._confirm_result: dict | None = None
        self._sudo_event = threading.Event()
        self._sudo_result: str | None = None
        self._done = False
        self._cancelled = False
        self._save_warned = False  # report a failed mid-turn save once, not per run
        # Attached SSE consumers.  The prompt lease keys on this: a prompt waits
        # forever while someone is watching, and is bounded when nobody is.
        self._viewers = 0
        # Every SSE stream runs on its own request thread; += is not atomic.
        self._viewers_lock = threading.Lock()
        self._yolo_this_turn = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        # Scope sudo credentials and active processes to this worker; web
        # sessions must not overwrite one another's provider or cache.
        self._tool_context = tools.ToolContext(sudo_provider=self._get_sudo_password)

    def start(self):
        self._thread.start()

    def cancel(self):
        self._cancelled = True
        self._tool_context.kill_all()
        self._confirm_event.set()
        self._sudo_event.set()

    def send_confirmation(self, confirmed: bool, tool_call_id: str, yolo_turn: bool = False):
        self._confirm_result = {
            "confirmed": confirmed,
            "tool_call_id": tool_call_id,
            "yolo_turn": yolo_turn,
        }
        self._confirm_event.set()

    def send_answers(self, answered: bool, tool_call_id: str, answers: list[str]):
        """Answer a pending ask_user_question (shares the confirm channel)."""
        self._confirm_result = {
            "answered": answered,
            "tool_call_id": tool_call_id,
            "answers": answers,
        }
        self._confirm_event.set()

    def send_sudo_password(self, password: str | None):
        self._sudo_result = password
        self._sudo_event.set()

    @property
    def event_count(self) -> int:
        """Number of events currently in the append-only log."""
        with self._events_lock:
            return len(self._events)

    def _put_event(self, event: dict) -> None:
        """Append an event to the log and wake any waiting SSE consumers."""
        with self._events_lock:
            self._events.append(event)
            if event.get("type") in ("final_response", "error"):
                self._done = True
            self._new_event.notify_all()

    def iter_events(self, start_index: int = 0, timeout: float = 3600.0):
        """Yield real log events and keepalives for this connection's lifetime.

        Lifetime expiry emits a nonterminal stream_rotate control frame. It
        never changes worker state or advances the append-only replay cursor.
        Never yield while holding ``_events_lock``: an SSE consumer can be
        suspended by a slow client at ``yield``, while the worker must still be
        able to append progress events.
        """
        deadline = time.monotonic() + timeout
        index = start_index
        # A viewer is attached for the lifetime of this generator: the worker's
        # prompt lease keys on it (see _await_user).
        with self._viewers_lock:
            self._viewers += 1
        try:
            while True:
                event = None
                with self._events_lock:
                    if index < len(self._events):
                        event = self._events[index]
                        index += 1
                    elif self._done:
                        return
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            # This connection expired, not the worker. A control
                            # event is deliberately absent from the replay log.
                            event = {"type": "stream_rotate"}
                        else:
                            notified = self._new_event.wait(timeout=min(remaining, 25.0))
                            if not notified:
                                event = {"type": "keepalive"}

                # Deliberately outside the mutex; see docstring above.
                if event is not None:
                    yield event
                    if event.get("type") in ("final_response", "error", "stream_rotate"):
                        return
        finally:
            with self._viewers_lock:
                self._viewers -= 1

    def _await_user(self, event: threading.Event) -> None:
        """Wait for the user to answer a prompt, announcing that we are waiting.

        While a browser is attached this waits indefinitely: a prompt must not
        expire out from under a user who stepped away (v1.11.4 removed the silent
        expiry for exactly that reason).  With no viewer attached, a notice is
        emitted each minute, and after ``_PROMPT_LEASE_SECONDS`` the run is
        cancelled *with a notice* -- a worker blocked forever on a prompt nobody
        can see keeps its thread alive and leaves the chat showing an active task
        forever, recoverable only by reopening the chat and pressing Stop.
        """
        waited = 0.0
        next_notice = _PROMPT_NOTICE_SECONDS
        while not event.wait(timeout=_PROMPT_POLL_SECONDS):
            if self._cancelled:
                return
            waited += _PROMPT_POLL_SECONDS
            if self._viewers > 0:
                # Someone is watching: the lease starts over when they leave.
                # Carrying the attached time over stopped a run ~25 s after a
                # tab that had held a prompt open for 30+ minutes was closed,
                # with a notice claiming nobody had been attached all along.
                waited = 0.0
                next_notice = _PROMPT_NOTICE_SECONDS
                continue
            if waited >= _PROMPT_LEASE_SECONDS:
                self._put_event({"type": "notice", "message":
                    "No browser has been attached to this chat for "
                    f"{int(_PROMPT_LEASE_SECONDS // 60)} minutes, so the waiting run is "
                    "being stopped. Open the chat to answer prompts, then send the "
                    "message again."})
                self.cancel()
                return
            if waited >= next_notice:
                self._put_event({"type": "notice", "message":
                    "Waiting for you to answer in this chat — no browser is currently "
                    "attached. Open the chat to continue, or press Stop."})
                next_notice = waited + _PROMPT_NOTICE_SECONDS

    def _get_sudo_password(self, host: str | None = None) -> str | None:
        self._sudo_event.clear()
        # host is None for the local machine; the modal names a remote host.
        self._put_event({"type": "sudo_request", "host": host})
        # Block until the user answers or cancels -- no silent expiry (see
        # _await_user for the lease that bounds it when nobody is watching).
        self._await_user(self._sudo_event)
        if self._cancelled:
            return None
        return self._sudo_result

    def _save_progress(self, chat: dict) -> None:
        """Mid-turn persistence: a failed write is reported, never fatal.

        By this point the model has answered and the tools have run, so a full
        disk must not throw a finished turn away.  The user is told once per run
        that history is no longer being saved; the answer still arrives.
        """
        if not save_chat_progress(chat) and not self._save_warned:
            self._save_warned = True
            self._put_event({
                "type": "notice",
                "message": "Chat history is not being saved (disk full, or the chat "
                           "directory is not writable). Continuing; the answer will "
                           "still be shown.",
            })

    def _live_usage(self, response: dict) -> dict:
        """Preview the chat's cumulative usage including this in-flight turn.

        Intermediate events carry the turn's running usage; adding it to the
        persisted total lets the navbar badge advance after every model round
        instead of only at ``final_response``. The persisted total is not written
        here, so a failed turn leaves no trace and the authoritative value is
        still produced by ``add_usage`` on the final response.
        """
        usage = response.get("usage") or {}
        base = self._chat.get("usage") if isinstance(self._chat, dict) else None
        base = base if isinstance(base, dict) else {}
        return {
            key: base.get(key, 0) + usage.get(key, 0)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        }

    def _run(self):
        config = self._config
        chat = self._chat
        try:
            tools.set_user_agent(config.get("user_agent", "PengyAgent/1.0"))
            tools.set_tool_timeout(config.get("tool_timeout", 300))
            tools.set_tool_output_max_chars(config.get("tool_output_max_chars", 250000))
            tools.set_download_max_mb(config.get("download_max_mb", 100))
            tools.set_image_limits(
                config.get("image_max_dimension", 4096),
                config.get("image_max_mb", 4.5),
                config.get("image_quality", 85),
            )

            llm = LLMClient(
                base_url=config.get("base_url", DEFAULTS["base_url"]),
                api_key=config.get("api_key", ""),
                model=config.get("model", DEFAULTS["model"]) or _first_cached_model(config),
                llm_timeout=config.get("llm_timeout", 300),
            )

            messages = self._messages_override or _build_messages(chat, config)
            tc_mode = config.get("tool_confirmation", "none")
            gen = llm.chat(
                messages,
                tool_confirmation=tc_mode,
                reasoning_effort=config.get("reasoning_effort", ""),
                preserve_reasoning=bool(config.get("preserve_reasoning", False)),
                cancel_fn=lambda: self._cancelled,
                tool_context=self._tool_context,
                chat_id=chat["id"],
                event_sink=self._put_event,
                timestamps_in_provider_view=config.get("timestamps_in_provider_view", "tools"),
                stream=bool(config.get("stream", DEFAULTS["stream"])),
                **recovery_options(config),
            )
            send_value = None

            while True:
                if self._cancelled:
                    break
                try:
                    response = gen.send(send_value) if send_value is not None else next(gen)
                except StopIteration:
                    break
                send_value = None
                rtype = response.get("type", "")

                if rtype in ("retrying", "context_compacted", "request_started"):
                    # Backoff sleep handled inside the generator; push event
                    # through so the SSE stream shows "Overloaded/Timeout, retrying…"
                    self._put_event(response)
                    continue

                if rtype == "reasoning_delta":
                    self._put_event({"type": "reasoning_delta",
                                     "text": response.get("text", "")})
                    continue

                if rtype == "delta":
                    # State-based delta: the whole in-progress tail, plus the
                    # settled-block HTML whenever it changed. Every event is
                    # self-contained, so a browser that reconnects mid-reply
                    # rebuilds the bubble from whichever event it lands on.
                    self._stream_raw += response.get("text", "")
                    cut = stream_markdown_prefix(self._stream_raw)
                    payload = {"type": "delta", "tail": self._stream_raw[cut:]}
                    if cut > self._stream_cut:
                        self._stream_cut = cut
                        payload["html"] = _render_md(self._stream_raw[:cut])
                    self._put_event(payload)
                    continue

                if rtype == "stream_reset":
                    self._stream_raw = ""
                    self._stream_cut = 0
                    self._put_event({"type": "stream_reset",
                                     "message": response.get("message", "")})
                    continue

                if rtype == "assistant_tool_calls":
                    self._yolo_this_turn = False
                    self._stream_raw = ""
                    self._stream_cut = 0
                    chat["messages"].append(response["message"])
                    self._save_progress(chat)
                    # The assistant often narrates before calling tools.  That
                    # text is persisted (and shows up on reload) but the live
                    # stream dropped it, so mid-turn commentary only appeared
                    # after a refresh.  Push it as its own event.
                    preamble = (response["message"].get("content") or "").strip()
                    if preamble:
                        self._put_event({
                            "type": "assistant_message",
                            "html": _render_reasoning_html(
                                        response["message"].get("reasoning_content") or "",
                                        len(chat["messages"]) - 1) + _render_md(preamble),
                        })

                elif rtype == "tool_request":
                    name = response.get("name", "")
                    tool_call_id = response.get("tool_call_id", "")
                    args = response.get("args", {})

                    skip_confirm = (
                        tc_mode == "all"
                        or (tc_mode == "safe" and tools.is_readonly_tool(name))
                    )
                    auto_approved = skip_confirm or self._yolo_this_turn

                    self._put_event({
                        "type": "tool_request",
                        "name": name,
                        "args": args,
                        "tool_call_id": tool_call_id,
                        "safe_id": _safe_id(tool_call_id),
                        "auto_approved": auto_approved,
                        "cumulative_usage": self._live_usage(response),
                    })

                    if not skip_confirm:
                        if self._yolo_this_turn:
                            send_value = {"confirmed": True, "tool_call_id": tool_call_id}
                        else:
                            self._confirm_event.clear()
                            # Block until the user answers or cancels -- no silent
                            # expiry (see _await_user for the lease).
                            self._await_user(self._confirm_event)
                            if self._cancelled:
                                break
                            result = self._confirm_result
                            if result and result.get("yolo_turn"):
                                self._yolo_this_turn = True
                            send_value = result
                            self._confirm_result = None

                elif rtype == "question_request":
                    questions = response.get("questions", [])
                    tool_call_id = response.get("tool_call_id", "")
                    self._put_event({
                        "type": "question_request",
                        "name": "ask_user_question",
                        "args": response.get("args", {"questions": questions}),
                        "questions": questions,
                        "tool_call_id": tool_call_id,
                        "safe_id": _safe_id(tool_call_id),
                        "cumulative_usage": self._live_usage(response),
                    })
                    self._confirm_event.clear()
                    # Block until the user answers or cancels -- no silent
                    # expiry (see _await_user for the lease).
                    self._await_user(self._confirm_event)
                    if self._cancelled:
                        break
                    result = self._confirm_result
                    if result and result.get("answered"):
                        send_value = {"answered": True, "tool_call_id": tool_call_id, "answers": result["answers"]}
                    else:
                        send_value = None
                    self._confirm_result = None

                elif rtype == "question_result":
                    content = response.get("content", "")
                    # The generator already put this on its own message list;
                    # persist it too, or the assistant tool_calls message above
                    # is left dangling in chat history. The event carries the
                    # creation-time ts; copy it so the persisted stamp is the
                    # one the model saw.
                    chat["messages"].append({
                        "role": "tool",
                        "tool_call_id": response["tool_call_id"],
                        "content": content,
                        "ts": response.get("ts") or now_ts(),
                    })
                    self._save_progress(chat)
                    self._put_event({
                        "type": "tool_result",
                        "tool_call_id": response["tool_call_id"],
                        "safe_id": _safe_id(response["tool_call_id"]),
                        "name": response.get("name", ""),
                        "content": content,
                        "declined": False,
                    })

                elif rtype == "tool_result":
                    content = response.get("content", "")
                    declined = response.get("declined", False)
                    chat["messages"].append({
                        "role": "tool",
                        "tool_call_id": response["tool_call_id"],
                        "content": content,
                        "ts": response.get("ts") or now_ts(),
                    })
                    self._save_progress(chat)
                    display = content if len(content) <= 3000 else content[:3000] + "\n… [truncated]"
                    self._put_event({
                        "type": "tool_result",
                        "tool_call_id": response["tool_call_id"],
                        "safe_id": _safe_id(response["tool_call_id"]),
                        "name": response.get("name", ""),
                        "content": display,
                        "declined": declined,
                    })

                elif rtype == "final_response":
                    content = response.get("content") or ""
                    chat["messages"].append(response.get("message") or {"role": "assistant", "content": content})
                    cumulative_usage = add_usage(chat, response.get("usage"))
                    self._save_progress(chat)
                    final_message = chat["messages"][-1] if isinstance(chat["messages"][-1], dict) else {}
                    self._put_event({
                        "type": "final_response",
                        "html": _render_reasoning_html(
                                    final_message.get("reasoning_content") or "",
                                    len(chat["messages"]) - 1) + _render_md(content),
                        "usage": response.get("usage", {}),
                        "cumulative_usage": cumulative_usage,
                    })
                    break

        except Exception as e:
            app.logger.error("Worker error for chat %s: %s", self._chat["id"], e)
            self._put_event({"type": "error", "message": str(e)})
        finally:
            self._done = True
            self._tool_context.clear_sudo()
            # Cancel and errors both leave the loop mid-turn, where the last
            # assistant message can hold tool_calls with no result behind them
            # (the API 400s on that next request).  Repair, then persist what
            # the turn got through.
            try:
                chat["messages"] = clean_dangling_tool_calls(chat["messages"])
                save_chat_progress(chat)
            except Exception as e:  # never let a save failure mask the run
                app.logger.error("Final save failed for chat %s: %s", chat["id"], e)
            # Do not depend on a client reconnecting to free completed
            # workers.  Keep the replay log for a bounded reconnect grace
            # period, then let persisted chat history take over.
            def cleanup() -> None:
                with _workers_lock:
                    if _workers.get(self._chat["id"]) is self:
                        del _workers[self._chat["id"]]
            timer = threading.Timer(_EVENT_LOG_GRACE_SECONDS, cleanup)
            timer.daemon = True
            timer.start()


# ─── Routes ───────────────────────────────────────────────────────────────────


@app.route("/")
def index():
    chats = load_index()
    if chats:
        return redirect(url_for("chat_view", chat_id=chats[0]["id"]))
    chat = create_chat()
    return redirect(url_for("chat_view", chat_id=chat["id"]))


@app.route("/chat/new", methods=["POST"])
def new_chat():
    chats = load_index()
    if chats and chats[0]["title"] == "New Chat" and not chats[0]["msg_count"]:
        return redirect(url_for("chat_view", chat_id=chats[0]["id"]))
    chat = create_chat()
    return redirect(url_for("chat_view", chat_id=chat["id"]))


@app.route("/chat/<chat_id>")
def chat_view(chat_id: str):
    chat = get_chat(chat_id)
    if not chat:
        return redirect(url_for("index"))
    # Sidebar summaries only — no message bodies needed to render the list.
    chats = load_index()
    config = load_config()
    turns = _group_messages(chat.get("messages", []))
    with _workers_lock:
        worker = _workers.get(chat_id)
    has_active_worker = worker is not None and not worker._done
    return render_template(
        "chat.html",
        chat=chat,
        chats=chats,
        config=config,
        turns=turns,
        pygments_css=_pygments_css(),
        has_active_worker=has_active_worker,
        theme_mode=_theme_mode(config),
    )


@app.route("/chat/<chat_id>/send", methods=["POST"])
def chat_send(chat_id: str):
    data = request.get_json() or {}
    content = (data.get("content") or "").strip()

    config = load_config()

    # Handle attached files (base64-encoded from client-side).
    attached_files = data.get("files") or []
    text_blocks = []
    image_parts = []
    attachment_refs = []

    if attached_files:
        import base64
        import tempfile
        max_dim = config.get("image_max_dimension", 4096)
        max_mb = config.get("image_max_mb", 4.5)
        quality = config.get("image_quality", 85)

        for f in attached_files:
            fname = f.get("name", "file")
            fmime = f.get("mime", "")
            fdata = base64.b64decode(f.get("data", ""))

            # Detect image by MIME or extension
            is_image = fmime.startswith("image/") or any(
                fname.lower().endswith(ext)
                for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
            )

            if is_image:
                try:
                    ref = import_image_bytes(fdata, fname, max_dimension=max_dim, max_mb=max_mb, quality=quality)
                    attachment_refs.append(ref)
                    resolved = resolve_history([{"role": "user", "content": "", "attachments": [ref]}], attachment_keep_turns=1, max_dimension=max_dim, max_mb=max_mb, quality=quality)[0].get("content", [])
                    image_parts.extend(p for p in resolved if isinstance(p, dict) and p.get("type") == "image_url")
                except Exception:
                    pass
            else:
                try:
                    fcontent, fnote = read_text_attachment_bytes(fdata, budget_for_model(config.get("model", ""), config))
                    text_blocks.append(f"[File: {fname}]\n```\n{fcontent}{fnote}\n```")
                except Exception:
                    pass

    # Build the final content/message
    if image_parts:
        # Multimodal message with images + optional text
        parts = list(image_parts)
        if text_blocks:
            parts.append({"type": "text", "text": "\n\n".join(text_blocks)})
        if content:
            parts.append({"type": "text", "text": content})
        # Message content is the multimodal array
        user_content = parts
        # For display/saving, use a placeholder-based string
        display_parts = [f"[Image: {f.get('name', 'image')}]" for f in attached_files
                         if f.get("mime", "").startswith("image/") or any(
                             f.get("name", "").lower().endswith(ext)
                             for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"))]
        if text_blocks:
            display_parts.append("\n\n".join(text_blocks))
        if content:
            display_parts.append(content)
        display_content = "\n".join(display_parts)
    elif text_blocks:
        content = "\n\n".join(text_blocks) + "\n" + content
        display_content = content
        user_content = content
    else:
        display_content = content
        user_content = content

    if not (content.strip() or text_blocks or image_parts):
        return jsonify({"error": "Empty message"}), 400

    chat = get_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404

    with _workers_lock:
        existing = _workers.get(chat_id)
    if existing:
        existing.cancel()

    # Store the display version in chat history (no base64 bloat)
    chat["messages"].append({"role": "user", "content": display_content, "ts": now_ts(), **({"attachments": attachment_refs} if attachment_refs else {})})
    if chat.get("title") == "New Chat":
        chat["title"] = display_content[:50] + ("…" if len(display_content) > 50 else "")
    save_chat(chat)

    # The worker will build the proper API message from chat history
    # Build the real API messages (with actual image data) for the worker
    api_messages = None
    if attachment_refs:
        api_messages = _build_messages(chat, config)

    worker = WebWorker(chat, config, messages_override=api_messages)
    with _workers_lock:
        _workers[chat_id] = worker
    worker.start()

    return jsonify({"status": "ok", "title": chat["title"]})


@app.route("/chat/<chat_id>/stream")
def chat_stream(chat_id: str):
    # Browser sends Last-Event-ID when EventSource auto-reconnects after a
    # drop.  Capture it here, inside the request context, before we hand the
    # generator off to Response.
    # Explicit `after` is used only when script code constructs a replacement
    # EventSource; normal EventSource reconnects retain Last-Event-ID.
    last_id = request.args.get("after", request.headers.get("Last-Event-ID"))
    try:
        resume_index = int(last_id) + 1 if last_id is not None else None
    except ValueError:
        resume_index = None
    if resume_index is not None and resume_index < 0:
        resume_index = 0

    def generate():
        worker = None
        for _ in range(30):
            with _workers_lock:
                worker = _workers.get(chat_id)
            if worker:
                break
            time.sleep(0.1)

        if not worker:
            yield f"data: {json.dumps({'type': 'error', 'message': 'No active task'})}\n\n"
            return

        # Tell the browser to retry after 1 s if the connection drops
        # (default is 3 s).  This makes reconnection after phone sleep / app
        # switch feel snappier.
        yield "retry: 1000\n\n"

        # Resume right after Last-Event-ID so no messages are replayed twice.
        start_index = resume_index if resume_index is not None else 0

        # Fresh connection (no Last-Event-ID) to a worker that's already done:
        # the chat page already rendered the history server-side, so only
        # replay the terminal event instead of the whole task.
        if resume_index is None and worker._done:
            start_index = max(0, worker.event_count - 1)

        try:
            event_index = start_index
            for event in worker.iter_events(start_index=start_index):
                if event.get("type") == "keepalive":
                    yield ": keepalive\n\n"
                elif event.get("type") == "stream_rotate":
                    # No id: control frames must never consume a real log ID.
                    yield 'event: stream_rotate\ndata: {}\n\n'
                else:
                    yield f"id: {event_index}\ndata: {json.dumps(event)}\n\n"
                    event_index += 1
        finally:
            with _workers_lock:
                # A disconnected stream never owns worker lifetime. Completed
                # logs are removed by the bounded grace-period cleanup started
                # by the worker, while an active worker survives reconnects.
                pass

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/chat/<chat_id>/confirm", methods=["POST"])
def chat_confirm(chat_id: str):
    data = request.get_json() or {}
    with _workers_lock:
        worker = _workers.get(chat_id)
    if not worker:
        return jsonify({"error": "No active task"}), 404
    worker.send_confirmation(
        confirmed=bool(data.get("confirmed")),
        tool_call_id=data.get("tool_call_id", ""),
        yolo_turn=bool(data.get("yolo_turn")),
    )
    return jsonify({"status": "ok"})


@app.route("/chat/<chat_id>/answer", methods=["POST"])
def chat_answer(chat_id: str):
    """Submit (or decline) answers to a pending ask_user_question."""
    data = request.get_json() or {}
    with _workers_lock:
        worker = _workers.get(chat_id)
    if not worker:
        return jsonify({"error": "No active task"}), 404
    answers = data.get("answers") or []
    if not isinstance(answers, list):
        answers = []
    worker.send_answers(
        answered=bool(data.get("answered")) and bool(answers),
        tool_call_id=data.get("tool_call_id", ""),
        answers=[str(a) for a in answers],
    )
    return jsonify({"status": "ok"})


@app.route("/chat/<chat_id>/sudo", methods=["POST"])
def chat_sudo(chat_id: str):
    data = request.get_json() or {}
    with _workers_lock:
        worker = _workers.get(chat_id)
    if not worker:
        return jsonify({"error": "No active task"}), 404
    worker.send_sudo_password(data.get("password"))
    return jsonify({"status": "ok"})


@app.route("/chat/<chat_id>/stop", methods=["POST"])
def chat_stop(chat_id: str):
    with _workers_lock:
        worker = _workers.get(chat_id)
    if worker:
        worker.cancel()
    return jsonify({"status": "ok"})


@app.route("/chat/<chat_id>/delete", methods=["POST"])
def chat_delete(chat_id: str):
    with _workers_lock:
        worker = _workers.pop(chat_id, None)
    if worker:
        worker.cancel()
    delete_chat(chat_id)
    return redirect(url_for("index"))


# ─── File serving for local images ────────────────────────────────────────────
@app.route("/attachments/<digest>/<derivative>")
def serve_attachment(digest: str, derivative: str):
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or derivative not in ("thumbnail", "display"):
        return jsonify({"error": "Invalid attachment"}), 400
    name = "thumbnail-256-v1.jpg" if derivative == "thumbnail" else "image-display-v1.jpg"
    path = derivative_path("sha256:" + digest, name)
    if not path.is_file():
        return jsonify({"error": "Attachment not found"}), 404
    response = send_file(str(path), mimetype="image/jpeg", max_age=0)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response



@app.route("/files")
def serve_file():
    """Serve a local file securely.

    Only files under allowed directories (Pictures, Downloads, Desktop, /tmp)
    are served.  Symlinks are resolved before the check to prevent escape.
    This lets tools like the plot skill render their output images in the
    browser, which blocks ``file://`` URLs from HTTP pages.
    """
    raw_path = request.args.get("path", "")
    if not raw_path:
        return jsonify({"error": "Missing path parameter"}), 400

    # Expand ~ and resolve to an absolute path with symlinks resolved
    try:
        p = Path(raw_path).expanduser().resolve()
    except (OSError, RuntimeError):
        return jsonify({"error": "Invalid path"}), 400

    if not p.is_file():
        return jsonify({"error": "File not found"}), 404

    # Security: ensure the resolved path is under an allowed root
    allowed = any(
        str(p).startswith(str(root.resolve()) + os.sep) or p == root.resolve()
        for root in _ALLOWED_FILE_ROOTS
    )
    if not allowed:
        return jsonify({"error": "Access denied"}), 403

    # Guess MIME type; default to image/png for unknown (most common for plots)
    mime, _ = mimetypes.guess_type(str(p))
    if mime is None:
        mime = "image/png"

    try:
        return send_file(str(p), mimetype=mime)
    except OSError:
        return jsonify({"error": "Cannot read file"}), 500


# ─── NEW: Export ──────────────────────────────────────────────────────────────

@app.route("/chat/<chat_id>/export")
def chat_export(chat_id: str):
    """Export the current chat as Markdown."""
    chat = get_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404

    lines = [
        f"# {chat.get('title', 'Chat')}",
        f"*Exported {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}*",
        "",
    ]
    for msg in chat.get("messages", []):
        role = msg.get("role", "?")
        content = msg.get("content", "")
        if isinstance(content, list):
            content = " ".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        if role == "user":
            lines.extend(["### 🧑 You"])
            lines.extend(
                attachment_label(ref)
                for ref in msg.get("attachments", [])
                if isinstance(ref, dict)
            )
            lines.extend([str(content or ""), ""])
        elif role == "assistant":
            tool_calls = msg.get("tool_calls") or []
            if tool_calls:
                lines.extend(["### 🤖 Assistant (tool calls)"])
                for tool_call in tool_calls:
                    function = tool_call.get("function", {})
                    lines.append(f"- **{function.get('name', '?')}**")
                lines.append("")
            if content:
                lines.extend(["### 🤖 Assistant", str(content), ""])
        elif role == "tool":
            lines.extend([
                f"#### 🔧 Tool result (`{msg.get('tool_call_id', '?')}`)",
                "```", str(content or ""), "```", "",
            ])

    safe_title = re.sub(
        r"[^a-zA-Z0-9 _-]", "", chat.get("title", "chat")
    ).strip()[:50] or "chat"
    return Response(
        "\n".join(lines),
        mimetype="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{safe_title}.md"'},
    )


@app.route("/chat/<chat_id>/export/<fmt>")
def chat_export_bundle(chat_id: str, fmt: str):
    """Export a chat as self-contained HTML or ZIP without external paths."""
    chat = get_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404
    if fmt not in {"html", "zip"}:
        return jsonify({"error": "format must be html or zip"}), 400
    title = chat.get("title", "Chat")
    safe = re.sub(r"[^a-zA-Z0-9 _-]", "", title).strip()[:50] or "chat"
    assets: dict[str, bytes] = {}
    rendered = []
    for msg in chat.get("messages", []):
        role, content = msg.get("role", "?"), msg.get("content", "")
        if isinstance(content, list):
            content = " ".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        images = []
        if role == "user":
            for ref in msg.get("attachments", []) or []:
                if not isinstance(ref, dict) or ref.get("kind") != "image":
                    continue
                try:
                    data = derivative_path(
                        str(ref["id"]), "image-display-v1.jpg"
                    ).read_bytes()
                    name = f"assets/image-{len(assets) + 1}.jpg"
                    assets[name] = data
                    src = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
                    images.append(
                        f"<p><img src='{__import__('html').escape(src, quote=True)}' "
                        f"alt='{__import__('html').escape(str(ref.get('name', 'Image')), quote=True)}'></p>"
                    )
                except (OSError, ValueError, KeyError):
                    images.append(
                        f"<p>[Attachment unavailable: "
                        f"{__import__('html').escape(str(ref.get('name', 'Image')))}]</p>"
                    )
        rendered.append(
            f"<section><h3>{__import__('html').escape(role.title())}</h3>"
            f"{''.join(images)}<pre>{__import__('html').escape(str(content or ''))}</pre></section>"
        )
    html = (
        "<!doctype html><meta charset='utf-8'><title>"
        + __import__('html').escape(title)
        + "</title><style>body{font:16px system-ui;max-width:900px;margin:2rem auto}"
        "section{border-bottom:1px solid #ddd;padding:1rem}pre{white-space:pre-wrap}"
        "img{max-width:100%;max-height:600px}</style><h1>"
        + __import__('html').escape(title) + "</h1>" + "".join(rendered)
    )
    if fmt == "html":
        return Response(html, mimetype="text/html", headers={"Content-Disposition": f'attachment; filename="{safe}.html"'})
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("index.html", html)
        for name, data in assets.items():
            archive.writestr(name, data)
    return Response(mem.getvalue(), mimetype="application/zip", headers={"Content-Disposition": f'attachment; filename="{safe}.zip"'})


# ─── NEW: Rename ──────────────────────────────────────────────────────────────

@app.route("/chat/<chat_id>/rename", methods=["POST"])
def chat_rename(chat_id: str):
    data = request.get_json() or {}
    new_title = (data.get("title") or "").strip()
    if not new_title:
        return jsonify({"error": "Empty title"}), 400
    # "model" when the client saves an unedited generated title; anything a
    # person typed is "user", which Bulk Rename never overwrites.
    source = data.get("source")
    if source not in TITLE_SOURCES:
        source = TITLE_SOURCE_USER

    chat = get_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404

    chat["title"] = new_title
    chat["title_source"] = source
    save_chat(chat)
    return jsonify({"status": "ok", "title": new_title})


@app.route("/chat/<chat_id>/title/generate", methods=["POST"])
def chat_generate_title(chat_id: str):
    """Suggest a title with the configured model. Does not save it."""
    chat = get_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404
    config = load_config()
    config["model"] = config.get("model") or _first_cached_model(config)
    try:
        title = generate_title(config, chat)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001 - reported to the browser
        return jsonify({"error": str(exc) or exc.__class__.__name__}), 502
    return jsonify({"title": title})


@app.route("/chat/<chat_id>/redact", methods=["POST"])
def chat_redact(chat_id: str):
    """Delete the last N raw messages (default 1) from the chat.

    The context-pruning "undo" button: repeatable all the way to an empty
    chat. Refused while a turn is in flight for this chat, since popping
    messages out from under an in-progress LLMClient generator (which holds
    its own snapshot mid-run) would race with the worker's own saves.
    """
    with _workers_lock:
        worker = _workers.get(chat_id)
    if worker is not None and not worker._done:
        return jsonify({"error": "Cannot redact while a response is in progress"}), 409

    data = request.get_json(silent=True) or {}
    try:
        n = int(data.get("count", 1))
    except (TypeError, ValueError):
        return jsonify({"error": "count must be an integer"}), 400
    if n < 1:
        return jsonify({"error": "count must be at least 1"}), 400

    chat = get_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404

    messages = chat.get("messages", [])
    before = len(messages)
    for _ in range(min(n, before)):
        messages = redact_last_message(messages)
    chat["messages"] = messages
    save_chat(chat)

    return jsonify({"status": "ok", "removed": before - len(messages), "message_count": len(messages)})


# ─── NEW: Slash Command Handler ───────────────────────────────────────────────

@app.route("/chat/<chat_id>/command", methods=["POST"])
def chat_command(chat_id: str):
    """Handle slash commands from the chat input."""
    data = request.get_json() or {}
    cmd_text = (data.get("command") or "").strip()

    if not cmd_text.startswith("/"):
        return jsonify({"error": "Not a command"}), 400

    parts = cmd_text.split()
    cmd = parts[0].lower()
    args = parts[1:]

    config = load_config()

    def _public(cfg: dict) -> dict:
        """Only the fields the client actually renders — never the API key."""
        return {
            "model": cfg.get("model", ""),
            "tool_confirmation": cfg.get("tool_confirmation", "none"),
        }

    # Commands that return config changes
    if cmd in ("/yolo",):
        modes = ["none", "safe", "all"]
        current = config.get("tool_confirmation", "none")
        new_mode = args[0].lower() if args and args[0].lower() in modes else modes[(modes.index(current) + 1) % 3]
        config["tool_confirmation"] = new_mode
        save_config(config)
        labels = {"all": "YOLO", "safe": "Safe", "none": "Confirm All"}
        return jsonify({
            "type": "config",
            "message": f"Tool Confirmation: {labels[new_mode]}",
            "config": _public(config),
        })

    if cmd == "/model" and args:
        config["model"] = args[0]
        save_config(config)
        return jsonify({
            "type": "config",
            "message": f"Model: {args[0]}",
            "config": _public(config),
        })

    if cmd in ("/new",):
        chat = create_chat()
        return jsonify({"type": "redirect", "url": url_for("chat_view", chat_id=chat["id"])})

    if cmd in ("/export",):
        return jsonify({"type": "redirect", "url": url_for("chat_export", chat_id=chat_id)})

    if cmd in ("/rename",) and args:
        new_title = " ".join(args)
        chat = get_chat(chat_id)
        if chat:
            chat["title"] = new_title
            chat["title_source"] = TITLE_SOURCE_USER
            save_chat(chat)
            return jsonify({"type": "rename", "title": new_title})

    if cmd in ("/title",):
        chat = get_chat(chat_id)
        if chat:
            title_config = dict(config)
            title_config["model"] = title_config.get("model") or _first_cached_model(title_config)
            try:
                new_title = generate_title(title_config, chat)
            except Exception as exc:  # noqa: BLE001 - reported in the chat
                return jsonify({"type": "message",
                                "message": f"Couldn't generate a title: {exc}"})
            chat["title"] = new_title
            chat["title_source"] = TITLE_SOURCE_MODEL
            save_chat(chat)
            return jsonify({"type": "rename", "title": new_title})

    if cmd in ("/help",):
        return jsonify({"type": "message", "message": (
            "Slash commands: /new /yolo [none|safe|all] /model <name> "
            "/rename <title> /title /export /help"
        )})

    return jsonify({"type": "message", "message": f"Unknown command: {cmd}. Try /help."})


# ─── Tasks (prompt templates) ─────────────────────────────────────────────────
# Chat-independent: same store (tasks.json) as the GUI's Tasks dialog. The
# client fills placeholders, renders here, then feeds the result through the
# normal /send path — same "render, then route through the ordinary send
# flow" shape as the GUI's task_played signal.

# ─── Chat search ──────────────────────────────────────────────────────────────
# Case-insensitive word matching over titles and user/assistant text (see
# pengy/core/chat_search.py). The sidebar filters titles client-side as you
# type and calls this on Enter.

@app.route("/search")
def search_view():
    query = request.args.get("q", "")
    results, done = [], {}
    for event in search_chats(query):
        if event["type"] == "result":
            results.append(event)
        elif event["type"] == "done":
            done = event
    return jsonify({"results": results, "truncated": bool(done.get("truncated"))})


@app.route("/tasks")
def list_tasks():
    tasks = task_manager.load_tasks()
    return jsonify({"tasks": [
        {
            "id": t["id"],
            "title": t.get("title", "Untitled Task"),
            "template": t.get("template", ""),
            "placeholders": task_manager.extract_placeholders(t.get("template", "")),
        }
        for t in tasks
    ]})


@app.route("/tasks/render", methods=["POST"])
def render_task():
    data = request.get_json(silent=True) or {}
    task = task_manager.get_task(data.get("id", ""))
    if not task:
        return jsonify({"error": "Task not found"}), 404

    values = data.get("values") or {}
    if not isinstance(values, dict):
        return jsonify({"error": "values must be an object"}), 400

    prompt = task_manager.render_template(task.get("template", ""), values).strip()
    return jsonify({"prompt": prompt})


# ─── NEW: Fetch Models API ────────────────────────────────────────────────────

@app.route("/models")
def api_models():
    """Return the model list for the configured endpoint.

    Serves the persistent cache when it matches the configured base URL,
    so the settings page is populated immediately without hitting the
    network.  ``?refresh=1`` forces a live fetch (and updates the cache);
    if that fetch fails, the stale cache is returned with ``stale: true``
    so the UI can still show *something*.
    """
    config = load_config()
    base_url = config.get("base_url", "").rstrip("/")
    api_key = config.get("api_key", "")
    models_url = f"{base_url}/models"
    refresh = request.args.get("refresh") in ("1", "true")

    cache = load_model_cache()
    cache_matches = bool(cache) and (
        cache["url"].rstrip("/").lower() == base_url.lower()
    )

    if cache_matches and not refresh:
        return jsonify({
            "models": cache["models"],
            "cached": True,
            "fetched_at": cache["fetched_at"],
        })

    try:
        req = urllib.request.Request(models_url)
        req.add_header("Authorization", f"Bearer {api_key}")
        req.add_header("api-key", api_key)
        req.add_header("User-Agent", config.get("user_agent", "PengyAgent/1.0"))
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        model_ids = sorted(m.get("id", "") for m in data.get("data", []) if m.get("id"))
        if model_ids:
            save_model_cache(base_url, model_ids)
        return jsonify({
            "models": model_ids,
            "cached": False,
            "fetched_at": int(time.time()) if model_ids else None,
        })
    except Exception as e:
        if cache_matches:  # live fetch failed — fall back to the stale list
            return jsonify({
                "models": cache["models"],
                "cached": True,
                "stale": True,
                "fetched_at": cache["fetched_at"],
                "error": str(e),
            })
        return jsonify({"error": str(e)}), 502


# ─── Favicon ───────────────────────────────────────────────────


_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"


@app.route("/favicon.ico")
def favicon():
    """Serve the PNG favicon."""
    png_path = _ASSETS_DIR / "icon.png"
    if not png_path.is_file():
        return "", 404
    return send_file(str(png_path), mimetype="image/png")


# ─── Settings ──────────────────────────────────────────────────────────────────


@app.route("/settings", methods=["GET", "POST"])
def settings_view():
    config = load_config()
    saved = False
    if request.method == "POST":
        if "compaction_mode" in request.form:
            try:
                selected = request.form.get("compaction_model", request.form.get("model", "")).strip()
                if selected != request.form.get("model", "").strip(): raise ValueError("Compaction model does not match selected model")
                mode = request.form["compaction_mode"]
                window = int(request.form.get("compaction_window", "0")) if mode == "explicit" else 0
                percent = int(request.form.get("compact_at_percent", config.get("compact_at_percent",75)))
                set_compaction_policy(config, selected, mode, window, percent)
            except ValueError as error:
                return str(error), 400
        for key in ["base_url", "model", "system_message", "user_agent"]:
            config[key] = request.form.get(key, "").strip()
        api_key = request.form.get("api_key", "").strip()
        if api_key:
            config["api_key"] = api_key
        tc = request.form.get("tool_confirmation", "none")
        if tc in ("all", "safe", "none"):
            config["tool_confirmation"] = tc
        mode = request.form.get("theme_mode", "system")
        if mode in ("system", "light", "dark"):
            config["theme_mode"] = mode
        effort = request.form.get("reasoning_effort", "")
        if effort in ("", "none", "minimal", "low", "medium", "high", "xhigh", "max"):
            config["reasoning_effort"] = effort
        config["preserve_reasoning"] = request.form.get("preserve_reasoning") == "1"
        ts_mode = request.form.get("timestamps_in_provider_view", "tools")
        if ts_mode in ("off", "tools", "tools+user"):
            config["timestamps_in_provider_view"] = ts_mode
        try:
            config["llm_timeout"] = max(1, int(request.form.get("llm_timeout", 300)))
        except ValueError:
            pass
        try:
            config["tool_timeout"] = max(1, int(request.form.get("tool_timeout", 300)))
        except ValueError:
            pass
        try:
            config["tool_output_max_chars"] = max(0, int(request.form.get("tool_output_max_chars", 250000)))
        except ValueError:
            pass
        try:
            config["download_max_mb"] = max(0, int(request.form.get("download_max_mb", 100)))
        except ValueError:
            pass
        try:
            config["context_keep_turns"] = max(0, int(request.form.get("context_keep_turns", 0)))
        except ValueError:
            pass
        save_config(config)
        saved = True
    chats = load_index()
    return render_template(
        "settings.html", config=config, saved=saved, chats=chats,
        compaction_config={k:config.get(k) for k in ("context_window","context_windows","context_window_modes","context_window_auto")},
        theme_mode=_theme_mode(config),
    )


@app.route("/about")
def about_view():
    config = load_config()
    chats = load_index()
    return render_template(
        "about.html", chats=chats, theme_mode=_theme_mode(config),
        edition_line=edition_line("Python"), github_url=GITHUB_URL,
        website_url=WEBSITE_URL, description=DESCRIPTION,
        catbee_blurb=CATBEE_BLURB, catbee_url=CATBEE_URL,
        copyright=copyright_line(),
        license_name=LICENSE_NAME, license_url=LICENSE_URL,
    )
