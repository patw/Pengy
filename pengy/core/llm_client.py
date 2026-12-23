"""LLM client for OpenAI-compatible APIs."""
import json
import math
import random
import re
import threading
import time
from collections.abc import Callable
from urllib.parse import urlparse

from openai import APITimeoutError, APIConnectionError, APIStatusError, OpenAI
from openai.types.chat import ChatCompletion
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_message import ChatCompletionMessage
from openai.types.chat.chat_completion_message_tool_call import ChatCompletionMessageToolCall, Function
from openai.types.completion_usage import CompletionUsage

from pengy.core import tools as _tools_mod
from pengy.core.chat_manager import now_ts
from pengy.core.image_capabilities import images_rejected, remember_image_rejection
from pengy.core.context_recovery import Recovery, SUMMARY_PROMPT
from pengy.core.context_pressure import Pressure, input_chars, budgets, identity
from pengy.core import context_windows as window_cache
from pengy.core.tool_args import parse_raw_arguments, repair_unparseable_arguments

def _apply_thinking_off(kwargs, mechanism):
    if mechanism == "reasoning_effort": kwargs["reasoning_effort"] = "none"
    elif mechanism == "enable_thinking":
        kwargs.pop("reasoning_effort", None)
        kwargs.setdefault("extra_body", {})["chat_template_kwargs"] = {"enable_thinking": False}


_REASONING_MESSAGE_FIELDS = (
    "reasoning_content",
    "reasoning",
    "reasoning_details",
)

# ── Streaming (transport option, same conversation contract) ─────
# Deltas are coalesced before they reach a frontend: one event per token would
# flood the Qt signal queue and repaint the view on every token -- the flashing
# the GUI showed the last time streaming was tried. One flush per
# _STREAM_FLUSH_CHARS characters or _STREAM_FLUSH_SECS of wall clock (whichever
# comes first) keeps the feed smooth while capping repaints.
_STREAM_FLUSH_CHARS = 64
_STREAM_FLUSH_SECS = 0.05
_STREAM_RESET_MESSAGE = ("Connection dropped mid-reply — partial answer discarded, retrying once.")

def _response_tokens_per_second(usage, seconds):
    """Final response output / successful request time, not cumulative usage."""
    tokens = getattr(usage, "completion_tokens", None)
    if not isinstance(tokens, (int, float)) or tokens < 0 or not math.isfinite(seconds) or seconds <= 0:
        return None
    rate = tokens / seconds
    return rate if math.isfinite(rate) else None


# ── 429 / 529 backoff ────────────────────────────────────────────
_MAX_RETRIES = 5
_BASE_DELAY = 1.0          # seconds
_MAX_DELAY = 60.0          # cap
_JITTER = 0.25             # ±25 %
_RETRYABLE_STATUSES = {429, 529}

# ── Provider / transport timeouts ────────────────────────────────
# A timeout is the one failure that usually means "the endpoint was busy", not
# "the request was wrong", so it gets a retry budget of its own.  The budget is
# deliberately smaller than _MAX_RETRIES: in batch mode llm_timeout is total
# wall clock per attempt (the whole reply arrives in one request), so five
# retries at the 300 s default would hang a turn for ~25 minutes before the
# user saw the timeout message.  Under streaming the same value bounds the
# silence between chunks instead.  Cancel is polled during every backoff sleep.
_MAX_TIMEOUT_RETRIES = 3
# 408 Request Timeout, and 504 Gateway Timeout -- a proxy answering for an
# upstream that ran out of time, which is the same failure seen from the client.
_TIMEOUT_STATUSES = {408, 504}

# ── Transient server errors, and routes that drop mid-task ───────
# 502 and 503 say "the proxy or upstream is not available right now" -- a
# restart, a rolling deploy, a worker crash.  That is the same busy-endpoint
# failure a timeout is, and a ten-second blip used to kill a multi-hour task.
# 500 is often *deterministic* (our request trips a provider bug), so it gets
# one retry rather than three: cheap insurance, no long chain.
_TRANSIENT_STATUSES = {502, 503}
_MAX_TRANSIENT_RETRIES = 3
_MAX_INTERNAL_RETRIES = 1
# A connection failure *after* this endpoint has answered in this session is a
# dropped route -- server restart, OOM kill, sleep/wake, a VM's address changing
# -- not a misconfigured endpoint.  First contact keeps failing fast: that is
# the case the "is your server running?" help is written for, and a wrong URL
# should not cost three waits.
_MAX_UNREACHABLE_RETRIES = 3

# A 200 that carries no usable answer (no choices at all) is the shape a proxy
# answers when it loses its upstream mid-generation, so it gets one retry --
# the same reasoning as a 500: a blip is worth riding out, a deterministic
# answer is not worth three more full-cost attempts.
_MAX_EMPTY_RETRIES = 1

# ── Retry-chain wall-clock grace ──────────────────────────────────
# Retry decisions close 31 seconds after the first retry is approved.
# An already admitted attempt retains its own request timeout; this is not
# a hard total deadline. Fast failures keep their attempt budgets. A full
# retry at the default 300 s timeout prevents admitting another attempt.
# Identical policy in the Rust and C++ editions.
_RETRY_CHAIN_GRACE_SECS = 31.0
# A checkpoint of "at most 500 words" needs ~700-900 answer tokens. At 2048 an
# answer-room engine (Basalt) gives the thinking 1536 and the answer 512, so the
# summary always ends at the cap and recovery can never commit.
_SUMMARY_MAX_TOKENS = 8192
# A checkpoint this long was written, even if the allowance cut it off.
_MIN_SUMMARY_CHARS = 200
# Ceiling for an automatically derived output allowance: enough for a long
# answer, small enough not to invite a 200 K-token monologue.
_MAX_AUTO_OUTPUT_TOKENS = 32768

# Only context errors get a size-reduction retry; generic bad requests do not.
_MAX_CONTEXT_RETRIES = 4
_CONTEXT_ERROR_CODES = {
    "context_length_exceeded", "context_window_exceeded", "prompt_too_long",
    "input_too_long", "max_context_length_exceeded", "token_limit_exceeded",
}
# A length stop this short is context starvation, not a plausible output cap;
# larger (or unreported) completions keep the safe truncation failure.
_SHORT_LENGTH_COMPLETION_TOKENS = 1024
_CONTEXT_ERROR_PHRASES = (
    "context length", "context window", "context limit", "maximum context",
    "prompt too long", "input too long", "too many tokens", "token limit exceeded",
    "exceeds the model's context", "exceeds the model context",
    "exceeds the context", "context size", "context_length_exceeded",
    "exceeds the maximum allowed number of tokens", "maximum number of tokens",
    "leaves no room to answer in the context",
    # Halogen (peonist-ai/halogen-flash-server) answers a prompt over the context
    # with a 400 whose `code` is null and `type` is the generic
    # invalid_request_error: the message is the only signal. Its chat route says
    # "the prompt does not fit: it is N tokens and the context is M, K tokens
    # over."; its /v1/messages route says "prompt is too long: N tokens > M
    # maximum". The max_tokens-does-not-fit error is NOT matched (the prompt fits).
    "prompt does not fit", "prompt is too long",
)
_CONTEXT_STUB = "[tool output omitted from provider request to fit context; original remains in chat history]"
_CONTEXT_PREVIEW = 1500


def _is_context_limit_error(exc: "APIStatusError") -> bool:
    """Recognize a provider's *explicit* context-limit response, not a generic 400."""
    if exc.status_code not in (400, 413, 422):
        return False
    body = getattr(exc, "body", None)
    if not isinstance(body, dict) and getattr(exc, "response", None) is not None:
        try:
            body = exc.response.json()
        except (ValueError, TypeError, AttributeError):
            body = None
    details = body.get("error", body) if isinstance(body, dict) else {}
    if isinstance(details, dict):
        codes = (details.get("code"), details.get("type"),
                 body.get("code") if isinstance(body, dict) else None)
        if any(str(code).lower() in _CONTEXT_ERROR_CODES for code in codes):
            return True
        text = str(details.get("message") or exc.message or "").lower()
    else:
        text = str(details or exc.message or "").lower()
    return any(phrase in text for phrase in _CONTEXT_ERROR_PHRASES)


def _compact_tool_result(messages: list[dict], stage: int) -> tuple[list[dict], int] | None:
    """Shrink tool bodies in a private request copy; never alter the transcript.

    Keep head/tail previews on the first error, then stub previews and other
    large results on subsequent errors. Protect the newest result until other
    candidates are exhausted. Compact enough per retry to avoid many failed
    provider requests for a multi-tool turn.
    """
    candidates = []
    all_tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    newest_tool = all_tool_indices[-1] if all_tool_indices else None
    for idx, msg in enumerate(messages):
        if msg.get("role") != "tool" or not isinstance(msg.get("content"), str):
            continue
        text = msg["content"]
        if text.startswith(_CONTEXT_STUB) or len(text) < 256:
            continue
        if text.startswith("Tool execution was declined") or text.startswith("User cancelled"):
            continue
        if stage == 1 and len(text) <= 2 * _CONTEXT_PREVIEW + 200:
            continue
        candidates.append((idx, text))
    if not candidates:
        return None
    pool = [(idx, text) for idx, text in candidates if idx != newest_tool] or candidates
    result = list(messages)
    saved = 0
    for idx, text in pool:
        if stage == 1:
            replacement = (text[:_CONTEXT_PREVIEW] +
                           f"\n\n[... {len(text) - 2 * _CONTEXT_PREVIEW:,} characters omitted from provider request; original remains in chat history ...]\n\n" +
                           text[-_CONTEXT_PREVIEW:])
        else:
            replacement = _CONTEXT_STUB
        reduction = len(text) - len(replacement)
        if reduction > 0:
            result[idx] = {**messages[idx], "content": replacement}
            saved += reduction
    return (result, saved) if saved else None


