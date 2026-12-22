"""Tests for Pengy Web UI — pure functions, templates, and Flask routes.

Run with:  python -m pytest tests/test_web.py -v
"""

import json
import threading
import time
import tempfile
from pathlib import Path

import pytest

from pengy.web.app import (
    _safe_id,
    _render_md,
    _pygments_css,
    _build_messages,
    _group_messages,
    app,
    WebWorker,
    _tool_summary,
)


# ────────────────────────────────────────────────────────────────────
# Fixtures
# ────────────────────────────────────────────────────────────────────

def _drain_web_workers(timeout: float = 5.0) -> None:
    """Wait for any live ``pengy.web`` worker threads to finish their run.

    Each ``WebWorker`` runs on a daemon thread, and its incremental-persistence
    final save (the ``finally`` block) happens on that thread. Joining them
    before a temp ``PENGY_CONFIG_DIR`` is removed guarantees no in-flight write
    can race the ``rmtree`` below and fail it with ``Directory not empty``.
    """
    from pengy.web.app import _workers, _workers_lock

    with _workers_lock:
        workers = list(_workers.values())
        _workers.clear()
    for w in workers:
        if w._thread.is_alive():
            w._thread.join(timeout)


@pytest.fixture
def tmp_dirs():
    """Temporarily redirect pengy config/chats to a temp directory.

    Uses ``set_config_dir`` (the correct API since the config.py refactor)
    instead of monkey-patching module-level constants that no longer exist.
    """
    from pengy.core.config import set_config_dir, get_config_dir
    from pathlib import Path as _Path
    from pengy.core import config as cfg_mod

    with tempfile.TemporaryDirectory(prefix="pengy-webtest-") as cfg_dir:
        cfg_dir = _Path(cfg_dir)
        cfg_dir.mkdir(exist_ok=True)
        set_config_dir(str(cfg_dir))

        # Safety assertion — fail loudly rather than corrupt live data
        resolved = get_config_dir()
        real = _Path.home() / ".config" / "pengy"
        assert resolved != real, (
            f"Config dir not redirected! get_config_dir()={resolved} "
            f"matches real user config {real}. Aborting to protect live data."
        )

        yield cfg_dir, cfg_dir  # both config and chats live in the same dir now

        # Drain web-worker threads before the temp dir is removed: a worker
        # that just ended its run saves on a daemon thread, which can otherwise
        # race this cleanup.
        _drain_web_workers()

    # Reset config dir after test
    set_config_dir(None)


@pytest.fixture
def client(tmp_dirs):
    """Flask test client with isolated config/chats dirs."""
    app.config["SERVER_NAME"] = "localhost"
    app.config["APPLICATION_ROOT"] = "/"
    app.config["PREFERRED_URL_SCHEME"] = "http"
    return app.test_client()


# ────────────────────────────────────────────────────────────────────
# Pure function tests
# ────────────────────────────────────────────────────────────────────

class TestSafeId:
    def test_alphanumeric_passthrough(self):
        assert _safe_id("abc123") == "tc_abc123"

    def test_special_chars_stripped(self):
        assert _safe_id("call-1_foo:bar") == "tc_call1foobar"

    def test_empty(self):
        assert _safe_id("") == "tc_"

    def test_all_special(self):
        assert _safe_id("!@#$%^&*()") == "tc_"

    def test_uuid(self):
        assert _safe_id("a1b2c3d4-e5f6-7890") == "tc_a1b2c3d4e5f67890"


class TestRenderMd:
    def test_plain_text(self):
        html = _render_md("hello world")
        assert "<p>hello world</p>" in html

    def test_empty(self):
        assert _render_md("") == ""

    def test_raw_html_from_the_model_is_shown_not_parsed(self):
        # Model output can echo a fetched page; a script in the web UI's own
        # origin could drive the API (/yolo, /send).
        html = _render_md("hi <img src=x onerror=alert(1)>\n\n<script>alert(2)</script>\n\nx <br> y")
        assert "<img" not in html and "<script" not in html and "<br>" not in html
        assert "&lt;img src=x onerror=alert(1)&gt;" in html

    @pytest.mark.parametrize("url", [
        "javascript:alert(1)", "JaVaScRiPt:alert(1)", "java\tscript:alert(1)", "data:text/html,x", "vbscript:x",
    ])
    def test_script_capable_urls_are_dropped(self, url):
        html = _render_md(f"[link]({url}) ![img]({url})")
        assert "href" not in html and "src" not in html, html
        assert ">link</a>" in html

    def test_ordinary_urls_are_kept(self):
        html = _render_md("[a](https://x.org) [b](mailto:me@x.org) [c](/tmp/a.txt) [d](#top) "
                          "![e](file:///tmp/p.png)")
        for href in ('href="https://x.org"', 'href="mailto:me@x.org"', 'href="/tmp/a.txt"', 'href="#top"'):
            assert href in html
        assert 'src="/files?path=%2Ftmp%2Fp.png"' in html

    def test_html_in_code_blocks_is_still_shown(self):
        html = _render_md("```html\n<b>code</b>\n```")
        assert "&lt;" in html and "<b>" not in html

    def test_code_block(self):
        html = _render_md("```python\nprint('hi')\n```")
        assert "highlight" in html  # codehilite CSS class
        assert "print" in html

    def test_inline_code(self):
        html = _render_md("use `foo()` here")
        assert "<code>" in html

    def test_markdown_headers(self):
        html = _render_md("# Title\n## Subtitle")
        assert "<h1>" in html
        assert "<h2>" in html


class TestPygmentsCSS:
    def test_returns_css_string(self):
        css = _pygments_css()
        assert ".highlight" in css
        assert len(css) > 100


class TestBuildMessages:
    def test_empty_chat_no_system(self):
        chat = {"messages": []}
        config = {"system_message": "", "context_keep_turns": 0}
        result = _build_messages(chat, config)
        assert result == []

    def test_with_system_message(self):
        chat = {"messages": []}
        config = {"system_message": "You are {username}", "context_keep_turns": 0}
        result = _build_messages(chat, config)
        assert len(result) >= 1
        assert result[0]["role"] == "system"
        # Should have interpolated {username}
        assert "{username}" not in result[0]["content"]

    def test_messages_preserved(self):
        chat = {
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi"},
            ]
        }
        config = {"system_message": "", "context_keep_turns": 0}
        result = _build_messages(chat, config)
        assert result == chat["messages"]

    def test_dangling_tool_calls_cleaned(self):
        """_build_messages calls clean_dangling_tool_calls before returning."""
        chat = {
            "messages": [
                {"role": "user", "content": "read a file"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "tc1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": "{}"},
                        }
                    ],
                },
            ]
        }
        config = {"system_message": "", "context_keep_turns": 0}
        result = _build_messages(chat, config)
        # Should have synthesized a cancelled tool result
        assert len(result) == 3
        assert result[2]["role"] == "tool"
        assert "cancelled" in result[2]["content"].lower()


