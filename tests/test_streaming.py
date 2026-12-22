"""Streaming-transport tests for LLMClient.chat(stream=True).

A local HTTP server replays scripted server-sent-event streams so the
streaming path can be pinned without a real model:

- text deltas concatenate to the final answer; usage comes from the final chunk
- coalescing: deltas never exceed the flush throttle and rejoin byte-identically
- tool-call arguments arriving as JSON fragments assemble into one call
- a mid-reply drop shows a ``stream_reset`` and retries ONCE; the second
  attempt's answer is the one that becomes the ``final_response``
- a second mid-reply drop raises StreamInterruptedError (nothing partial is
  returned as an answer)
- a failure before any delta is shown raises to the outer retry loop
  (invisible retry), exactly like a non-streaming failure
- an endpoint that rejects ``stream_options`` is retried without it
- reasoning_content streams as reasoning_delta events (coalesced like content)
  and is reassembled into the final message
- ``stream=False`` (the default) still issues the ordinary non-streaming call
"""
from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pengy.core.llm_client import LLMClient, StreamInterruptedError


# ── Scripted SSE server ───────────────────────────────────────────────────────

class _SSEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        server = self.server
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        server.requests.append(body)
        plan = server.script.pop(0) if server.script else {"kind": "missing"}

        if plan["kind"] == "reject_if_stream_options":
            if body.get("stream_options"):
                data = json.dumps({"error": {
                    "message": "unknown field: stream_options",
                    "type": "invalid_request_error"}}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            plan = server.script.pop(0) if server.script else {"kind": "missing"}

        if plan["kind"] == "json":
            data = json.dumps(plan["payload"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        # Server-sent events, framed with real chunked transfer encoding so an
        # abrupt close without the terminating chunk is a protocol error for
        # the client (which is what a dropped connection looks like).
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for event in plan["chunks"]:
            data = ("data: " + json.dumps(event) + "\n\n").encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()
        if plan["kind"] == "sse_drop":
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        data = b"data: [DONE]\n\n"
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def log_message(self, *args):
        pass


class StubSSEServer:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
        self.httpd.script = []
        self.httpd.requests = []
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    @property
    def requests(self):
        return self.httpd.requests

    def push(self, *plans):
        self.httpd.script.extend(plans)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = StubSSEServer()
    try:
        yield s
    finally:
        s.close()


# ── Chunk builders ────────────────────────────────────────────────────────────

def _frame(delta, finish_reason=None, choices_extra=None):
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk",
            "created": 1700000000, "model": "fake-model",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}


def _usage_frame(prompt=5, completion=20):
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk",
            "created": 1700000000, "model": "fake-model", "choices": [],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                      "total_tokens": prompt + completion}}


def text_chunks(text, piece=6, finish_reason="stop", reasoning=None):
    out = []
    first = True
    for i in range(0, len(text), piece):
        delta = {"content": text[i:i + piece]}
        if first:
            delta["role"] = "assistant"
            first = False
        out.append(_frame(delta))
    if reasoning:
        out.insert(0, _frame({"role": "assistant", "reasoning_content": reasoning}))
    out.append(_frame({}, finish_reason=finish_reason))
    out.append(_usage_frame())
    return out


def tool_call_chunks(name="read_file", argument_fragments=None, preamble=""):
    fragments = argument_fragments or ['{"path": "mi', 'ssing.txt"}']
    out = []
    if preamble:
        out.extend(text_chunks(preamble, finish_reason=None)[:-2])
    out.append(_frame({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                       "function": {"name": name, "arguments": ""}}]}))
    for fragment in fragments:
        out.append(_frame({"tool_calls": [{"index": 0,
                                           "function": {"arguments": fragment}}]}))
    out.append(_frame({}, finish_reason="tool_calls"))
    out.append(_usage_frame())
    return out


def _collect(client, stream=True, **kwargs):
    """Run chat() and return (events, final_response_or_None, error_or_None)."""
    events = []
    try:
        for event in client.chat([{"role": "user", "content": "hi"}],
                                 stream=stream, **kwargs):
            events.append(event)
    except Exception as exc:  # noqa: BLE001 - tests assert on the raised failure
        return events, None, exc
    finals = [e for e in events if e["type"] == "final_response"]
    return events, finals[-1] if finals else None, None


def _deltas(events):
    return [e["text"] for e in events if e["type"] == "delta"]


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_stream_text_end_to_end(server):
    server.push({"kind": "sse", "chunks": text_chunks("Hello streaming world, nice to meet you.")})
    client = LLMClient(server.base_url, "key", "fake-model")

    events, final, error = _collect(client)

    assert error is None
    assert final is not None
    assert "".join(_deltas(events)) == final["content"] == "Hello streaming world, nice to meet you."
    assert final["usage"] == {"prompt_tokens": 5, "completion_tokens": 20, "total_tokens": 25}
    assert final["message"]["content"] == final["content"]
    assert server.requests[0].get("stream") is True
    assert server.requests[0].get("stream_options") == {"include_usage": True}


def test_deltas_are_coalesced_not_per_chunk(server):
    # 60 six-character chunks: far fewer than 60 delta events reach the UI.
    text = "abcdef" * 60
    server.push({"kind": "sse", "chunks": text_chunks(text)})
    client = LLMClient(server.base_url, "key", "fake-model")

    events, final, error = _collect(client)

    assert error is None
    deltas = _deltas(events)
    assert "".join(deltas) == text
    assert len(deltas) < 60
    assert all(len(d) <= 64 + 6 for d in deltas[:-1])  # last one is the final flush