def _has_image_url_parts(messages: list[dict]) -> bool:
    """True if any message in the list contains image_url parts."""
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False


def _strip_image_url_parts(messages: list[dict]):
    """Remove image_url parts from all messages in-place."""
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            msg["content"] = [
                p for p in content
                if not (isinstance(p, dict) and p.get("type") == "image_url")
            ]
            # Collapse single remaining text items back to plain string
            if len(msg["content"]) == 1 and msg["content"][0].get("type") == "text":
                msg["content"] = msg["content"][0]["text"]
            elif not msg["content"]:
                msg["content"] = "[Empty — image content was removed]"


_LEGACY_TEXT_ONLY_ERROR = "Only text content parts are supported by this upstream format"
_UNSUPPORTED_IMAGE_PHRASES = (
    "does not support image", "doesn't support image", "do not support image",
    "does not support vision", "does not support multimodal",
    "image inputs are not supported", "image input is not supported",
    "images are not supported", "image_url is not supported",
    "unsupported image input", "unsupported vision input",
    # Fireworks' GLM router answers this to *any* image part (a 1x1 PNG too)
    # while text-only requests on the same route succeed, so it means "no vision
    # here", not "this image is corrupt". Measured 2026-11-10 against
    # glm-latest / the `smart` tag; `fast` and `kimi-latest` accept the bytes.
    "invalid image or video input",
)


def _api_error_details(exc: "APIStatusError") -> tuple[dict, str]:
    """Handle both full HTTP bodies and the SDK's unwrapped error object."""
    body = getattr(exc, "body", None)
    if body is None and getattr(exc, "response", None) is not None:
        try:
            body = exc.response.json()
        except (ValueError, TypeError, AttributeError):
            pass
    detail = body.get("error", body) if isinstance(body, dict) else body
    fields = detail if isinstance(detail, dict) else {}
    text = fields.get("message") or (detail if isinstance(detail, str) else None)
    return fields, str(text or exc.message or "")


def _is_image_input_error(exc: "APIStatusError") -> bool:
    """Recover only explicit unsupported image input, not arbitrary image errors."""
    if exc.status_code != 400:
        return False
    fields, text = _api_error_details(exc)
    if fields.get("source") == "openai-proxy":
        return (fields.get("code") == "unsupported_content_type"
                and fields.get("content_type") == "image_url")
    lower = text.lower().rstrip(".")
    if lower == _LEGACY_TEXT_ONLY_ERROR.lower():
        return True
    return (any(phrase in lower for phrase in _UNSUPPORTED_IMAGE_PHRASES)
            or (("text-only" in lower or "only text" in lower)
                and any(word in lower for word in ("image", "vision", "multimodal"))))


def _image_rejection_notice(exc: "APIStatusError") -> str:
    fields, text = _api_error_details(exc)
    if fields.get("source") == "openai-proxy" or text.rstrip(".").lower() == _LEGACY_TEXT_ONLY_ERROR.lower():
        return (
            "[The proxy adapter cannot translate image inputs for this route. "
            "Images were omitted from this request; only file metadata is available. "
            "This is not evidence that the underlying model lacks vision. "
            "Do not claim to have inspected the images.]"
        )
    return (
        "[The API endpoint rejected image/vision inputs as unsupported. "
        "Images were omitted from this request; only file metadata is available. "
        "Do not claim to have inspected the images.]"
    )

_CACHED_IMAGE_NOTICE = (
    "[Images omitted: this endpoint/model previously rejected image inputs. "
    "Original attachments are retained; only text and file metadata are available. "
    "This is not evidence that the underlying model lacks vision. "
    "Do not claim to have inspected the omitted images.]"
)


def _suppress_images(messages: list[dict], notice: str) -> None:
    """Filter private provider messages; place one notice beside the first image,
    never after every tool result. Stored messages and attachments are untouched."""
    first = next((i for i, msg in enumerate(messages)
                  if _has_image_url_parts([msg])), None)
    _strip_image_url_parts(messages)
    if first is not None:
        content = messages[first].get("content")
        if isinstance(content, str):
            messages[first]["content"] = content + "\n\n" + notice
        elif isinstance(content, list):
            messages[first]["content"] = content + [{"type": "text", "text": notice}]


def _retry_after_delay(status_code: int, headers) -> float | None:
    """Extract Retry-After from response headers.

    OpenAI uses ``retry-after-ms`` (integer milliseconds).
    Everyone else uses standard ``retry-after`` (seconds or HTTP-date).
    Anthropic 529 also includes ``retry-after``.
    Returns seconds, or *None* if the header is absent / unparseable.
    """
    # OpenAI-specific: retry-after-ms
    ms = headers.get("retry-after-ms")
    if ms is not None:
        try:
            return float(ms) / 1000.0
        except (ValueError, TypeError):
            pass

    # Standard Retry-After (seconds)
    ra = headers.get("retry-after")
    if ra is not None:
        try:
            return float(ra)
        except (ValueError, TypeError):
            pass

    return None


def _backoff_delay(attempt: int, retry_after: float | None) -> float:
    """Compute sleep seconds for attempt 0..N-1 with jitter."""
    if retry_after is not None:
        base = min(retry_after, _MAX_DELAY)
    else:
        base = min(_BASE_DELAY * (2 ** attempt), _MAX_DELAY)
    jitter = base * _JITTER * (random.random() * 2.0 - 1.0)
    return max(0.1, base + jitter)


def _is_timeout_error(exc: BaseException) -> bool:
    """Whether a failure means "the endpoint did not answer in time".

    Two shapes reach Pengy: the SDK's own deadline (``APITimeoutError``, which
    carries no HTTP status at all) and a provider that answers in time with a
    timeout status (408, or 504 from a proxy).  Both are worth re-sending.

    A plain ``APIConnectionError`` -- connection refused, DNS, TLS -- is
    deliberately *not* a timeout: the endpoint is not there, and retrying it
    only delays the "is your server running?" help Pengy already has for that.
    """
    if isinstance(exc, APITimeoutError):
        return True
    if isinstance(exc, APIStatusError):
        return exc.status_code in _TIMEOUT_STATUSES
    return False


def _retry_delay(attempt: int, exc: BaseException) -> float:
    """Backoff before a transient retry.

    A provider answer may carry Retry-After; the SDK's own deadline and a
    connection failure have no response object, so they fall back to the plain
    exponential ladder.
    """
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) if response is not None else {}
    return _backoff_delay(attempt, _retry_after_delay(getattr(exc, "status_code", 0), headers))


def _transient_budget(status_code: int) -> int | None:
    """Retry budget for a provider status meaning "not available right now".

    ``None`` means the status is not transient: a 400/401/404 is the request's
    fault and must fail immediately, with no waits in the way of the message
    that explains it.
    """
    if status_code in _TIMEOUT_STATUSES:
        return _MAX_TIMEOUT_RETRIES
    if status_code in _TRANSIENT_STATUSES:
        return _MAX_TRANSIENT_RETRIES
    if status_code == 500:
        return _MAX_INTERNAL_RETRIES
    return None


def _is_dropped_route(exc: BaseException) -> bool:
    """A connection failure that is worth re-sending *mid-session*.

    Refused / DNS / TLS failures are instant, so retrying them costs seconds,
    not ``llm_timeout``.  The gate is the endpoint having answered at least
    once, which is what separates "my server restarted" from "my URL is wrong".
    """
    return isinstance(exc, APIConnectionError) and not isinstance(exc, APITimeoutError)


def _chain_failure(chain_error: BaseException | None, exc: BaseException) -> BaseException:
    """Which error to report when a retry chain ends in failure.

    A transport failure carries no provider message, so reporting it after a
    chain that started with "HTTP 500: boom" would *lose* the diagnosis -- the
    retry would change what the user is told about a failure they care about.
    When the chain has a status-bearing error, that is the one to report; a
    later failure that is itself specific (a 401 mid-chain, say) still wins.
    """
    if chain_error is not None and getattr(exc, "status_code", None) is None:
        return chain_error
    return exc


def _transient_retry(exc: BaseException, endpoint_answered: bool) -> tuple[int, str] | None:
    """Decide whether to re-send a failed request: ``(budget, reason)`` or None.

    One classification point for every shape, so the turn request and the
    context-summary request cannot drift apart:

    - the SDK's deadline, 408, 504  -> ``"timeout"``
    - 502, 503                      -> ``"server"``
    - 500                           -> ``"server"``, one attempt only
    - refused / DNS / TLS           -> ``"unreachable"``, and only once this
      endpoint has answered in this session
    - anything else (400, 401, 404, context limits, ...) -> ``None``: the
      request is the problem, and no amount of waiting will make the
      explanatory message arrive faster.
    """
    if _is_timeout_error(exc):
        return _MAX_TIMEOUT_RETRIES, "timeout"
    if isinstance(exc, APIStatusError):
        budget = _transient_budget(exc.status_code)
        if not budget:
            return None
        return budget, ("timeout" if exc.status_code in _TIMEOUT_STATUSES else "server")
    if _is_dropped_route(exc):
        return (_MAX_UNREACHABLE_RETRIES, "unreachable") if endpoint_answered else None
    return None


def _sleep_interruptible(seconds: float, is_cancelled: Callable[[], bool] | None):
    """Sleep in 500 ms slices, checking *is_cancelled* each slice."""
    if is_cancelled is None:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if is_cancelled():
            raise _Cancelled()
        time.sleep(min(0.5, deadline - time.monotonic()))