class TestToolSummary:
    @pytest.mark.parametrize("name,args,expected", [
        ("read_file", {"path": "/tmp/example.py"}, "/tmp/example.py"),
        ("fetch_url", {"url": "https://example.com/api"}, "https://example.com/api"),
        ("run_bash", {"command": "git status --short"}, "git status --short"),
        ("run_bash", {"command": "uptime", "host": "web1"}, "web1: uptime"),
        ("run_powershell", {"command": "Get-Service sshd"}, "Get-Service sshd"),
        ("search_content", {"pattern": "EventSource", "path": "~/dev/Pengy"}, "EventSource in ~/dev/Pengy"),
        ("apply_changes", {"changes": [{}, {}]}, "2 files"),
        ("ask_user_question", {"questions": [{}, {}, {}]}, "3 questions"),
    ])
    def test_known_tool_summaries(self, name, args, expected):
        assert _tool_summary(name, args) == expected

    def test_summary_redacts_secret_values(self):
        assert _tool_summary("custom", {"api_key": "do-not-show"}) == ""
        assert _tool_summary("custom", {"password": "do-not-show", "path": "/tmp/x"}) == "/tmp/x"

    def test_summary_is_bounded_and_flattens_newlines(self):
        summary = _tool_summary("run_bash", {"command": "line one\n" + "x" * 200})
        assert "\n" not in summary
        assert len(summary) <= 100