def test_stream_tool_call_fragments_assemble(server):
    server.push(
        {"kind": "sse", "chunks": tool_call_chunks(preamble="Checking the file. ")},
        {"kind": "sse", "chunks": text_chunks("Done.")},
    )
    client = LLMClient(server.base_url, "key", "fake-model")

    events, final, error = _collect(client, tool_confirmation="all")

    assert error is None
    assert final["content"] == "Done."
    calls = [e for e in events if e["type"] == "assistant_tool_calls"]
    assert len(calls) == 1
    tc = calls[0]["message"]["tool_calls"][0]
    assert tc["id"] == "call_1"
    assert tc["function"]["name"] == "read_file"
    assert json.loads(tc["function"]["arguments"]) == {"path": "missing.txt"}
    requests = [e for e in events if e["type"] == "tool_request"]
    assert requests[0]["args"] == {"path": "missing.txt"}
    # The preamble streamed as live text before the tool cards.
    assert "".join(_deltas(events)).startswith("Checking the file. ")
    assert len(server.requests) == 2


def test_mid_stream_drop_resets_and_retries_once(server):
    partial = "This first attempt will be thrown away. " * 3   # > flush threshold
    server.push(
        {"kind": "sse_drop", "chunks": text_chunks(partial, finish_reason=None)[:-2]},
        {"kind": "sse", "chunks": text_chunks("The retry answer.")},
    )
    client = LLMClient(server.base_url, "key", "fake-model")

    events, final, error = _collect(client)

    assert error is None
    types = [e["type"] for e in events]
    assert "stream_reset" in types
    reset_at = types.index("stream_reset")
    # Partial text was shown before the drop (a prefix: the unflushed tail of
    # the pending buffer is discarded with the rest of the partial answer);
    # the final answer is only the retry.
    shown_partial = "".join(_deltas(events[:reset_at]))
    assert partial.startswith(shown_partial)
    assert len(shown_partial) >= 64
    assert final["content"] == "The retry answer."
    assert "".join(_deltas(events[reset_at:])) == "The retry answer."
    assert len(server.requests) == 2


def test_second_mid_stream_drop_raises_interrupted(server):
    partial = "partial answer that will vanish. " * 3
    server.push(
        {"kind": "sse_drop", "chunks": text_chunks(partial, finish_reason=None)[:-2]},
        {"kind": "sse_drop", "chunks": text_chunks(partial, finish_reason=None)[:-2]},
    )
    client = LLMClient(server.base_url, "key", "fake-model")

    events, final, error = _collect(client)

    assert isinstance(error, StreamInterruptedError)
    assert final is None
    assert [e["type"] for e in events].count("stream_reset") == 1
    assert "partial answer" in "".join(_deltas(events))


def test_failure_before_any_delta_is_an_invisible_retry(server):
    # The stream drops with zero chunks sent: nothing was displayed, so the
    # outer retry loop handles it like a batch failure and the user never
    # sees a stream_reset.  Reason=timeout/connection gives the retry budget.
    server.push(
        {"kind": "sse_drop", "chunks": []},
        {"kind": "sse", "chunks": text_chunks("Recovered after an invisible retry.")},
    )
    client = LLMClient(server.base_url, "key", "fake-model")

    events, final, error = _collect(client)

    assert error is None
    assert "stream_reset" not in [e["type"] for e in events]
    assert final["content"] == "Recovered after an invisible retry."
    assert "retrying" in [e["type"] for e in events]
    assert len(server.requests) == 2


def test_endpoint_rejecting_stream_options_is_retried_without_it(server):
    server.push(
        {"kind": "reject_if_stream_options"},
        {"kind": "sse", "chunks": text_chunks("Still streams.")},
    )
    client = LLMClient(server.base_url, "key", "fake-model")

    events, final, error = _collect(client)

    assert error is None
    assert final["content"] == "Still streams."
    assert len(server.requests) == 2
    assert server.requests[0].get("stream_options") == {"include_usage": True}
    assert "stream_options" not in server.requests[1]
    assert server.requests[1].get("stream") is True


def test_reasoning_streams_as_its_own_deltas(server):
    server.push({"kind": "sse",
                 "chunks": text_chunks("Answer.", reasoning="thinking out loud ")})
    client = LLMClient(server.base_url, "key", "fake-model")

    events, final, error = _collect(client, preserve_reasoning=True)

    assert error is None
    assert "".join(_deltas(events)) == "Answer."
    reasoning = "".join(e["text"] for e in events if e["type"] == "reasoning_delta")
    assert reasoning == "thinking out loud "
    assert final["message"]["reasoning_content"] == "thinking out loud "


def test_batch_mode_is_unchanged(server):
    server.push({"kind": "json", "payload": {
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1700000000,
        "model": "fake-model",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "Batch answer."}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 20, "total_tokens": 25}}})
    client = LLMClient(server.base_url, "key", "fake-model")

    events, final, error = _collect(client, stream=False)

    assert error is None
    assert final["content"] == "Batch answer."
    assert "delta" not in [e["type"] for e in events]
    assert not server.requests[0].get("stream")
    assert "stream_options" not in server.requests[0]


def test_cancel_mid_stream_ends_the_turn(server):
    server.push({"kind": "sse", "chunks": text_chunks("A long answer " * 20)})
    client = LLMClient(server.base_url, "key", "fake-model")

    events = []
    calls = {"n": 0}

    def cancel_fn():
        # Cancel as soon as the first delta has been handed out.
        calls["n"] += 1
        return any(e["type"] == "delta" for e in events)

    for event in client.chat([{"role": "user", "content": "hi"}],
                             stream=True, cancel_fn=cancel_fn):
        events.append(event)

    assert events[-1]["type"] == "final_response"
    assert events[-1]["content"] == "Request cancelled."
    assert "delta" in [e["type"] for e in events]