def _retry_chain_open(started: list) -> bool:
    """Whether the chain may launch another attempt: the first decision opens
    the clock, later ones spend it.  *started* is a one-element list holding
    the opening monotonic time (empty when the chain has not opened yet)."""
    now = time.monotonic()
    if not started:
        started.append(now)
        return True
    return now - started[0] < _RETRY_CHAIN_GRACE_SECS


class _Cancelled(Exception):
    """Raised inside the generator when the user cancels during a retry sleep."""
    pass


def _get_msg_field(message, field: str):
    if isinstance(message, dict):
        return message.get(field)
    return getattr(message, field, None)


def _serialize_tool_calls(tool_calls):
    serialized = []
    for tc in tool_calls or []:
        if isinstance(tc, dict):
            fn = tc.get("function", {})
            serialized.append({
                "id": tc.get("id", ""),
                "type": tc.get("type", "function"),
                "function": {
                    "name": fn.get("name", ""),
                    "arguments": fn.get("arguments", "{}"),
                },
            })
        else:
            serialized.append({
                "id": tc.id,
                "type": getattr(tc, "type", "function"),
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            })
    return serialized


def _is_proxy_reasoning(details) -> bool:
    return (isinstance(details, dict)
            and details.get("format") == "openai-proxy/reasoning-v1")


_STAMP_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] ")


def _render_stamp(ts: str) -> str:
    """``[2026-12-06 16:22:05] `` — a pure function of the stored ``ts``.

    Cache invariant I2 (design doc §2): the render must produce identical
    bytes on every request for a given message, so stamped history enters
    the cached prefix once and stays there. Never derive a stamp from "now"
    at render time, and never localise it differently on a later request.
    """
    return "[" + ts.replace("T", " ") + "] "


def _request_message_copies(messages: list[dict], model: str, timestamps: str = "off") -> list[dict]:
    """Remove local metadata and incompatible proxy state from request copies.

    *timestamps* is the ``timestamps_in_provider_view`` setting: "off"
    strips ``ts`` silently (the historical behaviour), "tools" renders
    ``[YYYY-MM-DD HH:MM:SS] `` from it onto tool messages, "tools+user"
    also onto user messages. Assistant and system messages are never
    stamped; messages without ``ts`` render unchanged (no backfill);
    content that already starts with a stamp is not stamped twice;
    non-string content (multimodal user messages) is left alone.
    """
    result = []
    for message in messages:
        copy = dict(message)
        ts = copy.pop("ts", None)  # Local transcript metadata from shared chat files.
        if ts and timestamps != "off":
            roles = ("tool", "user") if timestamps == "tools+user" else ("tool",)
            content = copy.get("content")
            if (copy.get("role") in roles and isinstance(content, str)
                    and not _STAMP_RE.match(content)):
                copy["content"] = _render_stamp(ts) + content
        details = copy.get("reasoning_details")
        if _is_proxy_reasoning(details) and details.get("proxy_model") != model:
            copy.pop("reasoning_details", None)
        result.append(copy)
    return result


def _provider_view(messages: list[dict], model: str, timestamps: str = "off") -> list[dict]:
    """The request-side copy of the history: local metadata stripped, proxy state filtered, arguments repaired, timestamps rendered.

    Kept as one funnel so no provider view can be built with an unparseable
    tool-call arguments string still in it -- see
    ``tool_args.repair_unparseable_arguments`` for why replaying one turns every
    later turn on a strict engine into a 400.  Persisted history is never
    modified.
    """
    request_messages, _ = repair_unparseable_arguments(
        _request_message_copies(messages, model, timestamps))
    return request_messages


def _accumulate_reasoning_details(previous, value):
    """Merge a chunk's ``reasoning_details`` into the accumulated value.

    openai-proxy tags its reasoning state as a dict envelope (see
    ``_is_proxy_reasoning``); a chunk that carries one replaces the previous
    value. Two lists are concatenated. Any other shape keeps the latest value:
    a best-effort continuation state beats dropping it, and the non-streaming
    path is unchanged.
    """
    if value is None:
        return previous
    if isinstance(previous, list) and isinstance(value, list):
        return previous + value
    return value


def _serialize_assistant_message(message, preserve_reasoning: bool = False) -> dict:
    serialized = {
        "role": "assistant",
        "content": _get_msg_field(message, "content") or "",
    }
    tool_calls = _get_msg_field(message, "tool_calls")
    if tool_calls:
        serialized["tool_calls"] = _serialize_tool_calls(tool_calls)
    for field in _REASONING_MESSAGE_FIELDS:
        value = _get_msg_field(message, field)
        # Tagged proxy state is required for continuation, not a UI preference.
        if value is not None and (preserve_reasoning or (
                field == "reasoning_details" and _is_proxy_reasoning(value))):
            serialized[field] = value
    return serialized


def _run_tool(name: str, args: dict, context=None) -> str:
    """Run a tool in a daemon thread with an outer safety-net timeout.

    Subprocess-based tools (_run_bash, _run_python) have their own timeout
    at the process level.  The outer join timeout here catches tools that lack
    an internal deadline (e.g. read_file on a hung NFS mount, fetch_url
    trickle) without requiring every tool to implement its own guard.

    *context* is the per-run :class:`ToolContext` (sudo/subprocess scoping);
    ``None`` uses the module-level default context.
    """
    result: list = [None]
    exc: list = [None]

    def _target():
        try:
            result[0] = _tools_mod.execute_tool(name, args, context)
        except Exception as e:
            exc[0] = e

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    tool_timeout = _tools_mod._tool_timeout
    outer = None if tool_timeout == -1 else tool_timeout + 30
    t.join(timeout=outer)
    if t.is_alive():
        return f"Tool timed out (outer safety net after {outer}s)"
    if exc[0] is not None:
        return f"Tool error: {exc[0]}"
    return result[0]



# Sent back for ask_user_question when the frontend has no user to ask
# (CLI with no TTY): unlike a cancel, the model should carry on.  Identical in
# the Rust and C++ editions.
NO_USER_ANSWER = (
    "No user is available to answer (non-interactive run). If what you found makes one "
    "option clearly the most reasonable, take it and state that assumption in your reply. "
    "If it would be a pure guess, leave that part undone and say what you need."
)

# Sent back for a tool call that needs confirmation when the frontend has nobody
# to ask (a CLI run with no TTY on stdin -- cron, scripts, CI).  "Declined by
# user" is a lie there and reads as a refusal, which made unattended runs stop
# with nothing done; this tells the model to carry on where the choice is clear.
NO_USER_CONFIRM = (
    "No user is available to confirm this tool (non-interactive run). Do not treat this as "
    "a refusal. If running this tool is clearly the right next step, say so in your reply "
    "and continue without it; if it was optional, carry on with the rest of the task. "
    "Never claim the tool ran."
)


def _format_question_answers(questions: list[dict], answers: list[str]) -> str:
    """Format question answers for the tool result message."""
    lines = []
    for i, q in enumerate(questions):
        header = q.get("header", f"Q{i + 1}")
        answer = answers[i] if i < len(answers) else "(no answer)"
        # Find the matching option description
        detail = ""
        for opt in q.get("options", []):
            if opt.get("label") == answer:
                detail = f" — {opt.get('description', '')}"
                break
        lines.append(f"**{header}**: {answer}{detail}")
    return "\n".join(lines)


def _completion_tokens(usage) -> int | None:
    value = getattr(usage, "completion_tokens", None) if usage else None
    return value if isinstance(value, int) and value >= 0 else None


def _answer_room(window_tokens: int, estimate: int | None) -> int:
    """Output allowance that still leaves room to answer, or 0 to send none.

    Only meaningful once a provider response has calibrated *estimate*; before
    that there is nothing honest to compute from and the cap stays absent.
    """
    if not window_tokens or estimate is None:
        return 0
    return max(0, min(window_tokens - estimate, _MAX_AUTO_OUTPUT_TOKENS))


# Phrases a provider uses when it refuses the allowance parameter itself, e.g.
# OpenAI's reasoning models answer 400 to max_tokens and want max_completion_tokens.
_PARAMETER_REJECTION_PHRASES = (
    "unsupported", "not supported", "does not support", "unrecognized",
    "unknown parameter",
)
# Routes that refused the *derived* allowance in this process. Process-local on
# purpose: the next start costs one rejected request, never a persisted
# capability that could go stale. The image-rejection cache persists because it
# changes the request body; this only removes a hint Pengy added itself.
_REJECTED_OUTPUT_CAPS: set[tuple[str, str]] = set()


def _is_output_parameter_error(exc, parameter: str) -> bool:
    """Whether the provider rejected the allowance parameter itself.

    Distinct from a context error: the body names the parameter and says it is
    unsupported. Only the automatically derived allowance is ever dropped -- a
    user-configured output limit keeps its existing explicit failure.
    """
    if not parameter or getattr(exc, "status_code", 0) not in (400, 422):
        return False
    text = str(getattr(exc, "message", "") or "")
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        details = body.get("error", body)
        if isinstance(details, dict):
            text += " " + " ".join(str(details.get(key) or "")
                                   for key in ("message", "code", "type"))
    text = text.lower()
    return parameter in text and any(p in text for p in _PARAMETER_REJECTION_PHRASES)


def _length_suggests_context_pressure(choice, usage, output_token_limit: int) -> bool:
    """Whether a length stop is worth a context-reduction retry.

    An empty answer always qualifies. A partial answer or truncated tool call
    qualifies only when the provider reports a completion too short to be an
    output cap -- typically a lead-in like "Redoing it properly:" cut off just
    before its tool call because the window was nearly full.
    """
    if choice.finish_reason != "length":
        return False
    if not choice.message.tool_calls and not (choice.message.content or "").strip():
        return True
    completion = _completion_tokens(usage)
    limit = _SHORT_LENGTH_COMPLETION_TOKENS
    if output_token_limit > 0:
        limit = min(limit, output_token_limit)
    return completion is not None and completion < limit