class TestGroupMessages:
    """The _group_messages function converts raw messages list to
    display-ready turn groups for the templates."""

    def test_empty(self):
        assert _group_messages([]) == []

    def test_simple_user_assistant(self):
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]
        turns = _group_messages(messages)
        assert len(turns) == 2
        assert turns[0] == {"type": "user", "content": "hello", "index": 0}
        assert turns[1] == {"type": "assistant", "html": _render_md("hi there"), "index": 1}

    def test_tool_use_with_result(self):
        messages = [
            {"role": "user", "content": "read a file"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "/tmp/test.txt"}',
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "file contents here"},
            {"role": "assistant", "content": "I read: file contents here"},
        ]
        turns = _group_messages(messages)
        assert len(turns) == 3
        assert turns[0]["type"] == "user"
        assert turns[1]["type"] == "tool_use"
        assert len(turns[1]["events"]) == 1
        ev = turns[1]["events"][0]
        assert ev["name"] == "read_file"
        assert ev["args"] == {"path": "/tmp/test.txt"}
        assert ev["tool_call_id"] == "call_1"
        assert ev["result"] == "file contents here"
        assert ev["declined"] is False
        assert turns[2]["type"] == "assistant"
        assert "file contents here" in turns[2]["html"]

    def test_tool_declined(self):
        messages = [
            {"role": "user", "content": "delete something"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "run_bash",
                            "arguments": '{"command": "rm -rf /"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": "Tool execution was declined by user.",
            },
        ]
        turns = _group_messages(messages)
        ev = turns[1]["events"][0]
        assert ev["declined"] is True
        assert ev["result"] is not None

    def test_tool_cancelled(self):
        messages = [
            {"role": "user", "content": "run something"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_x",
                        "type": "function",
                        "function": {"name": "run_bash", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_x",
                "content": "Tool execution was cancelled by user.",
            },
        ]
        turns = _group_messages(messages)
        ev = turns[1]["events"][0]
        assert ev["declined"] is True

    def test_multiple_tool_calls(self):
        messages = [
            {"role": "user", "content": "read two files"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_a",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "/tmp/a.txt"}',
                        },
                    },
                    {
                        "id": "call_b",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "/tmp/b.txt"}',
                        },
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "call_a", "content": "content A"},
            {"role": "tool", "tool_call_id": "call_b", "content": "content B"},
            {"role": "assistant", "content": "got both"},
        ]
        turns = _group_messages(messages)
        assert len(turns) == 3
        events = turns[1]["events"]
        assert len(events) == 2
        assert events[0]["tool_call_id"] == "call_a"
        assert events[0]["result"] == "content A"
        assert events[1]["tool_call_id"] == "call_b"
        assert events[1]["result"] == "content B"

    def test_assistant_with_content_and_tool_calls(self):
        """Assistant message with both text content and tool_calls."""
        messages = [
            {"role": "user", "content": "read the file"},
            {
                "role": "assistant",
                "content": "Let me read that file for you.",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "/tmp/x.txt"}',
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "hello world"},
            {"role": "assistant", "content": "The file says: hello world"},
        ]
        turns = _group_messages(messages)
        # Should produce: user, assistant (text only), tool_use, assistant
        assert len(turns) == 4
        assert turns[0]["type"] == "user"
        assert turns[1]["type"] == "assistant"
        assert "Let me read" in turns[1]["html"]
        assert turns[2]["type"] == "tool_use"
        assert turns[3]["type"] == "assistant"

    def test_system_messages_skipped(self):
        messages = [
            {"role": "system", "content": "you are helpful"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        turns = _group_messages(messages)
        assert len(turns) == 2
        assert turns[0]["type"] == "user"
        assert turns[1]["type"] == "assistant"

    def test_tool_role_without_assistant_preceding_is_skipped(self):
        """A stray tool message without preceding tool_calls is skipped."""
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "tool", "tool_call_id": "orphan", "content": "orphan result"},
            {"role": "assistant", "content": "hello"},
        ]
        turns = _group_messages(messages)
        assert len(turns) == 2
        assert turns[0]["type"] == "user"
        assert turns[1]["type"] == "assistant"

    def test_safe_id_in_turn_events(self):
        messages = [
            {"role": "user", "content": "run"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1_foo:bar",
                        "type": "function",
                        "function": {"name": "run", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call-1_foo:bar", "content": "done"},
        ]
        turns = _group_messages(messages)
        ev = turns[1]["events"][0]
        assert ev["safe_id"] == "tc_call1foobar"

    def test_malformed_tool_arguments(self):
        """Tools with unparseable arguments should default to empty dict."""
        messages = [
            {"role": "user", "content": "do thing"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "bad",
                        "type": "function",
                        "function": {
                            "name": "do_thing",
                            "arguments": "not valid json {{{",
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "bad", "content": "ok"},
        ]
        turns = _group_messages(messages)
        ev = turns[1]["events"][0]
        assert ev["args"] == {}


# ────────────────────────────────────────────────────────────────────
# WebWorker tests (no LLM needed)
# ────────────────────────────────────────────────────────────────────

class TestWebWorker:
    def test_creation(self, tmp_dirs):
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        assert w._chat["id"] == "test-id"
        assert not w._done
        assert not w._cancelled

    def test_cancel_sets_flag_and_events(self, tmp_dirs):
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        w.cancel()
        assert w._cancelled is True
        # Events should be set so blocked waits wake up
        assert w._confirm_event.is_set()
        assert w._sudo_event.is_set()

    def test_send_confirmation(self, tmp_dirs):
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        w.send_confirmation(True, "call-1", yolo_turn=False)
        assert w._confirm_event.is_set()
        assert w._confirm_result == {
            "confirmed": True,
            "tool_call_id": "call-1",
            "yolo_turn": False,
        }

    def test_send_confirmation_yolo(self, tmp_dirs):
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        w.send_confirmation(True, "call-x", yolo_turn=True)
        assert w._confirm_result["yolo_turn"] is True

    def test_send_sudo_password(self, tmp_dirs):
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        w.send_sudo_password("hunter2")
        assert w._sudo_event.is_set()
        assert w._sudo_result == "hunter2"

    def test_sudo_request_names_host(self, tmp_dirs):
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        w._sudo_result = "pw"
        w._sudo_event.set()
        events = []
        w._put_event = events.append
        w._sudo_event.wait = lambda timeout=None: True
        assert w._tool_context.sudo_provider("web1") == "pw"
        assert w._tool_context.sudo_provider(None) == "pw"
        assert events == [{"type": "sudo_request", "host": "web1"},
                          {"type": "sudo_request", "host": None}]

    def test_send_sudo_password_none(self, tmp_dirs):
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        w.send_sudo_password(None)
        assert w._sudo_result is None

    def test_iter_events_empty_queue_done(self, tmp_dirs):
        """If worker is marked done with empty queue, iter_events finishes."""
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        w._done = True
        events = list(w.iter_events(timeout=0.5))
        assert events == []

    def test_iter_events_keepalives(self, tmp_dirs):
        """iter_events yields keepalives when queue is empty and not done."""
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        # Start iterating with a short timeout; queue is empty, not done
        events = list(w.iter_events(timeout=0.1))
        # Should get keepalives until timeout
        keepalives = [e for e in events if e.get("type") == "keepalive"]
        assert len(keepalives) >= 1
        # Connection expiry is not a task error and doesn't touch the log.
        assert events[-1] == {"type": "stream_rotate"}
        assert not any(e.get("type") == "error" for e in events)
        assert not w._done
        assert w.event_count == 0
    def test_iter_events_resumes_from_index(self, tmp_dirs):
        """A reconnecting consumer can start from any past event index."""
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        w._put_event({"type": "tool_request", "name": "a"})
        w._put_event({"type": "tool_result", "name": "a"})
        w._put_event({"type": "final_response", "html": "<p>hi</p>"})

        # Start from index 1 — should skip the first tool_request.
        events = list(w.iter_events(start_index=1, timeout=0.5))
        assert [e["type"] for e in events] == ["tool_result", "final_response"]

    def test_iter_events_terminal_event_for_done_worker(self, tmp_dirs):
        """Fresh connection to a finished worker replays the terminal event."""
        chat = {"id": "test-id", "title": "test", "messages": []}
        config = {"model": "gpt-4o", "tool_confirmation": "none"}
        w = WebWorker(chat, config)
        w._put_event({"type": "final_response", "html": "<p>done</p>"})

        # Simulate a fresh SSE connection with no Last-Event-ID:
        # start_index defaults to event_count - 1, so only the final event
        # is replayed (not the whole history).
        start = max(0, w.event_count - 1)
        events = list(w.iter_events(start_index=start, timeout=0.5))
        assert len(events) == 1
        assert events[0]["type"] == "final_response"
        assert events[0]["html"] == "<p>done</p>"

    def test_events_completed_before_sse_subscription_replay(self, tmp_dirs):
        """A fast completed turn must not require a live SSE subscriber."""
        chat = {"id": "test-id", "title": "test", "messages": []}
        w = WebWorker(chat, {"model": "gpt-4o", "tool_confirmation": "none"})
        # No iter_events consumer exists while this is appended.
        w._put_event({"type": "final_response", "html": "<p>fast response</p>"})
        assert w.event_count == 1
        assert list(w.iter_events(timeout=0.5)) == [
            {"type": "final_response", "html": "<p>fast response</p>"}
        ]

    def test_producer_can_append_while_consumer_is_suspended_at_yield(self, tmp_dirs):
        """SSE backpressure must not retain the worker's event-log mutex."""
        chat = {"id": "test-id", "title": "test", "messages": []}
        w = WebWorker(chat, {"model": "gpt-4o", "tool_confirmation": "none"})
        w._put_event({"type": "tool_request", "name": "a"})
        stream = w.iter_events(timeout=1)
        assert next(stream)["type"] == "tool_request"

        appended = threading.Event()
        thread = threading.Thread(
            target=lambda: (w._put_event({"type": "final_response", "html": "ok"}), appended.set())
        )
        thread.start()
        assert appended.wait(0.5), "producer blocked while consumer was yielded"
        thread.join()
        assert next(stream)["type"] == "final_response"


# ────────────────────────────────────────────────────────────────────
# Flask route tests
# ────────────────────────────────────────────────────────────────────

class TestRoutes:
    def test_index_no_chats_creates_one(self, client):
        """Index with no chats should create a chat and redirect."""
        resp = client.get("/")
        assert resp.status_code == 302
        assert "/chat/" in resp.location

    def test_index_with_chats_redirects_to_first(self, tmp_dirs):
        """Index with existing chats redirects to the first (newest) chat."""
        from pengy.core.chat_manager import create_chat

        chat1 = create_chat()
        chat2 = create_chat()  # chat2 is newer, insert(0) so it's first

        with app.test_client() as c:
            resp = c.get("/")
            assert resp.status_code == 302
            # load_chats returns newest first, so chat2 should be first
            assert chat2["id"] in resp.location

    def test_new_chat_creates_and_redirects(self, client):
        resp = client.post("/chat/new")
        assert resp.status_code == 302
        assert "/chat/" in resp.location

    def test_chat_view_existing(self, client):
        from pengy.core.chat_manager import create_chat, save_chat

        chat = create_chat()
        chat["title"] = "Test Chat"
        save_chat(chat)

        resp = client.get(f"/chat/{chat['id']}")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "Test Chat" in html
        assert "🐧 Pengy" in html

    def test_chat_view_nonexistent(self, client):
        resp = client.get("/chat/nonexistent-id")
        assert resp.status_code == 302  # redirects to index

    def test_send_empty_message(self, client):
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        resp = client.post(
            f"/chat/{chat['id']}/send",
            data=json.dumps({"content": ""}),
            content_type="application/json",
        )
        assert resp.status_code == 400
        data = json.loads(resp.data)
        assert "Empty" in data["error"]

    def test_send_nonexistent_chat(self, client):
        resp = client.post(
            "/chat/nonexistent/send",
            data=json.dumps({"content": "hello"}),
            content_type="application/json",
        )
        assert resp.status_code == 404
        data = json.loads(resp.data)
        assert "not found" in data["error"].lower()

    def test_send_starts_worker(self, client):
        from pengy.core.chat_manager import create_chat
        from pengy.web.app import _workers_lock, _workers

        chat = create_chat()
        resp = client.post(
            f"/chat/{chat['id']}/send",
            data=json.dumps({"content": "hello world"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"

        # Worker may have been created and already cleaned up (no API key),
        # but at least the send returned OK and the title was set.
        assert data["title"] is not None
        assert len(data["title"]) > 0

    def test_send_updates_title(self, client):
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        assert chat["title"] == "New Chat"

        resp = client.post(
            f"/chat/{chat['id']}/send",
            data=json.dumps({"content": "This is a test message"}),
            content_type="application/json",
        )
        data = json.loads(resp.data)
        assert data["title"] == "This is a test message"

    def test_confirm_no_worker(self, client):
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        resp = client.post(
            f"/chat/{chat['id']}/confirm",
            data=json.dumps({"confirmed": True, "tool_call_id": "tc1"}),
            content_type="application/json",
        )
        assert resp.status_code == 404

    def test_sudo_no_worker(self, client):
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        resp = client.post(
            f"/chat/{chat['id']}/sudo",
            data=json.dumps({"password": "hunter2"}),
            content_type="application/json",
        )
        assert resp.status_code == 404

    def test_delete_chat(self, client):
        from pengy.core.chat_manager import create_chat, get_chat

        chat = create_chat()
        resp = client.post(f"/chat/{chat['id']}/delete")
        assert resp.status_code == 302
        # Chat should be gone
        assert get_chat(chat["id"]) is None

    def test_settings_get_renders(self, client):
        resp = client.get("/settings")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "Settings" in html
        assert "Base URL" in html

    def test_settings_post_saves(self, client):
        resp = client.post(
            "/settings",
            data={
                "base_url": "http://custom:1234/v1",
                "model": "custom-model",
                "tool_confirmation": "all",
                "tool_timeout": "120",
                "context_keep_turns": "5",
                "user_agent": "TestBot/1.0",
                "system_message": "Be helpful",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 200
        html = resp.data.decode()
        # Should show "saved" alert
        assert "Settings saved" in html

        # Verify config was actually saved
        from pengy.core.config import load_config

        cfg = load_config()
        assert cfg["base_url"] == "http://custom:1234/v1"
        assert cfg["model"] == "custom-model"
        assert cfg["tool_confirmation"] == "all"
        assert cfg["tool_timeout"] == 120
        assert cfg["context_keep_turns"] == 5
        assert cfg["user_agent"] == "TestBot/1.0"

    def test_settings_api_key_not_revealed(self, client):
        """API key field should be empty in rendered HTML even when set."""
        client.post(
            "/settings",
            data={
                "api_key": "sk-secret-key-123",
            },
        )
        resp = client.get("/settings")
        html = resp.data.decode()
        assert "sk-secret-key-123" not in html

    def test_stream_no_worker(self, client):
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        resp = client.get(f"/chat/{chat['id']}/stream")
        assert resp.status_code == 200
        # Should get an SSE error event
        data = resp.data.decode()
        assert "No active task" in data


# ────────────────────────────────────────────────────────────────────
# Template / HTML rendering tests
# ────────────────────────────────────────────────────────────────────

class TestTemplateRendering:
    def test_chat_template_renders(self, tmp_dirs):
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        chat["title"] = "TplTest"

        with app.test_client() as c:
            resp = c.get(f"/chat/{chat['id']}")
            assert resp.status_code == 200
            html = resp.data.decode()

    def test_chat_template_defines_wake_lock_helpers_before_processing_uses_them(self, tmp_dirs):
        """A missing helper here aborts doSend after the UI enters processing."""
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        with app.test_client() as c:
            html = c.get(f"/chat/{chat['id']}").data.decode()
        assert "let wakeLock = null;" in html
        assert "async function acquireWakeLock()" in html
        assert "function releaseWakeLock()" in html
        assert "function setProcessing(val)" in html
        assert html.index("async function acquireWakeLock()") < html.index("function setProcessing(val)")
        assert html.index("function releaseWakeLock()") < html.index("function setProcessing(val)")

    def test_user_bubble_has_no_template_whitespace(self, tmp_dirs):
        """.bubble-user is pre-wrap, so indentation around the text renders as
        a blank band and an indent above the message."""
        from pengy.core.chat_manager import create_chat, save_chat

        chat = create_chat()
        chat["messages"] = [{"role": "user", "content": "hello\nthere"}]
        save_chat(chat)
        with app.test_client() as c:
            html = c.get(f"/chat/{chat['id']}").data.decode()
        assert '<div class="bubble-user">hello\nthere</div>' in html

    def test_settings_template_renders(self, tmp_dirs):
        with app.test_client() as c:
            resp = c.get("/settings")
            assert resp.status_code == 200
            html = resp.data.decode()
            assert "Settings" in html

    def test_mobile_viewport_meta(self, tmp_dirs):
        """The viewport meta tag includes viewport-fit=cover for notched phones."""
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        with app.test_client() as c:
            resp = c.get(f"/chat/{chat['id']}")
            html = resp.data.decode()
            assert 'viewport-fit=cover' in html

    def test_ios_zoom_prevention(self, tmp_dirs):
        """Message input should have font-size: 16px to prevent iOS zoom on focus."""
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        with app.test_client() as c:
            resp = c.get(f"/chat/{chat['id']}")
            html = resp.data.decode()
            assert "font-size: 16px" in html

    def test_safe_area_padding(self, tmp_dirs):
        """Input area should use safe-area-inset-bottom for notched phones."""
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        with app.test_client() as c:
            resp = c.get(f"/chat/{chat['id']}")
            html = resp.data.decode()
            assert "env(safe-area-inset-bottom" in html

    def test_tap_target_size(self, tmp_dirs):
        """Chat list items should have min-height 44px for touch accessibility."""
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        with app.test_client() as c:
            resp = c.get(f"/chat/{chat['id']}")
            html = resp.data.decode()
            assert "min-height: 44px" in html

    def test_offcanvas_before_app_shell(self, tmp_dirs):
        """The offcanvas must be a direct child of body, NOT nested in app-shell."""
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        with app.test_client() as c:
            resp = c.get(f"/chat/{chat['id']}")
            html = resp.data.decode()

            offcanvas_pos = html.find('class="offcanvas offcanvas-start"')
            app_shell_pos = html.find('class="app-shell"')
            assert offcanvas_pos < app_shell_pos, (
                f"Offcanvas at {offcanvas_pos} should come BEFORE "
                f"app-shell at {app_shell_pos}"
            )

    def test_chat_links_no_data_bs_dismiss(self, tmp_dirs):
        """Chat list <a> tags must NOT have data-bs-dismiss (it blocks navigation).
        Dismissal is handled by a separate JS delegated click handler instead."""
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        with app.test_client() as c:
            resp = c.get(f"/chat/{chat['id']}")
            html = resp.data.decode()

            import re
            # Find all chat-list-item <a> tags
            links = re.findall(r'<a[^>]*chat-list-item[^>]*>', html)
            for link in links:
                assert 'data-bs-dismiss' not in link, (
                    f"chat-list-item link must not have data-bs-dismiss: {link[:100]}"
                )

    def test_offcanvas_dismiss_handler_present(self, tmp_dirs):
        """The JS handler for dismissing offcanvas on chat clicks must be present."""
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        with app.test_client() as c:
            resp = c.get(f"/chat/{chat['id']}")
            html = resp.data.decode()
            assert "bootstrap.Offcanvas.getInstance(offcanvas)" in html

    def test_settings_has_chat_sidebar(self, tmp_dirs):
        """Settings page should render the chat list sidebar."""
        from pengy.core.chat_manager import create_chat, save_chat

        chat = create_chat()
        chat["title"] = "SidebarTest"
        save_chat(chat)

        with app.test_client() as c:
            resp = c.get("/settings")
            html = resp.data.decode()
            assert "SidebarTest" in html
            assert "chat-list-item" in html


# ────────────────────────────────────────────────────────────────────
# SSE stream format tests
# ────────────────────────────────────────────────────────────────────

class TestSSEStream:
    def test_no_worker_yields_error(self, client):
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        resp = client.get(f"/chat/{chat['id']}/stream")
        # SSE data lines start with "data: "
        lines = resp.data.decode().strip().split("\n")
        data_line = [l for l in lines if l.startswith("data: ")]
        assert len(data_line) >= 1
        payload = json.loads(data_line[0][6:])  # strip "data: " prefix
        assert payload["type"] == "error"
        assert "No active task" in payload["message"]

    def test_stream_content_type(self, client):
        from pengy.core.chat_manager import create_chat

        chat = create_chat()
        resp = client.get(f"/chat/{chat['id']}/stream")
        assert "text/event-stream" in resp.content_type
    def test_stream_events_have_ids_and_last_event_id_resumes(self, client, tmp_dirs):
        """SSE events carry monotonic IDs; Last-Event-ID reconnects resume after them."""
        from pengy.core.chat_manager import create_chat
        from pengy.web.app import _workers_lock, _workers, WebWorker

        chat = create_chat()
        worker = WebWorker(chat, {"model": "gpt-4o", "tool_confirmation": "none"})
        worker._put_event({"type": "tool_request", "name": "read_file"})
        worker._put_event({"type": "tool_result", "name": "read_file", "content": "ok"})
        worker._put_event({"type": "final_response", "html": "<p>hi</p>"})
        with _workers_lock:
            _workers[chat["id"]] = worker

        try:
            # First connection with no Last-Event-ID to a done worker only
            # replays the terminal event, so the chat page doesn't duplicate
            # the already-rendered history.
            resp = client.get(f"/chat/{chat['id']}/stream")
            body = resp.data.decode()
            ids = [int(line.split(": ")[1]) for line in body.splitlines() if line.startswith("id: ")]
            assert ids == [2]
            data_lines = [line for line in body.splitlines() if line.startswith("data: ")]
            assert len(data_lines) == 1

            # Worker is done, so the first stream's finally removed it.
            # Put it back with the same log to test Last-Event-ID resume.
            with _workers_lock:
                _workers[chat["id"]] = worker

            # Reconnect as if the browser had only received the first event.
            resp2 = client.get(
                f"/chat/{chat['id']}/stream",
                headers={"Last-Event-ID": "0"},
            )
            body2 = resp2.data.decode()
            resumed_ids = [int(line.split(": ")[1]) for line in body2.splitlines() if line.startswith("id: ")]
            assert resumed_ids == [1, 2]
            resumed_data = [line for line in body2.splitlines() if line.startswith("data: ")]
            assert len(resumed_data) == 2
        finally:
            with _workers_lock:
                _workers.pop(chat["id"], None)


class TestRequestOriginGuard:
    """Pengy Web has no auth, so it must reject cross-origin and rebound-DNS
    requests. A loopback bind does not help: both attacks are issued by the
    user's own browser, which can reach 127.0.0.1 fine."""

    @pytest.fixture
    def loopback(self):
        """Default posture: bound to 127.0.0.1."""
        from pengy.web import app as app_mod

        original = app_mod._bound_host
        app_mod.set_bound_host("127.0.0.1")
        yield
        app_mod.set_bound_host(original)

    @pytest.fixture
    def exposed(self):
        """Operator explicitly bound all interfaces, e.g. behind nginx."""
        from pengy.web import app as app_mod

        original = app_mod._bound_host
        app_mod.set_bound_host("0.0.0.0")
        yield
        app_mod.set_bound_host(original)

    # ── DNS rebinding ────────────────────────────────────────────────

    def test_rebound_host_rejected(self, client, loopback):
        resp = client.get("/", headers={"Host": "evil.example"})
        assert resp.status_code == 403

    @pytest.mark.parametrize("host", ["localhost", "127.0.0.1:5000", "[::1]:5000"])
    def test_loopback_hosts_allowed(self, client, loopback, host):
        assert client.get("/", headers={"Host": host}).status_code != 403

    def test_host_check_skipped_when_explicitly_exposed(self, client, exposed):
        """Behind a proxy, Host is an arbitrary domain and must not 403."""
        assert client.get("/", headers={"Host": "pengy.example"}).status_code != 403

    # ── CSRF ─────────────────────────────────────────────────────────

    def test_cross_origin_post_rejected(self, client, loopback):
        resp = client.post(
            "/settings",
            data={"model": "x"},
            headers={"Origin": "http://evil.example"},
        )
        assert resp.status_code == 403

    def test_same_origin_post_allowed(self, client, loopback):
        resp = client.post(
            "/settings",
            data={"model": "x"},
            headers={"Origin": "http://localhost"},
        )
        assert resp.status_code != 403

    def test_post_without_origin_allowed(self, client, loopback):
        """Non-browser clients (curl) send no Origin and stay usable."""
        assert client.post("/settings", data={"model": "x"}).status_code != 403

    def test_cross_origin_post_rejected_behind_proxy(self, client, exposed):
        """Origin is compared to Host, so CSRF is still blocked via a proxy."""
        resp = client.post(
            "/settings",
            data={"model": "x"},
            headers={"Host": "pengy.example", "Origin": "http://evil.example"},
        )
        assert resp.status_code == 403

    def test_same_origin_post_allowed_behind_proxy(self, client, exposed):
        resp = client.post(
            "/settings",
            data={"model": "x"},
            headers={"Host": "pengy.example", "Origin": "https://pengy.example"},
        )
        assert resp.status_code != 403

    # ── Reverse proxy on a loopback bind (--trusted-host) ────────────

    @pytest.fixture
    def proxied(self):
        """VM + nginx + letsencrypt: pengy on loopback, proxy in front."""
        from pengy.web import app as app_mod

        host, trusted = app_mod._bound_host, app_mod._trusted_hosts
        app_mod.set_bound_host("127.0.0.1")
        app_mod.set_trusted_hosts(["pengy.example"])
        yield
        app_mod.set_bound_host(host)
        app_mod._trusted_hosts = trusted

    def test_proxy_forwarding_public_host(self, client, proxied):
        """nginx with 'proxy_set_header Host $host'."""
        assert client.get("/", headers={"Host": "pengy.example"}).status_code != 403
        resp = client.post(
            "/settings",
            data={"model": "x"},
            headers={"Host": "pengy.example", "Origin": "https://pengy.example"},
        )
        assert resp.status_code != 403

    def test_proxy_forwarding_upstream_host(self, client, proxied):
        """nginx default, where Host is $proxy_host and only Origin is public."""
        resp = client.post(
            "/settings",
            data={"model": "x"},
            headers={"Host": "127.0.0.1:5000", "Origin": "https://pengy.example"},
        )
        assert resp.status_code != 403

    def test_untrusted_host_still_rejected_when_proxied(self, client, proxied):
        assert client.get("/", headers={"Host": "evil.example"}).status_code == 403

    def test_untrusted_origin_still_rejected_when_proxied(self, client, proxied):
        resp = client.post(
            "/settings",
            data={"model": "x"},
            headers={"Host": "pengy.example", "Origin": "http://evil.example"},
        )
        assert resp.status_code == 403

    # ── Authority parsing ────────────────────────────────────────────

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("localhost:5000", "localhost"),
            ("127.0.0.1", "127.0.0.1"),
            ("[::1]:5000", "[::1]"),
            ("::1", "::1"),          # bare IPv6: no port to strip
            ("EVIL.example", "evil.example"),
        ],
    )
    def test_host_only(self, value, expected):
        from pengy.web.app import _host_only

        assert _host_only(value) == expected


# ────────────────────────────────────────────────────────────────────
# Incremental persistence — tool calls must reach disk before the turn ends
# ────────────────────────────────────────────────────────────────────

class _FakeLLM:
    """Stands in for LLMClient; replays a scripted event list, then raises."""

    def __init__(self, events, explode=None, **kwargs):
        self._events = events
        self._explode = explode

    def chat(self, messages, **kwargs):
        for event in self._events:
            yield event
        if self._explode:
            raise self._explode


def _script(*events):
    """Build a WebWorker-compatible LLMClient factory over *events*."""
    def factory(**kwargs):
        return _FakeLLM(events, explode=kwargs.pop("_explode", None))
    return factory


_TOOL_CALL_EVENTS = [
    {
        "type": "assistant_tool_calls",
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "/etc/hostname"}'},
            }],
        },
    },
    {
        "type": "tool_request",
        "name": "read_file",
        "args": {"path": "/etc/hostname"},
        "tool_call_id": "call-1",
    },
    {
        "type": "tool_result",
        "tool_call_id": "call-1",
        "name": "read_file",
        "args": {"path": "/etc/hostname"},
        "content": "pengy-box",
        "declined": False,
    },
]


class TestIncrementalPersistence:
    """A run that dies mid-turn must not take its tool calls with it."""

    def _run_worker(self, monkeypatch, events, explode=None):
        from pengy.core.chat_manager import create_chat, get_chat
        from pengy.web import app as app_mod

        chat = create_chat()
        chat["messages"].append({"role": "user", "content": "read the hostname"})
        app_mod.save_chat(chat)

        class _LLM(_FakeLLM):
            def __init__(self, **kwargs):
                super().__init__(events, explode=explode)

        monkeypatch.setattr(app_mod, "LLMClient", _LLM)
        config = {"model": "gpt-4o", "tool_confirmation": "all"}
        worker = WebWorker(chat, config)
        worker._run()
        return get_chat(chat["id"])

    def test_tool_messages_persist_when_run_explodes(self, tmp_dirs, monkeypatch):
        saved = self._run_worker(
            monkeypatch, _TOOL_CALL_EVENTS, explode=RuntimeError("connection reset")
        )
        roles = [m["role"] for m in saved["messages"]]
        assert roles == ["user", "assistant", "tool"], (
            f"tool call lost on crash; got {roles}"
        )
        assert saved["messages"][2]["content"] == "pengy-box"

    def test_dangling_tool_call_repaired_on_crash(self, tmp_dirs, monkeypatch):
        # Died between the assistant tool_calls message and the tool result.
        saved = self._run_worker(
            monkeypatch, _TOOL_CALL_EVENTS[:2], explode=RuntimeError("killed")
        )
        roles = [m["role"] for m in saved["messages"]]
        assert roles == ["user", "assistant", "tool"], (
            f"dangling tool_calls not repaired; got {roles}"
        )
        # Synthesized placeholder, so the next request does not 400.
        assert saved["messages"][2]["tool_call_id"] == "call-1"

    def test_question_answer_is_persisted(self, tmp_dirs, monkeypatch):
        events = [
            _TOOL_CALL_EVENTS[0],
            {
                "type": "question_result",
                "tool_call_id": "call-1",
                "name": "ask_user_question",
                "content": "**Approach**: Rebase",
            },
            {"type": "final_response", "content": "ok", "message": None, "usage": {}},
        ]
        saved = self._run_worker(monkeypatch, events)
        tool_msgs = [m for m in saved["messages"] if m["role"] == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0]["content"] == "**Approach**: Rebase"

    def test_rename_during_run_is_not_clobbered(self, tmp_dirs, monkeypatch):
        """A rename landing mid-run survives the worker's next save."""
        from pengy.core.chat_manager import create_chat, get_chat, save_chat

        from pengy.web import app as app_mod

        chat = create_chat()
        chat["title"] = "Original"
        chat["messages"].append({"role": "user", "content": "hi"})
        save_chat(chat)

        def events():
            yield _TOOL_CALL_EVENTS[0]
            # Simulate POST /rename arriving now, on its own copy of the chat.
            other = get_chat(chat["id"])
            other["title"] = "Renamed by user"
            save_chat(other)
            yield _TOOL_CALL_EVENTS[2]
            yield {"type": "final_response", "content": "done", "message": None, "usage": {}}

        class _LLM(_FakeLLM):
            def __init__(self, **kwargs):
                super().__init__(events())

        monkeypatch.setattr(app_mod, "LLMClient", _LLM)
        worker = WebWorker(chat, {"model": "gpt-4o", "tool_confirmation": "all"})
        worker._run()

        saved = get_chat(chat["id"])
        assert saved["title"] == "Renamed by user"
        assert [m["role"] for m in saved["messages"]] == [
            "user", "assistant", "tool", "assistant",
        ]


class TestMidTurnAssistantText:
    """Narration attached to a tool_calls message must stream, not wait for reload."""

    def _run(self, monkeypatch, message):
        from pengy.core.chat_manager import create_chat
        from pengy.web import app as app_mod

        chat = create_chat()
        chat["messages"].append({"role": "user", "content": "go"})
        app_mod.save_chat(chat)

        events = [
            {"type": "assistant_tool_calls", "message": message},
            _TOOL_CALL_EVENTS[2],
            {"type": "final_response", "content": "done", "message": None, "usage": {}},
        ]

        class _LLM(_FakeLLM):
            def __init__(self, **kwargs):
                super().__init__(events)

        monkeypatch.setattr(app_mod, "LLMClient", _LLM)
        worker = WebWorker(chat, {"model": "gpt-4o", "tool_confirmation": "all"})
        worker._run()
        return worker._events

    def test_preamble_streams_as_its_own_event(self, tmp_dirs, monkeypatch):
        message = {**_TOOL_CALL_EVENTS[0]["message"], "content": "Let me **check** that."}
        events = self._run(monkeypatch, message)
        msgs = [e for e in events if e["type"] == "assistant_message"]
        assert len(msgs) == 1, f"mid-turn narration not streamed; got {events}"
        assert "<strong>check</strong>" in msgs[0]["html"]
        # …and it arrives before the tool result it precedes.
        assert events.index(msgs[0]) < next(
            i for i, e in enumerate(events) if e["type"] == "tool_result"
        )

    def test_no_event_when_there_is_no_preamble(self, tmp_dirs, monkeypatch):
        events = self._run(monkeypatch, _TOOL_CALL_EVENTS[0]["message"])
        assert not [e for e in events if e["type"] == "assistant_message"]


class TestLiveTokenUpdates:
    """Intermediate events preview the cumulative total so the badge ticks mid-turn."""

    def _run(self, monkeypatch, turn_usage):
        from pengy.core.chat_manager import create_chat, get_chat
        from pengy.web import app as app_mod

        chat = create_chat()
        chat["messages"].append({"role": "user", "content": "go"})
        # A prior turn's total the preview must build on, not overwrite.
        chat["usage"] = {"prompt_tokens": 1000, "completion_tokens": 500,
                         "total_tokens": 1500}
        app_mod.save_chat(chat)

        events = [
            {"type": "assistant_tool_calls", "message": _TOOL_CALL_EVENTS[0]["message"]},
            {**_TOOL_CALL_EVENTS[1], "usage": turn_usage},
            _TOOL_CALL_EVENTS[2],
            {"type": "final_response", "content": "done", "message": None,
             "usage": turn_usage},
        ]

        class _LLM(_FakeLLM):
            def __init__(self, **kwargs):
                super().__init__(events)

        monkeypatch.setattr(app_mod, "LLMClient", _LLM)
        worker = WebWorker(chat, {"model": "gpt-4o", "tool_confirmation": "all"})
        worker._run()
        return worker._events, get_chat(chat["id"])

    def test_tool_request_previews_cumulative_usage(self, tmp_dirs, monkeypatch):
        events, saved = self._run(
            monkeypatch,
            {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        )
        req = next(e for e in events if e["type"] == "tool_request")
        assert req["cumulative_usage"] == {
            "prompt_tokens": 1010, "completion_tokens": 505, "total_tokens": 1515,
        }
        # The persisted total is written once, by add_usage on the final response
        # -- the mid-turn preview must not double it.
        assert saved["usage"]["total_tokens"] == 1515

    def test_final_response_agrees_with_the_preview(self, tmp_dirs, monkeypatch):
        events, _ = self._run(
            monkeypatch,
            {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        )
        req = next(e for e in events if e["type"] == "tool_request")
        final = next(e for e in events if e["type"] == "final_response")
        assert final["cumulative_usage"] == req["cumulative_usage"]


class TestAskUserQuestionFlow:
    """The web UI must surface question_request and route answers back."""

    def _worker_for_question(self, monkeypatch):
        from pengy.core.chat_manager import create_chat
        from pengy.web import app as app_mod

        chat = create_chat()
        chat["messages"].append({"role": "user", "content": "which way?"})
        app_mod.save_chat(chat)

        questions = [{
            "header": "Approach",
            "question": "Rebase or merge?",
            "options": [
                {"label": "Rebase", "description": "linear history"},
                {"label": "Merge", "description": "keeps both parents"},
            ],
        }]
        sent = []

        class _LLM:
            def __init__(self, **kwargs):
                pass

            def chat(self, messages, **kwargs):
                yield {
                    "type": "assistant_tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "call-q",
                            "type": "function",
                            "function": {"name": "ask_user_question",
                                         "arguments": json.dumps({"questions": questions})},
                        }],
                    },
                }
                reply = yield {
                    "type": "question_request",
                    "name": "ask_user_question",
                    "args": {"questions": questions},
                    "tool_call_id": "call-q",
                    "questions": questions,
                }
                sent.append(reply)
                if reply and reply.get("answered"):
                    yield {
                        "type": "question_result",
                        "tool_call_id": "call-q",
                        "name": "ask_user_question",
                        "content": f"**Approach**: {reply['answers'][0]}",
                    }
                yield {"type": "final_response", "content": "ok",
                       "message": None, "usage": {}}

        monkeypatch.setattr(app_mod, "LLMClient", _LLM)
        worker = WebWorker(chat, {"model": "gpt-4o", "tool_confirmation": "all"})
        return chat, worker, sent

    def test_question_request_is_streamed_with_args(self, tmp_dirs, monkeypatch):
        chat, worker, _ = self._worker_for_question(monkeypatch)
        worker.start()
        deadline = time.time() + 5
        while time.time() < deadline and not worker._events:
            time.sleep(0.01)
        ev = worker._events[0]
        assert ev["type"] == "question_request"
        # The browser renders a tool card from name/args, like any other tool.
        assert ev["name"] == "ask_user_question"
        assert ev["args"]["questions"][0]["header"] == "Approach"
        assert ev["safe_id"] == _safe_id("call-q")
        worker.send_answers(True, "call-q", ["Rebase"])
        worker._thread.join(timeout=5)

    def test_answers_resume_the_generator_and_persist(self, tmp_dirs, monkeypatch):
        from pengy.core.chat_manager import get_chat

        chat, worker, sent = self._worker_for_question(monkeypatch)
        worker.start()
        deadline = time.time() + 5
        while time.time() < deadline and not worker._events:
            time.sleep(0.01)
        worker.send_answers(True, "call-q", ["Rebase"])
        worker._thread.join(timeout=5)

        assert sent == [{"answered": True, "tool_call_id": "call-q",
                         "answers": ["Rebase"]}]
        saved = get_chat(chat["id"])
        tool_msgs = [m for m in saved["messages"] if m["role"] == "tool"]
        assert tool_msgs and tool_msgs[0]["content"] == "**Approach**: Rebase"

    def test_cancelled_question_does_not_answer(self, tmp_dirs, monkeypatch):
        chat, worker, sent = self._worker_for_question(monkeypatch)
        worker.start()
        deadline = time.time() + 5
        while time.time() < deadline and not worker._events:
            time.sleep(0.01)
        worker.send_answers(False, "call-q", [])
        worker._thread.join(timeout=5)
        assert sent == [None]

    def test_answer_route_forwards_to_worker(self, tmp_dirs, monkeypatch, client):
        from pengy.web.app import _workers, _workers_lock

        class _Recorder:
            def __init__(self):
                self.calls = []

            def send_answers(self, answered, tool_call_id, answers):
                self.calls.append((answered, tool_call_id, answers))

        rec = _Recorder()
        with _workers_lock:
            _workers["cid"] = rec
        try:
            resp = client.post(
                "/chat/cid/answer",
                json={"answered": True, "tool_call_id": "call-q", "answers": ["Rebase"]},
            )
            assert resp.status_code == 200
            assert rec.calls == [(True, "call-q", ["Rebase"])]

            # An "answered" payload with nothing in it is a cancel, not an answer.
            client.post("/chat/cid/answer",
                        json={"answered": True, "tool_call_id": "call-q", "answers": []})
            assert rec.calls[-1] == (False, "call-q", [])
        finally:
            with _workers_lock:
                _workers.pop("cid", None)

    def test_answer_route_without_worker(self, tmp_dirs, client):
        resp = client.post("/chat/nope/answer",
                           json={"answered": True, "tool_call_id": "x", "answers": ["y"]})
        assert resp.status_code == 404


class TestQuestionTemplateWiring:
    """The SSE events are useless if chat.html ignores them."""

    def _chat_html(self):
        from pathlib import Path
        import pengy.web.app as app_mod
        return (Path(app_mod.__file__).parent / "templates" / "chat.html").read_text()

    def test_handles_question_and_assistant_events(self):
        html = self._chat_html()
        assert "case 'question_request'" in html
        assert "case 'assistant_message'" in html

    def test_question_modal_posts_answers(self):
        html = self._chat_html()
        assert 'id="questionModal"' in html
        assert "function submitAnswers" in html
        assert "/answer" in html


# ────────────────────────────────────────────────────────────────────
# pytest marker
# ────────────────────────────────────────────────────────────────────
pytestmark = pytest.mark.web


def test_web_worker_forwards_live_summary_and_yielded_launch_notices(tmp_dirs, monkeypatch):
    from pengy.core.chat_manager import create_chat
    from pengy.web import app as module
    chat = create_chat()
    class Fake:
        def __init__(self, **kwargs): pass
        def chat(self, messages, **kwargs):
            kwargs["event_sink"]({"type": "request_started", "stage": "summary", "attempt": 1})
            yield {"type": "retrying", "reason": "timeout", "attempt": 1,
                   "max_attempts": 3, "delay_secs": 0.9, "status_code": 0}
            yield {"type": "request_started", "stage": "turn", "attempt": 1}
            yield {"type": "final_response", "content": "done", "usage": {}}
    monkeypatch.setattr(module, "LLMClient", Fake)
    worker = WebWorker(chat, {"model": "stub-model"})
    worker._run()
    notices = [e for e in worker._events if e["type"] in ("request_started", "retrying")]
    assert [e["type"] for e in notices] == ["request_started", "retrying", "request_started"]
    assert notices[-1]["stage"] == "turn"
    assert not any(m.get("content") == "request_started" for m in worker._chat["messages"])


# ────────────────────────────────────────────────────────────────────
# Live streaming — delta / reasoning_delta / stream_reset over SSE
# ────────────────────────────────────────────────────────────────────

class TestWebStreaming:
    """WebWorker turns llm_client's delta events into self-contained SSE ones.

    A ``delta`` event carries the whole in-progress tail plus the settled-block
    HTML whenever it changed (never the half-typed block), so a reconnecting
    browser rebuilds the bubble from whichever event it lands on.
    """

    def _run(self, monkeypatch, events):
        from pengy.core.chat_manager import create_chat
        from pengy.web import app as app_mod

        chat = create_chat()
        chat["messages"].append({"role": "user", "content": "go"})
        app_mod.save_chat(chat)

        class _LLM(_FakeLLM):
            def __init__(self, **kwargs):
                super().__init__(events)

        monkeypatch.setattr(app_mod, "LLMClient", _LLM)
        worker = WebWorker(chat, {"model": "gpt-4o", "tool_confirmation": "all"})
        worker._run()
        return worker._events

    def test_delta_carries_settled_html_and_plain_tail(self, tmp_dirs, monkeypatch):
        events = self._run(monkeypatch, [
            {"type": "reasoning_delta", "text": "thinking about it"},
            {"type": "delta", "text": "First paragraph.\n\nSec"},
            {"type": "delta", "text": "ond **bo"},
            {"type": "delta", "text": "ld**."},
            {"type": "delta", "text": "\n\n"},
            {"type": "final_response", "content": "First paragraph.\n\nSecond **bold**.\n\n",
             "message": {"role": "assistant", "content": "First paragraph.\n\nSecond **bold**.\n\n"},
             "usage": {}},
        ])
        assert events[0] == {"type": "reasoning_delta", "text": "thinking about it"}
        first, second, third, fourth = [e for e in events if e["type"] == "delta"]
        # First delta settles paragraph one: its render, plus the growing tail.
        assert "<p>First paragraph.</p>" in first["html"]
        assert first["tail"] == "Sec"
        # Nothing settled since -- tail only, and the half-typed bold is literal.
        assert "html" not in second and second["tail"] == "Second **bo"
        assert "html" not in third and third["tail"] == "Second **bold**."
        # The blank line settles paragraph two with the bold formatted.
        assert "<strong>bold</strong>" in fourth["html"]
        assert fourth["tail"] == ""

    def test_stream_reset_forwards_and_restarts_state(self, tmp_dirs, monkeypatch):
        events = self._run(monkeypatch, [
            {"type": "delta", "text": "partial text"},
            {"type": "stream_reset", "reason": "interrupted",
             "message": "dropped mid-reply — retrying once."},
            {"type": "delta", "text": "fresh answer"},
            {"type": "final_response", "content": "fresh answer",
             "message": {"role": "assistant", "content": "fresh answer"}, "usage": {}},
        ])
        resets = [e for e in events if e["type"] == "stream_reset"]
        assert resets == [{"type": "stream_reset",
                           "message": "dropped mid-reply — retrying once."}]
        deltas = [e for e in events if e["type"] == "delta"]
        assert deltas[0]["tail"] == "partial text"
        # After the reset the settled-block state starts from zero again.
        assert deltas[1] == {"type": "delta", "tail": "fresh answer"}

    def test_template_has_live_stream_handlers(self):
        from pathlib import Path
        tpl = (Path(__file__).resolve().parent.parent / "pengy" / "web" / "templates"
               / "chat.html").read_text(encoding="utf-8")
        for needle in ("case 'delta'", "case 'reasoning_delta'", "case 'stream_reset'",
                       "ensureLiveStream", "clearLiveStream", "live-reasoning"):
            assert needle in tpl, needle

    def test_final_response_html_carries_collapsed_reasoning_card(self, tmp_dirs, monkeypatch):
        events = self._run(monkeypatch, [
            {"type": "reasoning_delta", "text": "thinking..."},
            {"type": "delta", "text": "The answer is 4."},
            {"type": "final_response", "content": "The answer is 4.",
             "message": {"role": "assistant", "content": "The answer is 4.",
                         "reasoning_content": "Let me think:\n2 + 2 = 4."},
             "usage": {}},
        ])
        final = next(e for e in events if e["type"] == "final_response")
        html = final["html"]
        assert 'class="reasoning-card mb-1"' in html
        assert 'data-bs-target="#reasoning-' in html      # expandable like tool cards
        assert 'class="collapse"' in html                 # collapsed by default
        assert '<pre class="reasoning-output">Let me think:' in html
        assert html.index("reasoning-card") < html.index("The answer is 4.")

    def test_page_reload_renders_reasoning_card(self):
        from pengy.web import app as app_mod

        turns = app_mod._group_messages([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "**done**",
             "reasoning_content": "first line\nsecond <script>"},
        ])
        html = turns[-1]["html"]
        assert 'class="reasoning-card mb-1"' in html
        assert 'class="collapse"' in html
        assert "&lt;script&gt;" in html        # reasoning text is escaped, never raw HTML
        assert "<strong>done</strong>" in html

    def test_no_reasoning_card_without_reasoning(self):
        from pengy.web import app as app_mod

        turns = app_mod._group_messages([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "plain answer"},
        ])
        assert "reasoning-card" not in turns[-1]["html"]
