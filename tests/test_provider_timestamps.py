"""Provider-view timestamp tests — design doc §6 (~/Personal/Research/pengy/reference/2026-12-07-pengy-timestamps.md).

The cache invariant: a stamp rendered from a stored ``ts`` is a pure function
of stored immutable data, so the provider view is byte-stable and the stamped
prefix stays cached (invariant I2). These tests pin that invariant, the role
gating (tools, optionally user; never assistant/system), the guardrails (no
double-stamp, no backfill, no mutation, non-string content left alone), and
the end-to-end record path: a real turn against the stub server must stamp
tool messages at creation, carry the same ``ts`` on the yielded event, and
render the stamp into the next request.
"""
from __future__ import annotations

import copy
import json
import re

import pytest

from pengy.core.chat_manager import clean_dangling_tool_calls, now_ts
from pengy.core.llm_client import LLMClient, _provider_view, _render_stamp

from tests.test_llm_loop import StubLLMServer, completion, tool_call, collect_auto

STAMPED = "2026-12-06T16:22:05"
STAMP_TEXT = "[2026-12-06 16:22:05] "
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")


@pytest.fixture
def stub():
    server = StubLLMServer()
    yield server
    server.close()


@pytest.fixture
def client(stub):
    return LLMClient(base_url=stub.base_url, api_key="test-key", model="stub-model")


def _history():
    """One message of every role, every one carrying a ts (system included —
    the system message must never be stamped even when it has one)."""
    return [
        {"role": "system", "content": "you are pengy", "ts": STAMPED},
        {"role": "user", "content": "hello", "ts": STAMPED},
        {"role": "assistant", "content": "let me look", "ts": STAMPED},
        {"role": "tool", "tool_call_id": "tc1", "content": "file body here", "ts": STAMPED},
    ]


# ── Format ────────────────────────────────────────────────────────────────────

def test_now_ts_format():
    ts = now_ts()
    assert TS_RE.match(ts), ts
    assert len(ts) == 19


def test_render_stamp_format_pin():
    # One golden string, so a locale or format change cannot silently alter
    # the bytes that ride every request (design doc §6 "format pin").
    assert _render_stamp(STAMPED) == STAMP_TEXT


# ── Role gating ───────────────────────────────────────────────────────────────

def test_tools_flag_renders_tool_stamp_only():
    view = _provider_view(_history(), "local", timestamps="tools")
    assert view[3]["content"] == STAMP_TEXT + "file body here"
    # user / assistant / system untouched even though they carry ts
    assert view[0]["content"] == "you are pengy"
    assert view[1]["content"] == "hello"
    assert view[2]["content"] == "let me look"
    # the metadata key never reaches the wire — strict engines 400 on it
    assert all("ts" not in m for m in view)


def test_tools_plus_user_stamps_user_too():
    view = _provider_view(_history(), "local", timestamps="tools+user")
    assert view[1]["content"] == STAMP_TEXT + "hello"
    assert view[3]["content"] == STAMP_TEXT + "file body here"
    assert view[2]["content"] == "let me look"  # assistant: never
    assert view[0]["content"] == "you are pengy"  # system: never (I1)


def test_off_is_the_historical_behaviour():
    view = _provider_view(_history(), "local")  # API default: off
    assert all("ts" not in m for m in view)
    assert view[1]["content"] == "hello"
    assert view[3]["content"] == "file body here"


def test_system_message_never_carries_a_stamp():
    # Guards I1 against a future "helpful" addition: whatever the flag says,
    # the system message (the cached prefix) never gains a clock.
    history = [{"role": "system", "content": "you are pengy", "ts": STAMPED}]
    view = _provider_view(history, "local", timestamps="tools+user")
    assert view[0]["content"] == "you are pengy"


def test_multimodal_content_is_left_alone():
    # A user message with image parts is not stringified and not crashed on;
    # tool content is always a string, so this only guards the user path.
    parts = [{"type": "text", "text": "look"},
             {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]
    history = [{"role": "user", "content": parts, "ts": STAMPED}]
    view = _provider_view(history, "local", timestamps="tools+user")
    assert view[0]["content"] == parts


# ── Guardrails ────────────────────────────────────────────────────────────────

def test_already_stamped_content_is_not_stamped_twice():
    history = [
        {"role": "tool", "tool_call_id": "tc1",
         "content": STAMP_TEXT + "file body here", "ts": STAMPED},
    ]
    view = _provider_view(history, "local", timestamps="tools")
    assert view[0]["content"] == STAMP_TEXT + "file body here"


def test_missing_ts_renders_unchanged():
    # Older chats upgrade silently: no ts, no stamp, nothing invented.
    history = [
        {"role": "tool", "tool_call_id": "tc1", "content": "older chat, no ts"},
        {"role": "user", "content": "hello"},
    ]
    view = _provider_view(history, "local", timestamps="tools+user")
    assert view[0]["content"] == "older chat, no ts"
    assert view[1]["content"] == "hello"


def test_synthetic_repair_message_is_not_stamped():
    # clean_dangling_tool_calls synthesizes repair messages *per request*.
    # A request-build-time ts there would put a per-request-variable value
    # in the prefix — I2 violated, cache poisoned. They stay unstamped.
    history = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "tc1", "type": "function",
             "function": {"name": "read_file", "arguments": "{\"path\": \"/tmp/x\"}"}}]},
    ]
    cleaned = clean_dangling_tool_calls(history)
    view = _provider_view(cleaned, "local", timestamps="tools")
    synth = [m for m in view if m["role"] == "tool"]
    assert len(synth) == 1
    assert synth[0]["content"] == "Tool execution was cancelled by user."


# ── The cache invariant itself ────────────────────────────────────────────────

def test_provider_view_is_byte_stable():
    # The important one (design doc §6): building the view twice from the
    # same history must produce identical JSON. This catches the re-render
    # bug — a stamp derived from "now" instead of the stored ts — that no
    # other test would, and that would turn a 97% cache hit into 0%.
    history = _history()
    a = json.dumps(_provider_view(history, "local", timestamps="tools"), sort_keys=True)
    b = json.dumps(_provider_view(history, "local", timestamps="tools"), sort_keys=True)
    assert a == b


def test_provider_view_does_not_mutate_history():
    history = _history()
    before = copy.deepcopy(history)
    _provider_view(history, "local", timestamps="tools+user")
    assert history == before, "the transcript is the user's data; only the view changes"


# ── End to end: a real turn records ts and the provider sees the stamp ────────

def test_turn_records_ts_and_provider_sees_stamps(stub, client, tmp_path):
    f = tmp_path / "note.txt"
    f.write_text("file body here")
    stub.queue(
        completion(tool_calls=[tool_call("tc1", "read_file", {"path": str(f)})]),
        completion(content="summary"),
    )
    events = collect_auto(client.chat(
        [{"role": "user", "content": "read it"}],
        tool_confirmation="all",
        timestamps_in_provider_view="tools"))

    result = next(e for e in events if e["type"] == "tool_result")
    # The event carries the creation-time ts in the stored format, so a
    # frontend persisting it records exactly what the model will see.
    assert TS_RE.match(result.get("ts", "")), result.get("ts")

    # The next request renders the stamp from that same ts.
    msgs = stub.requests[1]["body"]["messages"]
    tool_msg = msgs[-1]
    assert tool_msg["role"] == "tool"
    assert "ts" not in tool_msg, "metadata stripped; only the rendered text travels"
    # Full pin: the stamp equals the event ts rendered, character for character.
    assert tool_msg["content"] == "[" + result["ts"].replace("T", " ") + "] " + result["content"]