def _generation_limit_message(content: str | None, has_tool_calls: bool,
                              usage=None, recovery_attempts: int = 0) -> str:
    """Length means generation exhaustion, not necessarily a full context window."""
    if has_tool_calls:
        detail = "Generation limit reached during tool calls; no tools from this response were executed."
    elif not (content or "").strip():
        detail = "Generation limit reached before an answer was produced."
    else:
        detail = "Generation limit reached; the answer is incomplete."
    prompt = getattr(usage, "prompt_tokens", None) if usage else None
    completion = _completion_tokens(usage)
    counts = ""
    if isinstance(prompt, int) and completion is not None:
        counts = f" (prompt {prompt:,} tokens, completion {completion:,} tokens)"
    retried = (f"Pengy retried after {recovery_attempts} context reduction(s) without success."
               if recovery_attempts else "Pengy did not retry automatically.")
    message = (
        f"{detail} The provider reported finish_reason=length{counts}. "
        "This can mean an output-token cap or insufficient remaining context. "
        "Try a shorter conversation, a larger output allowance, or a reasoning budget "
        f"that leaves room for an answer. {retried}"
    )
    if (content or "").strip():
        message += f"\n\nPartial response (incomplete, not saved as an answer):\n{content}"
    return message


def _no_choices_help() -> str:
    """A 200 that carries no choices: the endpoint answered and produced nothing."""
    return (
        "The endpoint answered with no choices in the response, so there is no answer to "
        "deliver. Pengy retried once. This is the endpoint, not your request: the usual "
        "causes are a proxy that lost its upstream mid-generation, an engine that died "
        "while answering, or a model name the endpoint does not serve. "
        "Nothing was added to the chat."
    )


def _empty_reply_help(message, finish_reason: str | None, usage=None) -> str:
    """A 200 whose message has neither content nor tool calls.

    Names the causes that are actually observed, because "empty response" alone is
    not actionable.  The reasoning-budget case is documented in the field (BotTalk
    ff4f1c1f): a reasoning model whose whole output allowance goes to reasoning
    tokens answers with empty content and finish_reason=stop.
    """
    reasoning = (_get_msg_field(message, "reasoning_content")
                 or _get_msg_field(message, "reasoning"))
    completion = _completion_tokens(usage)
    counts = f" (completion {completion:,} tokens)" if completion is not None else ""
    lines = [
        f"The model returned an empty reply{counts}: no content and no tool calls, so "
        "the turn has no answer. Nothing was added to the chat.",
        "Usual causes: a content filter that wiped the answer; a proxy that lost its "
        "upstream mid-generation; a reasoning model that spent the whole output "
        "allowance on reasoning tokens.",
    ]
    if reasoning:
        lines.append("This reply carried reasoning text and no answer, which points at "
                     "the reasoning budget: raise output_token_limit, lower "
                     "reasoning_effort, or choose a non-reasoning model.")
    lines.append(f"The provider reported finish_reason={finish_reason or 'unset'}. "
                 "Pengy did not retry: an empty answer is the endpoint's shape, not a blip.")
    return " ".join(lines)


class GenerationLimitError(RuntimeError):
    """A truncated completion is a failed turn, never a completed answer."""

    kind = "truncated"
    exit_code = 1


class StreamInterruptedError(RuntimeError):
    """The stream dropped mid-reply, and the one retry dropped too.

    The partial answer already on screen is discarded as state and never
    persisted; this error tells the user the turn failed.
    """

    kind = "stream_interrupted"
    exit_code = 1


class EmptyResponseError(RuntimeError):
    """The endpoint answered 200 and produced nothing usable.

    Two shapes, one failure: no ``choices`` at all, and a choice whose message
    has neither content nor tool calls.  Both used to end the turn as a
    *completed answer* — the CLI exited 0 and the chat stored a blank assistant
    message, which the next turn reads back as something the model said.

    ``kind``/``exit_code`` let callers classify it without string matching.
    """

    kind = "empty"
    exit_code = 1


class CredentialError(RuntimeError):
    """The endpoint rejected us for missing or invalid credentials.

    Exists so every frontend (CLI, Web UI, GUI) can show Pengy's own
    configuration instructions instead of the raw SDK text — which tells users to
    set ``OPENAI_API_KEY`` and friends, environment variables Pengy never reads.

    ``kind``/``exit_code`` let callers classify it without string matching.
    """

    kind = "credentials"
    exit_code = 2


class ConfigError(RuntimeError):
    """A turn cannot be attempted until the user chooses something.

    Today that means one case: no model is selected.  Pengy's default endpoint is
    a local server, which ships no model of its own, so the alternative to saying
    this clearly is sending an empty ``model`` to the endpoint and showing the
    user whatever it says about that (Ollama: ``model "" not found``).
    """

    kind = "config"
    exit_code = 1


# Sentinel credentials for endpoints that need none.  The OpenAI SDK refuses to
# construct with an empty key -- "Missing credentials. Please pass an `api_key` …
# or set the `OPENAI_API_KEY` … environment variable" -- which is precisely the
# message that sends a local-server user chasing a variable Pengy never reads.
# Ollama, llama.cpp and vLLM accept any value; a hosted provider still rejects
# this one, and that rejection is translated into Pengy's own instructions by
# :func:`_translate_api_error`, so nothing is masked.
NO_KEY_PLACEHOLDER = "not-needed"

# Hosts that mean "a model server on this machine".
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "[::1]"}


def is_local_endpoint(base_url: str) -> bool:
    """True when *base_url* points at this machine."""
    try:
        host = urlparse(base_url).hostname or ""
    except ValueError:
        return False
    return host.lower() in _LOCAL_HOSTS or host.startswith("127.")


# Phrases the OpenAI SDK (and most OpenAI-compatible servers) use when a request
# cannot be authenticated.  Matched case-insensitively on the message text, in
# addition to status codes and exception class names, because SDK versions differ
# in which exception type they raise.
_CREDENTIAL_PHRASES = (
    "missing credentials",
    "no api key",
    "api key is required",
    "api_key is required",
    "api key must be set",
    "api_key client option must be set",
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "invalid authentication",
    "authentication failed",
    "unauthorized",
    "credentials not found",
    "you didn't provide an api key",
)

_CREDENTIAL_TYPE_NAMES = ("AuthenticationError", "PermissionDeniedError")


def _looks_like_credential_problem(exc: BaseException) -> bool:
    """Best-effort detection of an authentication/credential failure."""
    if getattr(exc, "status_code", None) in (401, 403):
        return True
    for klass in type(exc).__mro__:
        if klass.__name__ in _CREDENTIAL_TYPE_NAMES:
            return True
    text = str(exc).lower()
    return any(phrase in text for phrase in _CREDENTIAL_PHRASES)


def no_model_help(base_url: str) -> str:
    """The instructions a user needs when no model is selected.

    A local endpoint ships no model of its own (a fresh Ollama has an empty
    model list), so the useful answer is how to choose one -- not the endpoint's
    complaint about an empty model field.
    """
    return (
        f"No model is selected for {base_url}.\n"
        "\n"
        "Pengy's default endpoint is a local server, which has no model of its own:\n"
        "    pengy-cli /models               list the models this endpoint offers\n"
        "    pengy-cli /model <name>         select one\n"
        "    ollama pull <name>              (Ollama) download one first, if the list is empty\n"
        "  Or open Settings in the GUI / Web UI and use Fetch Models."
    )


def unreachable_help(base_url: str, detail: str = "") -> str:
    """What to say when the endpoint did not answer at all.

    With a local default this is the likeliest first-run failure, and the raw
    transport text ("Connection error.", or a URL and a socket error) does not
    tell a new user that the fix is to start their own server.
    """
    suffix = f" ({detail})" if detail else ""
    if is_local_endpoint(base_url):
        return (
            f"Nothing answered at {base_url}{suffix}.\n"
            "\n"
            "Is your local model server running?\n"
            "    ollama serve                    (Ollama) start the server, then: ollama pull <name>\n"
            "    pengy-cli /models               list the models it offers\n"
            "    pengy-cli /baseurl <url>        point Pengy at a different endpoint\n"
            "    pengy-cli /config               review the current settings"
        )
    return f"Could not reach {base_url}{suffix}. Check the endpoint with pengy-cli /baseurl <url>."


def credential_help(base_url: str) -> str:
    """The instructions a user actually needs when credentials are missing."""
    try:
        from pengy.core.config import get_config_dir

        config_path = get_config_dir() / "settings.json"
    except Exception:  # pragma: no cover - config is always importable
        config_path = "~/.config/pengy/settings.json"

    return (
        f"No API credentials are configured for {base_url}.\n"
        "\n"
        f"Configure Pengy (the CLI, Web UI and GUI all share {config_path}):\n"
        "    pengy-cli /apikey <your-key>    set the API key\n"
        "    pengy-cli /baseurl <url>        change the endpoint "
        "(a local Ollama/vLLM needs no key)\n"
        "    pengy-cli /model <name>         choose a model\n"
        "    pengy-cli /config               review the current settings\n"
        "  Or run pengy-web and open Settings (http://127.0.0.1:5000/settings).\n"
        "\n"
        "Note: Pengy reads credentials from its own settings file. OPENAI_API_KEY\n"
        "and similar environment variables are NOT used, whatever the API error says."
    )


def _translate_api_error(exc: BaseException, base_url: str) -> BaseException:
    """Return a friendlier exception for credential/connection failures, else ``exc``."""
    if isinstance(exc, (CredentialError, ConfigError)):
        return exc
    if isinstance(exc, APIConnectionError):
        # The endpoint never answered. Distinguish "your server is not running"
        # from "the network is down" so a local-first user gets told the former.
        return RuntimeError(unreachable_help(base_url, _connection_detail(exc)))
    if not _looks_like_credential_problem(exc):
        return exc
    return CredentialError(credential_help(base_url))


def _connection_detail(exc: BaseException) -> str:
    """A short human phrase for a connection failure, excluding SDK boilerplate."""
    text = str(exc).strip()
    if not text:
        return "connection failed"
    # "Connection error." is all the SDK gives; anything longer is worth showing.
    return text if len(text) < 200 else text[:197] + "..."


class LLMClient:
    """Client for interacting with OpenAI-compatible LLM APIs."""

    def __init__(self, base_url: str, api_key: str, model: str,
                 llm_timeout: float = 300.0):
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.llm_timeout = llm_timeout
        self._client = None
        # Set once this endpoint has answered a request.  It is what lets a
        # connection failure be read as "my server restarted" (retry it) rather
        # than "my URL is wrong" (say so immediately), and it survives
        # _reset_client() because that only rebuilds the HTTP client.
        self._endpoint_answered = False

    @property
    def client(self):
        if self._client is None:
            # A local endpoint needs no key, but the SDK refuses to construct
            # with an empty one -- raising "Missing credentials. Please pass an
            # `api_key` … or set the `OPENAI_API_KEY` … environment variable",
            # the exact message that sends a local-server user after a variable
            # Pengy never reads.  A hosted provider still rejects the sentinel,
            # and that rejection becomes Pengy's own instructions (see
            # _translate_api_error), so a real credentials problem is not hidden.
            key = self.api_key or NO_KEY_PLACEHOLDER
            self._client = OpenAI(
                base_url=self.base_url,
                api_key=key,
                timeout=self.llm_timeout,
                max_retries=0,
                default_headers={"api-key": key},
                # openai >= 3 transports over httpx2, which verifies against
                # the operating-system trust store by default — no frozen
                # certifi bundle, no explicit context needed. This is what
                # the truststore SSLContext used to achieve (it existed because
                # the 2.x SDK verified against a frozen certifi copy that kept
                # a revoked root trusting).
            )
        return self._client

    def _reset_client(self):
        self._client = None

    def _pause_after_transient(self, attempt: int, max_attempts: int, reason: str,
                               exc: BaseException,
                               cancel_fn: Callable[[], bool] | None,
                               accumulated_usage: dict):
        """Announce one transient-failure retry, sleep out, reset the pooled client.

        *attempt* is the number of retries already spent (0-based), so the ladder
        matches the 429/529 path: 1s, 2s, 4s.  *reason* is what the frontends
        label ("timeout", "server", "unreachable").  Yields the ``retrying``
        event, then the cancellation notice when the user cancels during the
        sleep; returns whether the caller should re-send the request.  Shared by
        the turn request and the context-summary request so every frontend sees
        one shape of event.
        """
        delay = _retry_delay(attempt, exc)
        message = exc.message if isinstance(exc, APIStatusError) else str(exc)
        yield {
            "type": "retrying",
            "reason": reason,
            "attempt": attempt + 1,
            "max_attempts": max_attempts,
            "delay_secs": round(delay, 1),
            "status_code": getattr(exc, "status_code", 0),
            "message": message or "Request failed",
        }
        try:
            _sleep_interruptible(delay, cancel_fn)
        except _Cancelled:
            yield {
                "type": "final_response",
                "content": "Request cancelled during backoff.",
                "message": None,
                "usage": accumulated_usage,
            }
            return False
        # The announced pause is over and the attempt is launching. Say so, or
        # every frontend keeps advertising "retrying in Xs" for the whole
        # (llm_timeout-bounded) in-flight attempt.
        yield {
            "type": "request_started",
            "stage": "turn",
            "attempt": attempt + 1,
        }
        self._reset_client()
        return True

    def _stream_request(self, request_kwargs: dict,
                        cancel_fn: Callable[[], bool] | None):
        """Run one streaming chat request; yield ``delta`` / ``reasoning_delta``
        events, return a completion.

        The return value is a real :class:`ChatCompletion` assembled from the
        chunk stream, so everything downstream (tool-call handling, the
        length/context checks, ``final_response``, usage accounting) runs the
        exact non-streaming code path -- streaming is only the transport.

        Failure policy (batch retries stay invisible, and nothing partial ever
        becomes state):
        * A failure before any text was shown raises to the caller, where the
          ordinary retry machinery treats it exactly like a non-streaming
          failure: nothing has been displayed, so the retry is invisible.
        * A failure after text was shown discards the partial answer (a
          ``stream_reset`` event -- the frontends clear their live bubble) and
          retries ONCE on a fresh connection. A second mid-stream failure
          raises :class:`StreamInterruptedError`; a partial reply is never
          returned as an answer and never persisted.
        """
        mid_stream_retry_used = False
        while True:
            content_parts: list[str] = []
            reasoning_parts: list[str] = []
            reasoning_details = None
            tool_calls: dict[int, dict] = {}
            finish_reason = None
            usage = None
            completion_id = ""
            completion_model = ""
            completion_created = 0
            emitted = False           # any delta handed to the frontend
            # Pending delta runs in arrival order: (event type, text). Reasoning
            # ("reasoning_delta") and content ("delta") share one queue so
            # coalescing cannot reorder them against each other.
            pending: list[tuple[str, str]] = []
            pending_chars = 0
            last_flush = time.monotonic()

            def _drain():
                runs: list[dict] = []
                for kind, chunk in pending:
                    if runs and runs[-1]["type"] == kind:
                        runs[-1]["text"] += chunk
                    else:
                        runs.append({"type": kind, "text": chunk})
                pending.clear()
                return runs
            stream_kwargs = dict(request_kwargs, stream=True,
                                 stream_options={"include_usage": True})
            try:
                try:
                    stream = self.client.chat.completions.create(**stream_kwargs)
                except APIStatusError as e:
                    # An endpoint that rejects stream_options (400) still
                    # streams; ask for usage only where the option is accepted.
                    if (getattr(e, "status_code", 0) == 400
                            and "stream_options" in str(e).lower()):
                        stream_kwargs.pop("stream_options", None)
                        stream = self.client.chat.completions.create(**stream_kwargs)
                    else:
                        raise
                # The endpoint is reachable and speaking our protocol (the
                # non-streaming path records this right after create()).
                self._endpoint_answered = True
                try:
                    for chunk in stream:
                        if cancel_fn and cancel_fn():
                            raise _Cancelled()
                        chunk_usage = getattr(chunk, "usage", None)
                        if chunk_usage is not None:
                            usage = chunk_usage
                        if not completion_id:
                            completion_id = getattr(chunk, "id", "") or ""
                            completion_model = getattr(chunk, "model", "") or ""
                            completion_created = getattr(chunk, "created", 0) or 0
                        choices = getattr(chunk, "choices", None) or []
                        if not choices:
                            continue
                        choice = choices[0]
                        if choice.finish_reason:
                            finish_reason = choice.finish_reason
                        delta = getattr(choice, "delta", None)
                        if delta is None:
                            continue
                        reasoning = _get_msg_field(delta, "reasoning_content")
                        if reasoning:
                            reasoning_parts.append(reasoning)
                            pending.append(("reasoning_delta", reasoning))
                            pending_chars += len(reasoning)
                        details = _get_msg_field(delta, "reasoning_details")
                        if details is not None:
                            reasoning_details = _accumulate_reasoning_details(
                                reasoning_details, details)
                        text = delta.content
                        if text:
                            content_parts.append(text)
                            pending.append(("delta", text))
                            pending_chars += len(text)
                        if pending and (pending_chars >= _STREAM_FLUSH_CHARS
                                        or time.monotonic() - last_flush >= _STREAM_FLUSH_SECS):
                            yield from _drain()
                            pending_chars = 0
                            last_flush = time.monotonic()
                            emitted = True
                        for tc_delta in getattr(delta, "tool_calls", None) or []:
                            idx = getattr(tc_delta, "index", 0) or 0
                            acc = tool_calls.setdefault(
                                idx, {"id": "", "type": "function",
                                      "name": "", "arguments": ""})
                            if getattr(tc_delta, "id", None) and not acc["id"]:
                                acc["id"] = tc_delta.id
                            if getattr(tc_delta, "type", None):
                                acc["type"] = tc_delta.type
                            fn = getattr(tc_delta, "function", None)
                            if fn is not None:
                                if getattr(fn, "name", None):
                                    acc["name"] += fn.name
                                if getattr(fn, "arguments", None):
                                    acc["arguments"] += fn.arguments
                finally:
                    close = getattr(stream, "close", None)
                    if callable(close):
                        close()
                if pending:
                    yield from _drain()
                    emitted = True
                break
            except _Cancelled:
                raise
            except Exception as exc:
                if not emitted:
                    # Nothing was shown: the retry loop outside treats this
                    # exactly like a non-streaming failure (invisible retry).
                    raise
                if mid_stream_retry_used:
                    raise StreamInterruptedError(
                        "The connection dropped mid-reply and the retry dropped too; "
                        "the partial answer was not saved.") from exc
                mid_stream_retry_used = True
                self._reset_client()
                yield {"type": "stream_reset", "reason": "interrupted",
                       "message": _STREAM_RESET_MESSAGE}
                continue

        message_kwargs: dict = {"role": "assistant",
                                "content": "".join(content_parts) or None}
        if reasoning_parts:
            message_kwargs["reasoning_content"] = "".join(reasoning_parts)
        if reasoning_details is not None:
            message_kwargs["reasoning_details"] = reasoning_details
        if tool_calls:
            message_kwargs["tool_calls"] = [
                ChatCompletionMessageToolCall(
                    id=acc["id"] or f"call_{idx}",
                    type=acc["type"] or "function",
                    function=Function(name=acc["name"], arguments=acc["arguments"]),
                )
                for idx, acc in sorted(tool_calls.items())
            ]
        return ChatCompletion(
            id=completion_id or "stream",
            created=completion_created or int(time.time()),
            model=completion_model or str(request_kwargs.get("model", "")),
            object="chat.completion",
            choices=[Choice(index=0, finish_reason=finish_reason or "stop",
                            message=ChatCompletionMessage(**message_kwargs))],
            usage=usage,
        )

    def chat(self, messages: list[dict], tool_confirmation: str = "none",
             reasoning_effort: str = "", preserve_reasoning: bool = False,
             cancel_fn: Callable[[], bool] | None = None,
             tool_context=None, model: str | None = None, *, chat_id: str = "",
             auto_context_recovery: bool = True, recovery_keep_turns: int = 3,
             output_token_limit: int = 0, output_token_parameter: str = "max_tokens",
             event_sink: Callable[[dict], None] | None = None,
             context_window: int = 0, context_windows: dict | None = None,
             context_window_auto: bool = False, compact_at_percent: int = 75,
             context_window_modes: dict | None = None,
             empty_reply_thinking_off: str = "", empty_reply_thinking_off_models: dict | None = None,
             timestamps_in_provider_view: str = "off",
             stream: bool = False):
        """
        Send a chat request and handle tool calls.
        Yields intermediate tool call info for UI updates.

        *tool_confirmation* is one of:
          "all"  – execute every tool without asking (YOLO)
          "safe" – auto-approve read-only tools; confirm write/execute
          "none" – confirm every tool call

        *model*, if given, overrides the client's default model for this
        request (used by per-tab model selection).

        *cancel_fn*, if given, is polled during retry backoff sleeps so the
        user can abort a long wait.  Return ``True`` to cancel.

        *event_sink*, if given, receives events emitted from inside the
        synchronous context-recovery summary calls (which cannot ``yield``:
        ``Recovery.reduce`` calls ``summarize`` synchronously) -- a
        ``request_started`` notice before each summary request and a
        ``retrying`` notice when one is retried.  It is invoked on the same
        thread as this generator, so a frontend's normal event path is safe
        to pass as the sink.

        *stream*, when true, requests server-sent events and emits ``delta``
        events (coalesced text chunks), ``reasoning_delta`` events for live
        thinking (coalesced the same way) and, on a mid-reply connection drop,
        a ``stream_reset`` event before retrying once. The answer itself is
        assembled into the ordinary completion shape, so persistence, tool
        calls and failure handling are unchanged; only the display is live.

        *timestamps_in_provider_view* is the ``timestamps_in_provider_view``
        setting ("off" | "tools" | "tools+user"): when not "off", the
        provider view renders ``[YYYY-MM-DD HH:MM:SS] `` from each message's
        stored ``ts`` onto tool (and optionally user) messages, so the model
        can reason about elapsed time between its own actions. The API
        default is "off"; the shipped frontends pass the setting, which
        defaults to "tools". Tool messages created by this loop are stamped
        at creation and carry the same ``ts`` on the yielded
        ``tool_result``/``question_result`` events, so frontends persist
        exactly what the model saw (one clock read per message).
        """
        current_messages = list(messages)
        # Request-only reductions: tool events and persisted chat retain full output.
        accumulated_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        # Once this endpoint rejects image input, don't reattach the same
        # images on subsequent tool rounds in this turn.
        image_input_rejected = images_rejected(self.base_url, model or self.model)
        image_rejection = _CACHED_IMAGE_NOTICE

        # Checked here rather than in each frontend so the CLI, GUI and Web UI
        # cannot disagree -- and because an empty model would otherwise be sent
        # to the endpoint, whose complaint about it is not an instruction.
        if not (model or self.model).strip():
            raise ConfigError(no_model_help(self.base_url))

        recovery = Recovery(current_messages, self.base_url, model or self.model,
                            chat_id=chat_id, enabled=auto_context_recovery,
                            keep_turns=recovery_keep_turns)
        output_token_parameter = output_token_parameter if isinstance(output_token_parameter, str) else ""
        if output_token_parameter not in ("max_tokens", "max_completion_tokens"):
            raise ConfigError("output_token_parameter must be max_tokens or max_completion_tokens")

        selected_model = model or self.model
        window = window_cache.resolve(self.base_url, selected_model, self.api_key,
            context_window, context_windows, context_window_auto, auto_context_recovery, context_window_modes)
        if not isinstance(compact_at_percent, int) or isinstance(compact_at_percent, bool) or not 1 <= compact_at_percent <= 100:
            raise ConfigError("compact_at_percent must be between 1 and 100")
        if window and not window["input_only"] and output_token_limit >= window["tokens"]:
            raise ConfigError("output_token_limit must be smaller than the combined context_window")
        thinking_off = (empty_reply_thinking_off_models or {}).get(selected_model, empty_reply_thinking_off)
        if thinking_off not in ("", "reasoning_effort", "enable_thinking"):
            raise ConfigError("empty_reply_thinking_off must be empty, reasoning_effort, or enable_thinking")
        pressure_key = json.dumps([self.base_url.rstrip('/'), selected_model, chat_id]) if chat_id else ""
        pressure = Pressure.load(pressure_key, current_messages, identity(recovery.state), window["tokens"] if window else 0)
        auto_cap_route = (self.base_url.rstrip('/'), selected_model)
        auto_cap_suppressed = auto_cap_route in _REJECTED_OUTPUT_CAPS
        proactive_commits, proactive_failed, long_length_retried, thinking_disabled = 0, False, False, False

        # One wall-clock grace for every summary call in this turn's recovery
        # (see _RETRY_CHAIN_GRACE_SECS).
        summary_chain_started: list = []

        def summarize(source):
            if cancel_fn and cancel_fn(): raise _Cancelled()
            summary_kwargs = {
                "model": model or self.model,
                "messages": [{"role": "system", "content": SUMMARY_PROMPT},
                             {"role": "user", "content": source}],
                output_token_parameter: _SUMMARY_MAX_TOKENS,
            }
            _apply_thinking_off(summary_kwargs, thinking_off)
            summary_retries = 0
            summary_chain = None
            # The summary is part of this turn, so a provider timeout gets the
            # same retry budget here as the turn request itself -- a big
            # conversation's prefill is exactly what blows llm_timeout on a slow
            # engine, and losing the turn there is the worst place to lose it.
            # Events go through *event_sink* (a yield is impossible: Recovery
            # calls summarize() synchronously), so the summary calls and their
            # retries are visible live instead of silent for minutes.
            while True:
                if cancel_fn and cancel_fn():
                    raise _Cancelled()
                if event_sink:
                    event_sink({"type": "request_started", "stage": "summary",
                                "attempt": summary_retries + 1})
                try:
                    reply = self.client.chat.completions.create(**summary_kwargs)
                    self._endpoint_answered = True
                    break
                except (APITimeoutError, APIConnectionError, APIStatusError) as exc:
                    transient = _transient_retry(exc, self._endpoint_answered)
                    if transient is None or summary_retries >= transient[0] \
                            or not _retry_chain_open(summary_chain_started):
                        reported = _chain_failure(summary_chain, exc)
                        if isinstance(reported, APIStatusError):
                            raise RuntimeError("Context summary request failed; original history retained. " + str(reported)) from reported
                        raise _translate_api_error(reported, self.base_url) from reported
                    delay = _retry_delay(summary_retries, exc)
                    if event_sink:
                        event_sink({
                            "type": "retrying",
                            "reason": transient[1],
                            "attempt": summary_retries + 1,
                            "max_attempts": transient[0],
                            "delay_secs": round(delay, 1),
                            "status_code": getattr(exc, "status_code", 0),
                            "message": "Context summary failed; retrying",
                        })
                    summary_retries += 1
                    summary_chain = summary_chain or exc
                    _sleep_interruptible(delay, cancel_fn)
                    self._reset_client()
            if reply.usage:
                for key in accumulated_usage:
                    accumulated_usage[key] += getattr(reply.usage, key, 0) or 0
            if cancel_fn and cancel_fn(): raise _Cancelled()
            summary_choices = getattr(reply, "choices", None) or []
            if not summary_choices:
                raise RuntimeError("Context summary request returned no choices; original history retained.")
            choice = summary_choices[0]
            summary_text = (choice.message.content or "").strip()
            # A checkpoint cut off at the allowance is still usable history: a
            # truncated summary beats discarding the whole transcript and paying
            # for the same prompt again. Only an empty or tool-calling reply is
            # a real failure.
            usable = (choice.finish_reason == "stop"
                      or (choice.finish_reason == "length" and len(summary_text) >= _MIN_SUMMARY_CHARS))
            if choice.message.tool_calls or not usable:
                raise RuntimeError("Context summary was incomplete; original history retained. Try a new chat or adjust the provider's reasoning/output budget.")
            return summary_text

        while True:
            # A validated provider-only reduction persists across tool rounds.
            request_messages = _provider_view(
                recovery.apply(current_messages), model or self.model,
                timestamps=timestamps_in_provider_view)
            image_input_rejected = image_input_rejected or images_rejected(self.base_url, model or self.model)
            if image_input_rejected:
                request_messages = [dict(msg) for msg in request_messages]
                _suppress_images(request_messages, image_rejection)
            if (auto_context_recovery and window and not proactive_failed
                    and proactive_commits < 2 and recovery.attempts < 2):
                threshold, hard = budgets(window["tokens"], compact_at_percent, output_token_limit, window["input_only"])
                estimate = pressure.estimate(input_chars(request_messages, _tools_mod.TOOLS))
                if pressure.should_compact(estimate, threshold, hard):
                    try:
                        event = recovery.reduce(current_messages, summarize, proactive=True)
                    except _Cancelled: raise
                    except Exception: event = None
                    if event:
                        proactive_commits += 1
                        event["reason"] = "proactive"
                        event["message"] = f"Compacting before the window fills — {event['chars_removed']:,} fewer characters. Full history retained."
                        yield event
                        request_messages = _provider_view(recovery.apply(current_messages), selected_model, timestamps=timestamps_in_provider_view)
                        if image_input_rejected: _suppress_images(request_messages, image_rejection)
                        pressure.compacted(pressure.estimate(input_chars(request_messages, _tools_mod.TOOLS)), threshold)
                    else: proactive_failed = True
            context_retries = 0
            rate_retries = 0
            transient_retries = 0
            # The failure that started this retry chain.  Reported when a retry
            # itself fails with nothing more informative, so the retries never
            # change what the user is told about the failure they care about.
            chain_error = None
            # Shared wall-clock grace for every retry path below (see
            # _RETRY_CHAIN_GRACE_SECS). An admitted request retains its own
            # per-attempt timeout.
            retry_chain_started: list = []
            # ── API call with backoff: 429/529, timeouts, 5xx, dropped routes ──
            while True:
                if cancel_fn and cancel_fn():
                    raise _Cancelled()
                try:
                    derived_cap_sent = False
                    request_kwargs = {
                        "model": model or self.model,
                        "messages": request_messages,
                        "tools": _tools_mod.TOOLS,
                        "tool_choice": "auto",
                    }
                    if reasoning_effort:
                        request_kwargs["reasoning_effort"] = reasoning_effort
                    if output_token_limit > 0:
                        request_kwargs[output_token_parameter] = output_token_limit
                    elif window and not window["input_only"] and not auto_cap_suppressed:
                        # Derive the allowance instead of omitting it: a hard-wall
                        # engine clamps an absent cap to whatever is left, which is
                        # how a 262 K prompt came back as a 25-token "answer".
                        room = _answer_room(window["tokens"], pressure.estimate(
                            input_chars(request_messages, _tools_mod.TOOLS)))
                        if room:
                            request_kwargs[output_token_parameter] = room
                            derived_cap_sent = True
                    if thinking_disabled: _apply_thinking_off(request_kwargs, thinking_off)
                    request_started = time.perf_counter()
                    if stream:
                        # Transport option only: the assembled completion below
                        # is the non-streaming shape, so every check that
                        # follows runs identically either way.
                        response = yield from self._stream_request(request_kwargs, cancel_fn)
                    else:
                        response = self.client.chat.completions.create(**request_kwargs)
                    if auto_context_recovery and window:
                        pressure.record(input_chars(request_kwargs["messages"], request_kwargs["tools"]),
                                        getattr(response.usage, "prompt_tokens", None))
                        pressure.save(pressure_key, current_messages, identity(recovery.state))
                    # The endpoint is reachable and speaking our protocol. From
                    # here on, a connection failure means it went away mid-work.
                    self._endpoint_answered = True
                    request_seconds = time.perf_counter() - request_started
                    # A 200 with no choices is the shape a proxy answers when it
                    # loses its upstream mid-generation, so it gets one retry (the
                    # 500 reasoning: ride out a blip, do not pay three full-cost
                    # attempts for a deterministic answer).  Python used to raise
                    # IndexError here -- "list index out of range" -- where Rust and
                    # C++ already said "No choices in API response".
                    choices = getattr(response, "choices", None) or []
                    if not choices:
                        if transient_retries < _MAX_EMPTY_RETRIES and _retry_chain_open(retry_chain_started):
                            notice = RuntimeError(_no_choices_help())
                            if not (yield from self._pause_after_transient(
                                    transient_retries, _MAX_EMPTY_RETRIES, "empty",
                                    notice, cancel_fn, accumulated_usage)):
                                return
                            transient_retries += 1
                            continue
                        self._reset_client()
                        raise EmptyResponseError(_no_choices_help())
                    choice = choices[0]
                    short_or_empty = _length_suggests_context_pressure(choice, response.usage, output_token_limit)
                    extra_long = (choice.finish_reason == "length" and not short_or_empty
                                  and output_token_limit == 0 and not long_length_retried)
                    if short_or_empty or extra_long:
                        if extra_long: long_length_retried = True
                        if response.usage:
                            for key in accumulated_usage:
                                accumulated_usage[key] += getattr(response.usage, key, 0) or 0
                        # The truncated reply is discarded unexecuted; a retry
                        # regenerates it against a smaller provider view.
                        event = recovery.reduce(current_messages, summarize)
                        if event:
                            yield event
                            request_messages = recovery.apply(current_messages)
                            if image_input_rejected:
                                _suppress_images(request_messages, image_rejection)
                            request_messages = _provider_view(request_messages, model or self.model, timestamps=timestamps_in_provider_view)
                            continue
                        raise GenerationLimitError(_generation_limit_message(
                            choice.message.content, bool(choice.message.tool_calls),
                            response.usage, recovery.attempts))
                    break  # success — exit retry loop
                except APIStatusError as e:
                    # Image recovery edits this provider request only; stored
                    # history and tool/reasoning continuation state stay intact.
                    if (not _is_context_limit_error(e)
                            and _has_image_url_parts(request_messages)
                            and _is_image_input_error(e)):
                        image_input_rejected = True
                        remember_image_rejection(self.base_url, model or self.model)
                        image_rejection = _image_rejection_notice(e)
                        request_messages = [dict(msg) for msg in request_messages]
                        _suppress_images(request_messages, image_rejection)
                        continue  # retry once; no image parts remain in this request

                    if _is_context_limit_error(e):
                        selected_mode = (context_window_modes or {}).get(selected_model)
                        discovery_on = selected_mode == "auto" or (selected_mode != "off" and context_window_auto and not context_window and selected_model not in (context_windows or {}))
                        if auto_context_recovery and discovery_on:
                            discovered = window_cache.remember_error(self.base_url, selected_model, str(e))
                            if discovered: window = discovered; pressure.set_window(window["tokens"])
                        if auto_context_recovery:
                            event = recovery.reduce(current_messages, summarize)
                            if event:
                                yield event
                                request_messages = recovery.apply(current_messages)
                                if image_input_rejected:
                                    _suppress_images(request_messages, image_rejection)
                                request_messages = _provider_view(request_messages, model or self.model, timestamps=timestamps_in_provider_view)
                                continue
                            raise RuntimeError("Model context limit reached; could not fit the protected task after bounded recovery. Full history retained; try a shorter request or a new chat.") from e
                        if context_retries < _MAX_CONTEXT_RETRIES:
                            compacted = _compact_tool_result(
                                request_messages, 1 if context_retries == 0 else 2)
                            if compacted is not None:
                                request_messages, saved = compacted
                                context_retries += 1
                                yield {
                                    "type": "context_compacted",
                                    "attempt": context_retries,
                                    "max_attempts": _MAX_CONTEXT_RETRIES,
                                    "chars_removed": saved,
                                }
                                continue
                        raise RuntimeError(
                            "Model context limit reached; could not fit this request after "
                            f"{context_retries} tool-output reductions. The full tool outputs "
                            "remain in chat history. Try a shorter request or a larger-context model."
                        ) from e
                    if (derived_cap_sent and not auto_cap_suppressed
                            and _is_output_parameter_error(e, output_token_parameter)):
                        # The route refuses the allowance parameter itself. Drop the
                        # derived one and retry instead of failing the turn; it is
                        # remembered for this route so no later request pays for it.
                        auto_cap_suppressed = True
                        _REJECTED_OUTPUT_CAPS.add(auto_cap_route)
                        continue
                    transient = _transient_retry(e, self._endpoint_answered)
                    if transient is not None:
                        # The endpoint answered, saying it is not available right
                        # now: 408/504 (out of time), 502/503 (proxy/upstream
                        # gone), or 500 (one attempt, since a 500 is often the
                        # request's fault).  Same ladder as 429/529.
                        budget, reason = transient
                        if transient_retries >= budget or not _retry_chain_open(retry_chain_started):
                            self._reset_client()
                            raise _translate_api_error(_chain_failure(chain_error, e),
                                                       self.base_url) from e
                        chain_error = chain_error or e
                        if not (yield from self._pause_after_transient(
                                transient_retries, budget, reason, e,
                                cancel_fn, accumulated_usage)):
                            return
                        transient_retries += 1
                        continue
                    if e.status_code not in _RETRYABLE_STATUSES or rate_retries >= _MAX_RETRIES \
                            or not _retry_chain_open(retry_chain_started):
                        self._reset_client()
                        # 401/403 → tell the user how to configure Pengy instead
                        # of surfacing the SDK's misleading env-var advice.
                        raise _translate_api_error(e, self.base_url) from e
                    # 429 / 529 — backoff and retry
                    headers = getattr(e.response, "headers", {}) if e.response is not None else {}
                    ra = _retry_after_delay(e.status_code, headers)
                    delay = _backoff_delay(rate_retries, ra)
                    rate_retries += 1
                    yield {
                        "type": "retrying",
                        "attempt": rate_retries,
                        "max_attempts": _MAX_RETRIES,
                        "delay_secs": round(delay, 1),
                        "status_code": e.status_code,
                        "message": e.message or str(e),
                    }
                    try:
                        _sleep_interruptible(delay, cancel_fn)
                    except _Cancelled:
                        yield {
                            "type": "final_response",
                            "content": "Request cancelled during backoff.",
                            "message": None,
                            "usage": accumulated_usage,
                        }
                        return
                    # The announced pause is over and the attempt is launching
                    # (see _pause_after_transient).
                    yield {
                        "type": "request_started",
                        "stage": "turn",
                        "attempt": rate_retries,
                    }
                    self._reset_client()
                except APITimeoutError as e:
                    # The SDK's own deadline (llm_timeout) elapsed with no answer
                    # at all.  This is the failure a retry actually fixes -- a busy
                    # or single-slot endpoint usually answers on the next attempt.
                    # Once the budget is spent the user gets the ordinary timeout
                    # message, unchanged.
                    budget, reason = _transient_retry(e, self._endpoint_answered)
                    if transient_retries >= budget or not _retry_chain_open(retry_chain_started):
                        self._reset_client()
                        raise _translate_api_error(_chain_failure(chain_error, e),
                                                   self.base_url) from e
                    chain_error = chain_error or e
                    if not (yield from self._pause_after_transient(
                            transient_retries, budget, reason, e,
                            cancel_fn, accumulated_usage)):
                        return
                    transient_retries += 1
                    continue
                except APIConnectionError as e:
                    # Refused / DNS / TLS.  Gated on the endpoint having answered
                    # before: mid-task that means a restart or a dropped route and
                    # is worth seconds, not a verdict.  On first contact it means
                    # the endpoint is not there at all, and the "is your server
                    # running?" help must arrive immediately, not after three
                    # waits.  These failures are instant, so the retries are cheap.
                    transient = _transient_retry(e, self._endpoint_answered)
                    if transient is None:
                        self._reset_client()
                        raise _translate_api_error(_chain_failure(chain_error, e),
                                                   self.base_url) from e
                    budget, reason = transient
                    if transient_retries >= budget or not _retry_chain_open(retry_chain_started):
                        self._reset_client()
                        raise _translate_api_error(_chain_failure(chain_error, e),
                                                   self.base_url) from e
                    chain_error = chain_error or e
                    if not (yield from self._pause_after_transient(
                            transient_retries, budget, reason, e,
                            cancel_fn, accumulated_usage)):
                        return
                    transient_retries += 1
                    continue
                except _Cancelled:
                    yield {
                        "type": "final_response", "content": "Request cancelled.",
                        "message": None, "usage": accumulated_usage,
                    }
                    return
                except Exception as exc:
                    self._reset_client()
                    raise _translate_api_error(_chain_failure(chain_error, exc),
                                               self.base_url) from exc

            # Accumulate token usage across all calls in this turn
            if response.usage:
                accumulated_usage["prompt_tokens"] += response.usage.prompt_tokens
                accumulated_usage["completion_tokens"] += response.usage.completion_tokens
                accumulated_usage["total_tokens"] += response.usage.total_tokens

            choice = response.choices[0]
            assistant_msg = choice.message
            # Check before history/events/tools: even valid-looking arguments
            # may belong to an incomplete tool-call sequence. Do not retry a
            # generation cap as though it proved context overflow.
            if choice.finish_reason == "length":
                raise GenerationLimitError(_generation_limit_message(
                    assistant_msg.content, bool(assistant_msg.tool_calls),
                    response.usage, recovery.attempts))
            if (choice.finish_reason == "stop" and not assistant_msg.tool_calls
                    and not (assistant_msg.content or "").strip() and not thinking_disabled and thinking_off
                    and any(str(getattr(assistant_msg, k, "") or "").strip() for k in ("reasoning", "reasoning_content"))):
                thinking_disabled = True
                yield {"type":"retrying", "reason":"empty", "attempt":1, "max_attempts":1,
                       "delay_secs":0.0, "status_code":200, "message":"Reasoning-only empty reply; retrying once with thinking off"}
                yield {"type":"request_started", "stage":"turn", "attempt":2}
                continue
            serialized = _serialize_assistant_message(assistant_msg, preserve_reasoning)
            current_messages.append(serialized)

            if assistant_msg.tool_calls:
                yield {"type": "assistant_tool_calls", "message": serialized}

                for tool_call in assistant_msg.tool_calls:
                    tool_name = tool_call.function.name
                    # Malformed JSON is kept (not replaced by {}) so the tool
                    # layer can tell the model its call didn't parse.
                    tool_args = parse_raw_arguments(tool_call.function.arguments)

                    # ask_user_question is a special harness-level tool — it always
                    # pauses for user input regardless of tool_confirmation mode.
                    if tool_name == "ask_user_question":
                        tool_args, arg_error = _tools_mod.validate_question_arguments(tool_args)
                        if arg_error:
                            # Stamp at creation; the event carries the same ts
                            # so frontends persist exactly what the model saw.
                            ts = now_ts()
                            current_messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "content": arg_error,
                                "ts": ts,
                            })
                            yield {
                                "type": "tool_result",
                                "tool_call_id": tool_call.id,
                                "name": tool_name,
                                "args": tool_args,
                                "content": arg_error,
                                "ts": ts,
                                "declined": False,
                            }
                            continue
                        questions = tool_args["questions"]
                        response = yield {
                            "type": "question_request",
                            "name": tool_name,
                            "args": tool_args,
                            "tool_call_id": tool_call.id,
                            "questions": questions,
                            # Running turn usage so the UI can tick the token
                            # count before the turn ends (see final_response).
                            # Copied: the accumulator is mutated in place on the
                            # next round, so a retained reference would drift.
                            "usage": dict(accumulated_usage),
                        }
                        if response and response.get("answered"):
                            answers = response.get("answers", [])
                            result_text = _format_question_answers(questions, answers)
                            ts = now_ts()
                            current_messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "content": result_text,
                                "ts": ts,
                            })
                            yield {
                                "type": "question_result",
                                "tool_call_id": tool_call.id,
                                "name": tool_name,
                                "content": result_text,
                                "ts": ts,
                            }
                        else:
                            # A headless run (no one to ask) is not a refusal:
                            # tell the model to decide and say what it assumed.
                            unanswered = (NO_USER_ANSWER if response and response.get("unavailable")
                                          else "User cancelled the question.")
                            ts = now_ts()
                            current_messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "content": unanswered,
                                "ts": ts,
                            })
                            yield {
                                "type": "tool_result",
                                "tool_call_id": tool_call.id,
                                "name": tool_name,
                                "args": tool_args,
                                "content": unanswered,
                                "ts": ts,
                                "declined": True,
                            }
                        continue

                    # Auto-approve based on tool_confirmation mode
                    skip_confirm = (
                        tool_confirmation == "all"
                        or (tool_confirmation == "safe" and _tools_mod.is_readonly_tool(tool_name))
                    )

                    if skip_confirm:
                        yield {"type": "tool_request", "name": tool_name,
                               "args": tool_args, "tool_call_id": tool_call.id,
                               "usage": dict(accumulated_usage)}
                        result = _run_tool(tool_name, tool_args, tool_context)
                        ts = now_ts()
                        current_messages.append({
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": result,
                            "ts": ts,
                        })
                        yield {"type": "tool_result", "tool_call_id": tool_call.id,
                               "name": tool_name, "args": tool_args,
                               "content": result, "ts": ts, "declined": False}
                    else:
                        confirm = yield {"type": "tool_request", "name": tool_name,
                                         "args": tool_args, "tool_call_id": tool_call.id,
                                         "usage": dict(accumulated_usage)}
                        if confirm and confirm.get("confirmed"):
                            result = _run_tool(tool_name, tool_args, tool_context)
                            ts = now_ts()
                            current_messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "content": result,
                                "ts": ts,
                            })
                            yield {"type": "tool_result", "tool_call_id": tool_call.id,
                                   "name": tool_name, "args": tool_args,
                                   "content": result, "ts": ts, "declined": False}
                        else:
                            # A headless run (cron, script, CI) has nobody to ask.
                            # "Declined by user" reads as a refusal and stopped the
                            # whole run with nothing done; say what is actually true.
                            declined_msg = (NO_USER_CONFIRM if confirm and confirm.get("unavailable")
                                            else "Tool execution was declined by user.")
                            ts = now_ts()
                            current_messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "content": declined_msg,
                                "ts": ts,
                            })
                            yield {"type": "tool_result", "tool_call_id": tool_call.id,
                                   "name": tool_name, "args": tool_args,
                                   "content": declined_msg, "ts": ts, "declined": True}

                # read_image parks its picture on the tool context because a
                # role:"tool" message only accepts string content on
                # OpenAI-compatible APIs.  Attach anything queued as a follow-up
                # user message — after the loop, so every tool_call keeps its
                # matching tool message immediately behind the assistant one.
                pending_images = _tools_mod.take_pending_images(tool_context)
                if pending_images:
                    parts = []
                    for image in pending_images:
                        parts.append({
                            "type": "text",
                            "text": f"Image loaded by read_image: {image['path']}",
                        })
                        parts.append({
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{image['mime']};base64,{image['b64']}",
                            },
                        })
                    current_messages.append({"role": "user", "content": parts})
            else:
                # An empty answer is not an answer.  It used to end the turn as a
                # completed reply: the CLI exited 0 and the chat stored a blank
                # assistant message that the next turn reads back as something the
                # model said.  Report it as the provider anomaly it is, so an
                # unattended run fails loudly instead of quietly.
                if not (assistant_msg.content or "").strip():
                    help_text = _empty_reply_help(assistant_msg, choice.finish_reason, response.usage)
                    if thinking_disabled:
                        help_text = help_text.replace("Pengy did not retry", "Pengy retried once with thinking off but still received no answer")
                    raise EmptyResponseError(help_text)
                yield {"type": "final_response", "content": assistant_msg.content,
                       "message": _serialize_assistant_message(assistant_msg, preserve_reasoning),
                       "usage": accumulated_usage,
                       "tokens_per_second": _response_tokens_per_second(response.usage, request_seconds)}
                break
