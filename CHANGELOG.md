# Changelog

## v1.18.5 — 2026-12-27

- **The Qt `ask_user_question` dialog now has the web/CLI free-text "Other" choice.** `QuestionDialog` in `pengy/ui/main_window.py` adds an Other radio plus text field per question; typing selects it, it defaults checked when options are empty, `_on_submit()` uses the trimmed field text, and `_show_question_dialog()` treats all-blank answers as cancel. Tests in `tests/test_tabs.py`.
- **The Python CLI accepts a free-text answer and `c` cancels at `ask_user_question`.** `_handle_question()` in `pengy/cli/main.py` keeps `1..N` option selection, adds `c` cancel, accepts any other nonempty text as the free-text "Other" answer, re-asks on blank/out-of-range input, and accepts text when a question has no options. Tests: PTY free-text, zero-option, and `c`-cancel cases in `tests/test_cli_queue.py`.

## v1.18.4 — 2026-12-25

- **A previous turn's settled markdown never leaks into the next turn's streaming bubble.** `ChatView._render_streaming()` cached the settled-markdown prefix HTML across turns and never cleared it on bubble start, `stream_discard`, `stream_mark_incomplete` or `clear()`: whenever `committed` was empty — the whole thinking phase, and the first paragraph before a blank line, heading or fence settles — the render still returned the previous turn's cached HTML beneath the live reasoning card. The cache is now cleared on every bubble-lifecycle transition (`stream_append`/`stream_append_reasoning` on a new bubble, `stream_discard`, `stream_mark_incomplete`, `clear`), and the cached HTML is emitted only when `committed` is non-empty.
- **Dragging the scrollbar thumb no longer fights the stream.** `QScrollBar` emits `actionTriggered(SliderMove)` on every mouse move during a thumb drag; `_on_scroll_action()` did not ignore it and called `endDrag()` on the first pixel of movement, so the 120 ms streaming flushes rebuilt the document and reset the scrollbar mid-drag. `SliderMove` is now ignored in `_on_scroll_action()`, `_apply_anchor()` forces layout and clamps the anchor position (a live reasoning card auto-collapsing shrinks the document, and an unclamped `setPosition()` fails and leaves the cursor at 0), and `_note_user_scroll()` compares against `min(maximum, bottomValue())` so follow mode re-attaches at the real end.
- **Tests:** `tests/test_streaming_ui.py` — `test_previous_turn_committed_html_does_not_leak_into_next_stream` and `test_slider_move_during_thumb_drag_keeps_deferring_renders`.

## v1.18.3 — 2026-12-24

- **A reasoning-only assistant message keeps its reasoning card — live and on reload.** A tool-call round writes no narration, so the persisted assistant message has `content: ""` plus `reasoning_content` plus `tool_calls`. `ChatView.append_message()` skipped the message for empty content (and the live `assistant_tool_calls` path and the tab reload path did the same), so the thinking card streamed, auto-collapsed when the round completed, and then vanished — the transcript showed a run of tool cards with no thinking between them. The message is now appended when it has content *or* reasoning, and only a message with neither is blank.

- **A streaming flush no longer makes the output window flash or stall above the live text.** `setHtml()` resets the vertical bar to the top and leaves its range on a guess until Qt's lazy layout has finished; `_settle()` trusted `bar.maximum()`, so every 120 ms flush painted the window at a stale position (in the Qt6 build: two full-window paints per flush at two scroll positions, and the view left short of the end). `_render()` now lays the document out and puts the bar on the real end (`documentSize().height() - viewport().height()`) before returning, and `_settle()` / `_note_user_scroll()` use the same value. Tests: `test_reasoning_only_message_keeps_its_card`, `test_stream_flush_lands_on_the_true_end` (both fail on the previous code).

## v1.18.2 — 2026-12-23

- **Docs correction: the v1.18.0 streaming notes said Rust and C++ still sent batched requests.** They did not — `PengyR` (`8bfe672`, 15:28 EST) and `PengyCPP` (`ce217d5`, 15:47 EST) ported the same transport, failure policy and frontends the same day the Python commit (`d5940b1`, 15:10 EST) landed, and all three editions are tagged v1.18.0 and v1.18.1. Fixed the v1.18.0 changelog wording and `spec.md`'s "Streaming transport" conformance line (it said required for the Python edition only). The cross-edition work also aligned `llm_timeout` under streaming — total wall clock per attempt in batch mode, the longest silence between chunks when streaming — in Rust and C++, and added the failure-policy streaming tests there (`tests/streaming.rs` in PengyR, new cases in `tests.cpp` in PengyCPP).

## v1.18.1 — 2026-12-23

- **A Halogen prompt-over-HALOGEN_CTX 400 is recognised as a context limit, so recovery runs instead of surfacing the raw error.** peonist-ai/halogen-flash-server answers a prompt over the context with a 400 whose error has `code: null` and `type: "invalid_request_error"` — only the message says the overflow: "the prompt does not fit: it is 578334 tokens and the context is 262144, 316190 tokens over. Shorten the prompt, or raise the context (HALOGEN_CTX, and HALOGEN_ROPE_YARN for more than the native 262144)." (its `/v1/messages` route says "prompt is too long: N tokens > M maximum"). Neither wording was in `_CONTEXT_ERROR_PHRASES`, so the 400 was a generic non-retryable error: the reactive block (summarise / tool-output compaction, up to `_MAX_CONTEXT_RETRIES`) was skipped and the raw Halogen text passed through `_translate_api_error` to the user. Added `"prompt does not fit"` and `"prompt is too long"` to the phrase list. The sibling `max_tokens ... does not fit` 400 is deliberately NOT matched — the prompt itself fits, and compacting history would lose context for nothing. Tests: `test_halogen_prompt_overflow_is_recognized` (both Halogen wordings and the Anthropic-route message recognised; the budget error is not).

## v1.18.0 — 2026-12-22

- **Replies stream by default — the 1.0 batching assumption retired.** Pengy was designed batched: one request, the whole reply at once, no incremental state anywhere. That was a bet on simplicity, and it was the right call for the first 17 minor versions. This release makes streaming the default transport (Python edition first; Rust and C++ ported the same contract the same day) without giving up what batching bought: **deltas are view events, never state.** `LLMClient.chat(stream=True)` requests an SSE completion and reassembles the chunks into the ordinary `ChatCompletion` (content, `reasoning_content`/`reasoning_details`, tool-call fragments keyed by index, `finish_reason`, usage) — so the length/context checks, the tool loop, retries, and persistence run the non-streaming code path unchanged. A partial reply is never written to the chat, never executed as a tool call, and never sent back to the provider; only the assembled `final_response` / `assistant_tool_calls` events are persisted.

  The failure policy is the interesting part. A failure *before* the first delta is shown is an ordinary failure — the existing retry ladder retries it invisibly, exactly like batch. A failure *after* deltas were shown discards the partial answer (`stream_reset`: the frontends clear their live bubble), resets the HTTP client and retries **once** on a fresh connection; if that retry drops too, the turn fails with `StreamInterruptedError` and nothing partial is saved. Text and reasoning deltas are coalesced (64 chars / 0.05 s, one arrival-ordered queue); `stream_options.include_usage` is requested and an endpoint that rejects it with a 400 is retried once without it; tool-call name/argument fragments stay buffered until the call parses. `stream: false` restores batched requests exactly.

  **All three interfaces render live.** The shared rule is `pengy/core/stream_markdown.py::stream_markdown_prefix()` — settled blocks (blank line outside a fence, closing fence line, end of an ATX heading) render as markdown once and are cached; the growing tail renders as escaped plain text, so a half-typed construct (open fence, `**half a bold span`, a table header without its separator) is never shown formatted. That is what keeps a live reply from flashing — the failure mode that made the earlier GUI streaming attempt unusable. The desktop paints into a live bubble on a 120 ms flush timer (≤ ~8 renders/s) and replaces it in one markdown render at `final_response`; the CLI paints into a `rich` `Live` region — pretty TTY only, `--output json|raw|silent` and piped runs stay batched — and swaps the region for the same final `Panel` the batch path prints (no double print); the web worker adds state-based `delta` (`tail`, plus the rendered settled prefix only when it changed — self-contained state, so a reconnecting browser rebuilds the bubble from any one event) and `reasoning_delta` SSE events. Live reasoning uses the ordinary collapsible reasoning card, expanded while it generates and auto-collapsed once answer text starts; a manual click overrides the auto state for the rest of the turn. The web UI gained the collapsible reasoning card it never had: `final_response`, `assistant_message` and page-reload renders of messages carrying `reasoning_content` now include it, collapsed with a first-line preview, alongside a live reasoning card while streaming.

  **Setting:** `stream` (default `true`), in Settings → UI as "Stream replies as they arrive"; the same switch gates the desktop, CLI and web. `llm_timeout` keeps its value and its meaning per mode: total wall clock per attempt for a batch request, the longest silence between chunks for a streamed one.

  **Docs:** `spec.md`'s founding "Non-streaming" design decision is rewritten as "Streaming by default, batch as fallback"; a new "Streaming transport (v1.18.0)" contract section documents the wire behaviour; the timeout wording, message-flow diagram, SSE event table, settings-dialog UI tab, web rendering table and CLI rendering list are updated to match. `README.md`, `docs/configuration.md`, `docs/faq.md` and `docs/api-compatibility.md` gain the setting and the streaming note. Version is `1.18.0` in all three editions (Rust and C++ followed within the hour; `PengyR` and `PengyCPP` each carry the same streaming contract).

  **Tests:** `tests/test_streaming.py` (scripted SSE server: concatenation, coalescing, tool-call fragment assembly, mid-reply drop → reset → one retry, double drop → `StreamInterruptedError`, pre-delta failure invisible retry, stream_options 400 fallback, reasoning deltas, `stream=False` unchanged), `tests/test_streaming_ui.py` (healthy-bubble states, settled-block formatting, open fence stays plain, reasoning expand/auto-collapse/manual override, dialog placement/default, flush timing, reset discards), `tests/test_streaming_cli.py` (Live renderables, round-boundary transitions, no double-printed preamble, gating), `TestWebStreaming` in `tests/test_web.py` (state-based delta payloads, reset state, reasoning card in `final_response` / reload / escaping). The stub HTTP servers in `test_llm_loop.py`, `test_image_recovery.py` and `test_cli_queue.py` now answer streamed requests with SSE. Full suite: 1330 passed, 8 skipped.

## v1.17.1 — 2026-12-10

- **A piped prompt is one ephemeral turn, and `--no-save` finally means what its name says.** Feeding a prompt on stdin never reached single-shot mode: the CLI dispatched on argv alone, so a pipe started the interactive REPL, which unconditionally resumes the newest saved chat. Measured on behoserver 2026-12-08, a three-line prompt piped into `pengy-cli --no-save` inherited a 547-message, ~409k-token audit conversation and re-sent it **once per line** (2,829,782 prompt tokens, 6m02s) where the same prompt as an argv word cost 2,685 tokens and 31s. Re-measured in this edition on behopc: three piped lines were three turns, and a second piped run resumed the empty chat the first one left behind *despite* `--no-save`, because the flag governed only the write side. Now a prompt on stdin is read to EOF and sent as **one** single-shot turn in a fresh in-memory chat that writes nothing at all — not the turn, not a `/rename`, not even the empty "New Chat" record — and a non-terminal stdin with nothing on it (`/dev/null`, a closed descriptor, a cron entry that forgot its prompt) exits **2** with `error: no prompt given on argv or stdin` instead of opening a REPL nobody can see or answer. `-i/--interactive` is the escape hatch: it forces the REPL and runs an argv prompt as the session's first line. Ephemerality keys on where the prompt *came from*, not on "stdin is not a TTY", so a cron or systemd job that passes its prompt as argv keeps recording history exactly as before.

  State is explicit in both directions. `--no-save` now implies a fresh chat on the load side as well as the write side — it did not, and the CLI's own author assumed it did — `-n/--new` starts empty and persists, `-c/--continue` resumes and is the only way a non-interactive run inherits a conversation, and `-c --no-save` reads the last session without dirtying it. An explicit flag always beats the piped default (so `printf … | pengy-cli -c` resumes and saves), and `--new` with `--continue` is a usage error rather than a silent winner.

  This is P1+P2 of `~/Personal/Research/pengy-cli-fixes.md` (both decided 2026-12-08), implemented in the Python edition first and then ported to both compiled editions in the same release: all three now behave identically, `spec.md` says so, and each edition pins the same table. Deliberately not in this change: chrome on stderr (P3), plain stdout when redirected (P3b), context size in the resume banner (P4) and the read-only tool list for unattended runs (P6) — a piped run still renders the answer in a box inside the pipe. Tests: `tests/test_cli_invocation.py` (three piped lines are one turn, a piped run writes no chat and never sees the previous one's messages, empty and `/dev/null` stdin exit 2 without opening the REPL, `--no-save` neither loads nor creates a record and slash-command edits stay in memory, `-n`/`-c`/`-c --no-save` against the load-and-save table, the argv-plus-`/dev/null` discriminator that keeps cron callers untouched, and `--help` stating the contract).

- **The provider-view timestamps setting is finally reachable: Settings → LLM > "Timestamps in requests".** v1.17.0 shipped `timestamps_in_provider_view` with three values (`off` | `tools` | `tools+user`) and no control anywhere in the UI, so two of them were only reachable by hand-editing `settings.json` — found by the operator testing the macOS build, where the agent's own read was that the tool-result stamps are the high-value ones. The desktop dialog, the web settings page and a new `/timestamps [off|tools|tools+user]` slash command (no argument cycles, shorthand aliases accepted) now all offer the three-way choice, and an unknown or typo'd saved value resolves to the shipped default (`tools`) instead of to whichever item happens to be first, which would have made the next Save silently write `off` for a user who never touched the control. The core treats an unknown mode as `tools` too, so the control and the renderer agree. Tests: `tests/test_timestamps_setting.py` (all three values present, the unset key resolves to `tools`, round-trip in both directions, the unknown-value fallback).

- **A UTF-8 BOM in `settings.json` no longer costs you your configuration.** `_safe_json_load` opened with `encoding="utf-8"`, so a BOM raised `Unexpected UTF-8 BOM`, the file was renamed to `settings.json.corrupt-<ts>`, and the app came up on defaults — no model, built-in endpoint — with nothing on screen explaining why. Reading now uses `utf-8-sig`, which decodes a plain UTF-8 file identically and tolerates the BOM; writing still uses plain `utf-8`, so Pengy never introduces one. Found on the Windows test VM: PowerShell 5.1's `Set-Content -Encoding utf8` always writes a BOM, and the symptom reads exactly like a `--config-dir` bug. The surface is small (hand-editing config is rare) but the failure was silent, and the editions disagreed — PengyR had the same bug, PengyCPP's Qt parser already skipped the BOM. Tests: `tests/test_config_bom.py` (a BOM'd file loads its values and is not moved aside, plus a negative control that genuinely broken JSON is still quarantined and replaced).

## v1.17.0 — 2026-12-08

- **The model can see when it acted: tool results carry a timestamp into the provider view.** Every tool result is stamped at creation (`ts`, local `YYYY-MM-DDTHH:MM:SS`) and the provider view renders `[YYYY-MM-DD HH:MM:SS] ` from that stored value onto tool messages, so the agent can tell "still waiting" from "concluded it hung" without spending a `date` call and read elapsed time between its own actions. New setting `timestamps_in_provider_view` (`"off"` | `"tools"` | `"tools+user"`, default `"tools"`) gates *rendering only* — recording `ts` is unconditional (free local metadata; the Rust desktop GUI has already stamped user+assistant messages the same way). The stamp is a pure function of the stored `ts`, so the rendered history is byte-stable and cache-prefix-safe: a stamp derived from "now" at render time would have zeroed the fleet's ~97 % cached input. Tool events carry their `ts` to the frontends, so the persisted stamp is exactly the one the model saw (one clock read per message); user messages are stamped at append in CLI/web/GUI; synthetic repair messages are never stamped (they are rebuilt per request). Verified end-to-end against the local model: with the flag on, it quoted both stamps verbatim and computed the 8-second gap between two tool results from them (corroborated by the epoch outputs); with the flag off, it reported no prefixes. Tests: `tests/test_provider_timestamps.py` (byte-stability, role gating, guardrails, end-to-end record+render). Design doc: `~/Personal/Research/pengy-timestamps.md` (rev. 2026-12-07).

- **Docs: using Claude directly, without a proxy.** `docs/api-compatibility.md` documents Anthropic's OpenAI-compatible endpoint (`https://api.anthropic.com/v1`, verified 2026-12-05 against their compatibility docs): what works (chat, streaming, tools, vision), what is ignored (`reasoning_effort`, image `detail`, ...), what 400s, and what needs `openai-proxy` instead (prompt caching, thinking, PDFs, citations, Responses API). Pengy's own defaults trip none of the 400 cases. No code change.

- **OpenAI SDK 2.x → 3.x: the default transport is httpx2 over the OS trust store.** `openai` is now `>=3.0.0` (lock moved 2.44.0 → 3.63.0). The explicit `DefaultHttpxClient(verify=truststore.SSLContext(...))` context — which existed because the 2.x SDK verified against a frozen certifi bundle that kept a revoked root — is no longer needed: the 3.x SDK defaults to OS-trust-store verification via httpx2 (which itself pulls `truststore` as an indirect dependency), so the explicit TLS context and the direct `truststore` dependency (and its `DefaultHttpxClient` import and TLS-dance comment) are gone. HTTPS behavior is unchanged: verify against what the OS trusts. Web search is not covered by this: ddgs's primp transport still compiles a root list that includes that root (v1.12.5); that is a primp/upstream issue.

## v1.16.4 — 2026-12-02

- **Every chat tab keeps its own composer.** Draft text, attachments and queue strips are tab-local; switching tabs restores the draft, and a new tab starts empty. Sending, queue recall/release and window-wide drops route to the correct chat. Unsent drafts remain memory-only and are not saved to chats/settings. Adapted from kodekrash's [per-tab-composer branch](https://github.com/kodekrash/PengyR/tree/per-tab-composer); credit to kodekrash.

## v1.16.3 — 2026-12-02

- **Each chat tab shows its own live status dot.** Green means idle, red means thinking, and orange means a tool is running; a tooltip spells out the state. The dot uses the shared sidebar painter and configured circle/gel style, remains independent across background tabs, and replaces the old `●` title prefix. Adapted from kodekrash's [PengyR tab-status-dots branch](https://github.com/kodekrash/PengyR/tree/tab-status-dots) (commits `a2a3506` and `bfb9bd7`); credit to kodekrash.

## v1.16.2 — 2026-12-01

- **The sidebar status dot is drawn, not a 14px glyph -- and can be a gel bead.** The indicator was a `●` glyph hardcoded at 14 px with no `ui_scale` or device-pixel-ratio handling: measured on the app's own UI font it left only ~3 px of ink in a 13 px slot, and no amount of fontconfig can fix a hardcoded diameter. It is now a drawn shape (`pengy/ui/status_dot.py`): diameter 13 px at 100 % scale (derived from `scaled_size`), drawn at the viewport's device pixel ratio into a 4x supersampled buffer with antialiasing, transparent in the blink-off state. New Settings → UI > "Status dot": **Flat circle** (the default, what ships) or a **Gel bead** -- a translucent bead, vertical gradient, top-left glint and a faint bounce highlight, with the saturation boost gated on chroma so a neutral (grey) indicator stays neutral. Applied live; persisted as `status_dot_style` in config.

  The flat circle is the load-bearing part -- it is font-independent, so it renders identically on machines that do not have the dev machine's Nerd Font. The gel bead's parameters (saturation boost, cap/bounce amounts, glint size) are invented, not measured -- the issue that motivated this never included its patch, only its design -- so treat the bead as a look-and-feel experiment, say so if it reads wrong at real size, and do not ship it as a default. Verified: `tests/test_status_dot.py` asserts non-empty ink at 13 px logical size for both styles, empty ink when blinking off, and that an unknown style value normalizes to the flat circle.

- **The composer pastes plain text, not markup -- and pastes no more dead text.** An HTML clipboard payload (a browser's page selection, a chat client's rich selection) previously inserted its markup into the compose box. The composer now refuses rich text at the MIME level (`setAcceptRichText(False)`, `canInsertFromMimeData` hands only image/HTML-with-text to the base) and converts an HTML-only payload to plain text (`QTextDocumentFragment.fromHtml().toPlainText()`), so the box fills with the selected text as intended. Image pastes are unchanged; plain-text insertions go through the normal path.

- **Local transcript timestamps stay out of provider requests.** `shared` chat files carry a per-message `ts` field, local metadata for the transcript. It was passed straight into the request body alongside role/content. `pengy/core/llm_client.py` strips `ts` from each message as it builds the request-side copy, so no request ever echoes local file metadata.


## v1.16.1 — 2026-11-22

- **The interactive CLI has a real editor again, and it queues what you type during a turn.** `pengy-cli`'s REPL has read stdin with a bare `sys.stdin.readline()` since v1.5 (`4de26eb`), when Rich's prompts and `readline` were fighting over the terminal: no history, no editing, no completion. This replaces that with `prompt_toolkit` (`pengy/cli/repl_input.py`) -- history in `~/.local/state/pengy/cli_history` (the same file the Rust and C++ editions use), slash-command completion, line editing, and the queue of messages typed while a turn ran printed above the prompt. Type-ahead itself is captured by a reader thread (`pengy/cli/typing.py`, same design as `cli/src/typing.rs` and the C++ `namespace TypeAhead`): one message is released per finished turn, the toolbar counts what is waiting, **Up/Down on an empty line** recall the newest/oldest for editing, **Enter on an empty line** releases the oldest, **Ctrl-C parks** the queue (`2 queued, held`) instead of spending it, and `/queue [clear]` lists or drops it. **Every mid-turn prompt suspends the capture first** (tool confirmation, question form, sudo password), so a message typed while the turn ran can never be read as an answer -- and a blank answer now re-asks instead of silently picking option 1, which is how a stray Enter used to approve the next write tool.

  The headless half is untouched by design, because it is the other half of this CLI's use. `prompt_toolkit` is imported only by the interactive path: cron/systemd runs, `--output json`, piped stdin and the Qt app shelling out as a subagent never construct a session, never start the reader thread (no tty), and keep the old prompt byte for byte. `tests/test_cli_queue.py` asserts both sides: three lines typed mid-turn arrive as three turns in order, a queued message survives a tool confirmation while a blank Enter re-asks, a blank question answer re-asks, a single-shot JSON run is unchanged, and `import pengy.cli.main` does not import the editor at all.

  One non-obvious find, worth keeping in mind for any prompt_toolkit integration here: `prompt_toolkit` queries the terminal's cursor position (`ESC [ 6 n`) on first render and waits up to two seconds for the answer, **reading stdin while it waits** -- which silently ate keystrokes meant for the turn's queue (measured: 1 of 3 lines reached the queue, the other two were replayed into a later prompt, out of order). The renderer is now told CPR is unsupported (`PromptIO._disable_cpr`), which is the state every terminal that does not answer lands in anyway; with it, capture is deterministic.

  Verified: full suite 1224 passed, 8 skipped (5 new CLI tests, pty-driven against a stub endpoint), and pty runs of the real binary for the park/recall/release path.

- **Desktop composer: a message typed while a turn runs is queued, not thrown away.** `send_message` used to go straight to `_process_response`, whose first act is `_abandon_worker_for` -- typing a second thought while the agent worked silently cancelled the first turn. Now the window checks the tab. Busy: the message goes into a per-tab `MessageQueue` (`pengy/core/message_queue.py`, plain Python, no Qt, shared with the CLI) and the composer grows a strip above it -- `⏳ Queued (2) · sends when this turn ends` -- with one numbered, elided line per entry. Idle: `_start_turn`, which is the old `send_message` body. When a turn ends on its own, the head of the queue is released as the next message; **Stop parks** the queue instead of spending it (`held after Stop — Enter to send`), a failed turn holds it, and **Enter on an empty composer** releases the oldest entry, which is how a parked queue restarts. **Up/Down on an empty composer** recall the newest/oldest entry into the composer to edit; they are intercepted only when the composer is empty, and the entry leaves the queue while edited, so nothing can be sent twice. The placeholder says what Enter will do. Nothing is persisted: an unsent message must not appear in `chats.json` as history.

  Verified: `tests/test_message_queue.py` (state machine: FIFO/LIFO/take_oldest, blank payloads rejected, held flag, preview elision, image placeholder), `tests/test_chat_input_queue.py` (strip text and escaping, placeholder per state, Enter->release vs send, Up/Down only on an empty composer, draft keeps cursor keys), and `tests/test_queue_window.py` (window wiring against a real MainWindow with the LLM stubbed: enqueue while busy, release oldest at turn end, failed turn keeps the queue, Stop parks + Enter releases, recall order and refusal while a draft is open).

- **Web UI: the same queue, and the composer no longer goes dead during a turn.** `#messageInput` used to be `disabled` for the whole turn, so there was nowhere to type at all. It now stays live: Enter queues, the strip sits above the composer, the turn's own end releases the head, Stop parks what is waiting, Enter on an empty composer releases it, and Up/Down on an empty box recall an entry to edit. The strip is built with `textContent`, never `innerHTML`, because the preview is the user's own message text.

  Verified end-to-end in a real browser (Playwright/Chromium) against a stub endpoint: 13/13 checks -- composer live before and during a turn, strip appears and counts, queued message is sent by itself when the turn ends, strip hides when drained, Stop parks with the strip still visible, Enter releases the oldest parked message.

## v1.16.0 — 2026-11-22

- **Chat role labels say who is speaking, and every part of the label is a setting.** Issue #3 (kodekrash) proposed replacing the hardcoded `You 🧑` / `Assistant 🤖` by deriving labels at render time with no schema change; the approach is adopted as proposed, including its scope line (an `actor` field on a message is a chat-file change, deliberately not done here). Two premises in it needed fixing before it could work: `{username}` is `getpass.getuser()`, a login name (it renders `root` in a container), and node identity did not exist in Pengy code at all (`grep pengy@ pengy/` is empty -- that identity lives in the BotTalk client, outside the app).

  The shipped shape is **two settings, one per role**: `user_label` (default `You 🧑`) and `assistant_label` (default `Pengy{hostname} 🤖`), plus `show_node_in_label` (default on, giving `Pengy (behopc)`). The label is the whole string the transcript draws -- the view used to append `" 🧑"` itself, so removing the emoji meant editing five places across three editions; now deleting it, moving it in front of the name (`"🤖 Pengy"`) and renaming the agent are all settings edits. `{username}` and `{hostname}` expand exactly as they do in the system-message template, and a label that leaves a token out simply omits it -- no hidden appending. `{username}` is the login name, so there is no third "display name" setting: it would only ever fill a placeholder in the label field next to it, which is why `display_name` was added and then removed again in the same unreleased cycle. A blank (or whitespace-only) field restores the shipped default, and a field that expands to nothing (say `{hostname}` with the host hidden) does so too, so a cleared box cannot render a label-less transcript.

  Settings → UI shows **Your label** and **Assistant label** prefilled with the full default string -- an unset setting stores empty, which would leave the boxes blank and the default invisible -- and saving the default text back stores empty, so a future change to the shipped default is not pinned by a config file that happens to repeat it. Labels come from the config of the machine rendering them, never from the chat file: chats are Syncthing-shared between boxes, so "which machine answered this" is a property of the renderer, and existing chats relabel with no migration (asserted by hashing a chat file before and after rendering). Labels are HTML-escaped, since they are config-sourced text going into HTML; the `role-user` / `role-assistant` CSS class names are unchanged, because themes and existing tests select on them. Desktop, CLI panel titles and the `/show` label go through one shared helper (`chat_identity`); the web frontend is out of scope, and that is asserted -- `templates/chat.html` renders bubbles with no role label, so there is nothing to derive. An empty hostname renders `Pengy`, not `Pengy ()`, matching the C++ and Rust guards.

  New: `chat_identity` / `configChatIdentity` / `config::chat_identity` per edition, `ChatView.apply_identity`, `pengy/core/config.py` label defaults, Settings rows, `tests/test_chat_identity.py`. Retired: `display_name`, dropped from the defaults and popped at load (in Rust, where unknown keys are preserved in `extra`, it is removed there too, so a retired key is not written back on every save). Verified: 1193 passed, 8 skipped (1190 before + 3 new). Controls: against HEAD, 4 of the new tests fail -- the 2-field rule, the blank-field restore, the prefilled box, and the absence of a display-name field; against the pre-change view, the 3 label-site tests fail while the derivation tests pass; in the C++ editions the new settings test fails against HEAD because the boxes open empty. Cross-edition derivation checked against the same config set: PengyCPP 10/10 ctest, PengyR cargo tests all green + 9/9 gui.

- **Attached text files are capped against the model's context window.** An attached text file used to go into the prompt whole: dropping a 5 MB file embedded 5,000,000 bytes, which is ~1.3M tokens against a 256K window, so the turn could not succeed and reactive recovery spent its 4 summarisation attempts on a prompt that never fit. The budget is now derived from the model Pengy already tracks (`context_window` / `context_windows`): a quarter of the window, converted at 3.5 bytes/token, deliberately pessimistic because measured on the fleet engine 40 KB of prose tokenised at 4.13 bytes/token and 40 KB of source at 3.97, and tokenizers differ by model. A file over the cut is embedded up to the cap with a note saying `N of M bytes embedded; the rest is truncated`, so a partial file is never presented as the whole thing; a text file over 1 MB is refused at attach time, naming the file, instead of failing at the endpoint. All three frontends (desktop, CLI, web) go through the new `pengy/core/text_attach.py`. 256K window → 224 KB per file (64K tokens); 1M window → 875 KB; floor 32 KB, ceiling 1 MB. New: `pengy/core/text_attach.py`, `tests/test_text_attachment_limit.py` (7 tests; the two GUI ones fail against the previous behaviour, showing the whole file embedded).

- **Drop a file anywhere in the window, and take images dragged without a file.** Only the input box accepted drops, so a file released over the transcript, the sidebar, the tab bar or a splitter gutter was discarded — the target was about 40 px tall in a window that is mostly transcript, and a discarded drag gives no feedback at all. `MainWindow` is now a drop target and hands the payload to the composer's own accept/attach rules (`can_accept_drag` / `handle_drop`) rather than restating them, so the two paths cannot drift apart; the chat view turns `acceptDrops` off explicitly, because the read-only transcript declining a drag is Qt-internal behaviour that would silently start swallowing drops if the view ever became editable. Second half: a picture dragged out of a browser, a chat client or a screenshot tool arrives as raw image data with no file URL, and every drop target only understood URLs, so those drops did nothing. The drag now shares the clipboard image's save path (`_image_from_mime`), which also closes a leak in that path — `mkstemp` created the file before `image.save()`, so a failed save left a 0-byte PNG behind. Merged from #1 by @bulletproofz, who wrote all of it.

Verified: full suite green (1179 passed, 8 skipped) — 1169 on main, +3 from the drop-target merge, +7 from these limits, zero regressions, and the 5 pre-existing drop tests pass unmodified. A widget probe of `QWidget::event()` dispatch (child, then window) shows the shipped build discarding a file, an image and a URL dropped on the transcript — 0 attachments, every time — while this build takes the file, takes the image, refuses the `https://` URL, and hides the drop cue after the drop.

## v1.15.5 — 2026-11-21

- **The chat view follows output again, and scrolling back now stays where you put it.** The view decided whether to keep following by reading the scrollbar after each render — but `setHtml()` replaces the document, resets the bar, reports `valueChanged` for that reset, and keeps moving the maximum over several layout passes afterwards (measured: 0 → 2986 → 3307 → 3266 for one append). A reset read as "the user scrolled up" cleared the pin, and every render after it restored a stale pixel offset: the view ended up stranded in history with new output quietly arriving below it. It was worse with the scrollbar in hand, because the rebuild reset the bar under the thumb mid-drag. Intent now comes from real input only (wheel, the view's scroll keys, scrollbar actions and drags), the reading position is held by document position rather than pixel offset — so output growing below it, or an image finishing its load above it, does not move it — and returning to the bottom resumes following, closing the last few pixels. Renders are deferred while the thumb is held, a resize or tab switch re-asserts the mode instead of leaving it to Qt, and a hidden tab comes back where it left off (or at the end, if it was following).

- **Following output holds the reading spot across a burst of renders.** The first cut of the above recaptured the reading spot at the start of every render, but `setHtml()` had already reset the bar to the top, so the second render of a burst (a turn emits several cards back to back, and the deferred scroll work runs after them) captured the *document start* and parked the view there — the chat jumped to the very top of the conversation on every new card, and again after scrolling back to the bottom. The reading spot is now captured only where it is trustworthy: when a real input event moves the bar, after a search jump lands, or on reveal. A render never reads the viewport, and any queued settle is applied before a wheel notch, key press or scrollbar action is allowed to move or be read from the bar. Regression test: three cards appended with no event loop between them must leave the scroll value untouched (it reproduced the report exactly: reading 2777, after burst 0).

Verified: full suite green (1168 passed, 8 skipped); 16 tests drive the widget with real wheel/key/scrollbar events instead of a programmatic `setValue()`, including the burst case, and they fail against the pre-fix implementations — the burst one reproducing the report exactly (reading 2777, after burst 0).

## v1.15.4 — 2026-11-12

- **`insert_after` says so when it splices onto an existing line instead of starting one.** It is a character splice, so `text` without a leading newline is appended to the anchor's line (`beta` + `X` becomes `betaX`), and `text` without a trailing newline runs into the following line when the anchor ends the line (`beta\n` + `X` becomes `beta\nXgamma`). In `.env`, YAML, CSV, a Makefile or a commented-out setting both results are valid text, so the damage was silent — it was found by reading a preview to the end of each `+` line while adding nftables rules. The splice semantics are deliberately unchanged (inline and mid-token insertion is a legitimate effect); the result now names the file, the line and the missing newline on a dry run and a real write alike, and the `anchor`/`text` schema descriptions and `spec.md` say where the text lands.
- **Every tool description checked against the code, one claim at a time.** Three claims were false: `run_python` said only printed output comes back (stderr is appended — the behaviour is right, the text was not), `glob` claimed to skip `vendor` directories it does not skip, and `search_content`'s `max_results` reads as a maximum of matches when it caps contiguous match **blocks** — one run of adjacent hits is one block however long, so `max_results=5` over a dense log returns one long block. Two behaviours were wrong: `read_file` counted a trailing newline as an extra line, so every file ending in `\n` reported N+1 lines and `offset=N+1` returned a phantom empty line instead of "past the end"; and a capped **single-file** `search_content` dropped its truncation flag, so five blocks came back with nothing to say the rest of the log existed. Line counts now match `wc -l` (whole-file reads stay byte-identical), and a capped single-file search ends with `(results truncated at N match blocks; raise max_results or narrow the pattern)`. The descriptions are also tighter — the sudo rule, `dry_run`'s diff behaviour and `expected_matches` were each stated twice — a net 58 fewer tokens per request.
- **The `sudo` lexer no longer swallows what follows a here-string or a tab-stripping heredoc, and all three editions now agree case for case.** The privilege check is a small shell lexical pass, and a here-string (<<<) opened no body while `<<-EOF` named its delimiter `-EOF`, so either one made everything after it read as heredoc text: a genuine `sudo` after `cat <<< "$x"` was never seen, so the command ran with no askpass path and failed at the password with nothing to explain it. Heredoc bodies were already data here, so a message or a document that mentions the command never prompted.

The shared rule is now written down in `spec.md` ("sudo support") and pinned by one 17-case table in every edition (`test_sudo_span_parser_matches_the_shared_case_table`, Rust `sudo_span_parser_matches_the_python_case_table`, C++ `sudoGuardUnderstandsHeredocsAndHereStrings`).

Verified: full suite green (1157 passed, 8 skipped); new tests for the line count, the capped single-file search, the stdout/stderr contract and the shared sudo case table, each mutation-checked.

## v1.15.3 — 2026-11-11

- **A turn that fills the window now recovers on its own instead of asking you to retry.** Every elision stage protects the active turn — reasoning is only stripped before the last user message, and tool-call arguments have the same boundary — so inside one long agentic turn the ladder could only spend its four attempts on tool-output previews and stubs. When those were not enough the turn failed with `Generation limit reached … Pengy retried after 4 context reduction(s) without success`, and typing "try again" then recovered immediately, because the new user message moved the boundary and the same payload could be elided (measured 2026-11-11: `historical reasoning; 306,008 fewer characters`, then `tool call arguments; 371,360`, then the answer). A last-resort `active turn` stage now does that without waiting for the user: it keeps the newest four messages intact, elides everything older in the current turn (reasoning and tool-call arguments), and runs at most once per chat, only after every cheaper stage is spent. Verified by a unit test that drives the ladder: before the change it ended in the error above, now it reaches `active_turn` and the view shrinks past half the original.
- **`run_powershell` output no longer carries ANSI escape codes.** pwsh colours error records even when stdout and stderr are pipes, and the prelude's `$PSStyle.OutputRendering = 'PlainText'` only suppresses that from 7.5 onwards: on 7.4.6 `Write-Error 'bad'` still arrives as `ESC[31;1mWrite-Error: ESC[31;1mbadESC[0m` (measured 2026-11-11, with `TERM` unset and inherited alike), so the model was reading escape sequences. Captured stdout and stderr are now stripped of CSI colours, OSC hyperlinks and other escapes at the boundary, whatever `pwsh` version is installed. A script writing escape codes itself is stripped too — the tool's contract is plain text. Tests cover the stripper and, on a live `pwsh`, a script that writes to the raw console stream, which `OutputRendering` does not touch on any version.

Verified: full suite green (1151 passed, 8 skipped); the wheel and sdist build as 1.15.3.

## v1.15.2 — 2026-11-10

- **A route that refuses image input by wording is now recognized.** Fireworks' GLM router answers *any* image part — a 1×1 PNG included — with `400 Invalid image or video input`, while text-only requests on the same route succeed, so the phrase means "no vision here", not "this image is corrupt". It is now treated like the other unsupported-input signals: the turn continues with images suppressed and the model told only file metadata is available. Corpus-image errors ("Invalid image URL", "Unsupported image format") still fail loudly, and a corrupt image still surfaces its real error.
- **A stored tool call whose arguments never parsed no longer breaks the chat.** A length-capped or malformed generation is saved verbatim (the transcript stays honest, and running it already failed cleanly), but replaying that raw string is not safe: an engine that parses every call's arguments — Basalt/Strata among them — answers the whole request `400 Expecting ',' delimiter: line 1 column N`, so one bad entry made every later turn in that chat fail on a local engine while the same chat kept working on a lenient hosted API. The provider view now repairs such a call into a stable handle (character count, SHA-256, 160-character preview) while keeping its `id`/`type`/`name`, so assistant→tool pairing and the prompt prefix cache stay valid. Persisted history is never modified. `scripts/repair_tool_args.py` (released with the Rust edition) does the same for chat files already on disk.
- **The repair script refuses to run under a live Pengy.** The desktop app holds every chat it has opened in memory and writes that copy back on save and on exit, so a repair applied underneath it is silently undone: on 2026-11-10 the script repaired a chat at 19:31, the GUI exited at 19:43 and restored the byte-identical poisoned string, and the next turn failed with the same `400` again. `--apply` now exits 3 with instructions (quit Pengy, repair, start it again) when the app is running; `--force` overrides, and a running `pengy-web`/`pengy-cli` is reported as a warning.

Verified: full suite green (1149 passed, 8 skipped); the wheel and sdist build as 1.15.2.

## v1.15.1 — 2026-11-09

- **Context recovery measures the whole provider payload, not just message text.** The size metric ignored `tool_calls`, which are the bulk of a tool-heavy history (a `write_file` body, a `run_bash` heredoc): a 1 MB request looked like 75 K characters, so every reduction looked larger than the history it replaced, could never commit, and the turn failed on a hard-wall engine.
- **Tool-call arguments from completed turns are elided for free.** Each call's arguments become a small handle (tool name, character count, SHA-256, 160-character preview) while the call's `id`/`type`/`name` and its matching result are kept, so provider pairing stays valid and the prompt prefix cache still matches. No summary request is spent; arguments of 512 characters or fewer are left alone.
- **A reduction now frees the answer room it creates.** The derived output allowance is re-derived for every attempt from the view actually being sent. It was computed once per turn, so a request retried after a reduction still asked for the pre-reduction budget and the engine answered inside it — the "Generation limit reached before an answer was produced" shape.
- **An endpoint that refuses the allowance parameter no longer loses the turn.** When a provider answers 400 because it does not accept `max_tokens` (OpenAI's reasoning models require `max_completion_tokens`), Pengy drops the *derived* allowance, retries the turn without it, and remembers the route for the rest of the process. A configured `output_token_limit` keeps its explicit error.
- **The summary allowance is 8,192 tokens, not 2,048.** At 2,048 an answer-room engine spent 1,536 on thinking and cut the 500-word checkpoint at 512, so summaries never committed and recovery could not finish. A checkpoint cut off at the allowance is now accepted from 200 characters instead of discarding the transcript and paying for the same prompt again.

## v1.15.0 — 2026-11-07

- **Edit Chat replaces the sidebar's Save button.** The pencil on each chat (the chat bubble in the web UI, `/title` in the CLI) opens one dialog: rename the chat, have the configured model **Generate** a title, or export it as Markdown as before. Generate reads only the user and assistant text — never tool calls or tool output — and at most its first 6,000 characters, so a chat of any size costs one small request.
- **Bulk Rename Chats (Settings → UI).** Titles every chat with the configured default model, behind a warning and a progress bar, with Stop between chats. Each chat records where its title came from (`title_source`: generated, typed, or the automatic first-message title), so a run only touches automatic titles, never a name you typed, and resumes where it left off after a stop or a crash. "Rename all chats again" also redoes generated ones.
- **Chat search.** A search box under New Chat (Ctrl+K): typing filters the list by title instantly; Enter also searches message text and shows matching chats with highlighted snippets. Words can be in any order and in different messages; `"quotes"` keep a phrase together. Only your messages and the model's replies are searched — tool output buried the real hits — newest first, with title matches on top. No index: it scans the chat files, skipping most without parsing them (about 0.1–0.4 s for 360 chats / 112 MB). CLI: `/search <words>`, numbered like `/list`.
- **Jump to message.** Opening a search result shows the matching messages with your words marked, instead of the end of the chat — in the desktop app, the web UI (also for the chat already open) and the CLI (`/load <#> <msg#>` prints the match in full).
- **Desktop sidebar:** Settings and Tasks are now icon buttons beside New Chat, which frees the row the search box sits in.
- **Search highlighting is right after emoji.** Snippet positions are counted in Unicode code points in every edition; the web UIs indexed them as UTF-16 and bolded one character off after an emoji.
- **A `javascript:` or `data:` link in a model reply no longer survives into the web UI.** Model output can echo a fetched page, and that page shares an origin with an API that can switch on YOLO and send messages. Links and images keep only `http`, `https`, `mailto`, `file` and scheme-less URLs. Link URLs may now contain parentheses (Wikipedia's `Foo_(bar)`).
- **Security: raw HTML in a model reply is shown as text in the web UI, not run.** Python-Markdown passed HTML straight through, so a reply containing `<img onerror=…>` or `<script>` executed in the page — and a prompt-injected page fetched with `fetch_url` could have used that to drive the web API around tool confirmation. The Rust and C++ editions already escaped it. The desktop app was never affected (`QTextBrowser` runs no script).
- **Web: no blank band above your own messages.** Template indentation inside the pre-wrapped user bubble rendered as an empty line and an indent on every reloaded message.

Verified: full suite green (1135 passed); all three web UIs checked in a headless browser at desktop and phone widths, light and dark.

## v1.14.3 — 2026-11-03

- **Settings → Extras is setup-only.** Removed Fill In My Profile and all Settings-to-chat prompt wiring. Installing the bundled skills/index and adding the system-message pointer are local operations; Open Folder opens the selected folder in the OS file manager, and Browse BotSkills opens the external browser. No Extras action invokes the LLM. The user_profile skill remains bundled and can be used from normal chat. Removed profile-template scanning from Settings and added local-only regression coverage.

## v1.14.2 — 2026-11-02

- **`run_bash`'s schema now says what it actually does.** The description was vague enough to mislead: it states that stdin is closed so a prompt fails instead of waiting, that `host` runs the command on that machine with that machine's cwd and paths (and that wrapping the command in ssh yourself is wrong), and that `elevated` must accompany an explicit root command — `elevated` alone is rejected, not ignored. Identical wording in all three editions, so the model gets one contract rather than three.
- **PySide6 pinned to the same Qt as the native editions: `>=6.10,<6.11`.** It was `>=6.6.0`, so a fresh `pip install pengy[gui]` floated to whatever Qt was newest while the lock sat on 6.11.1 and the shipped GUIs ran 6.4/6.5/6.8. One Qt version now underlies the Python edition, both native editions and every platform: 6.10.3, the newest release Qt actually publishes for Windows desktop.

- **Pillow 12.3.0 → 13.0.0, plus anyio, certifi, brotlicffi, h2 and werkzeug.** Pillow carried 59 advisories, several CRITICAL, in the decoders Pengy runs over user-supplied files (`attachments.py` and `image_utils.py` call `Image.open` on whatever the user attaches) — heap overflows in JPEG and FlashPix decode and an argument injection into the Ghostscript call. anyio 4.16.0 closes a CRITICAL TLS hostname spoofing issue (IDNA 2003), h2 4.4.1 a request-smuggling bug, werkzeug 3.1.9 a `safe_join` device-name bypass, and brotlicffi 1.2.1.0 the "Node2Shell" decoder out-of-bounds write — the same CVE family this repo fixed on the Rust side in v1.13.1 while the Python twin stayed behind. certifi moves to 2026.10.23, whose emSign intermediates are compromised; that one was already inert here because HTTPS verifies through `truststore`, not certifi.
- **Python 3.10 support dropped (`requires-python = ">=3.11"`).** Pillow 13 requires 3.11, so a 3.10 install would have kept resolving the vulnerable 12.x — the lock split into two Pillow entries, which is how this was caught. 3.10 reached end-of-life on 2026-10-31.
- **CI now runs pinned bytes.** Every `uses:` is pinned to a commit SHA, and the AppImage tooling comes from dated linuxdeploy releases with a `sha256sum -c` check instead of the rolling `continuous` tag. The `dtolnay/rust-toolchain` step also gains `with: toolchain: stable`, without which pinning the ref silently selects no toolchain.

Verified: OSV reports no known advisories for the new lock; the image paths (EXIF rotation, alpha flattening, byte-cap downscale, corrupt input) were exercised directly under Pillow 13; full suite green.
- **Qt tests no longer segfault at shutdown on PySide6 6.12.** Roughly every second CI run went red with exit 139 after `test_extras_tab.py` had already reported 14 passed: `SIGSEGV` at interpreter exit with no Python frame, because the `QApplication` outlived the widgets the tests built and shiboken freed them afterwards. 6.11 tolerated it, 6.12.0 does not — reproduced deterministically on Python 3.12 + PySide6 6.12.0 (10/10 clean after the fix, ~8/10 crashing before) and absent on 3.14 + 6.11.1. `conftest.py` now tears the widget tree down in `pytest_sessionfinish`, while the application is still alive.

## v1.14.1 — 2026-11-02

- **The new-user `pengy_bio` skill no longer ships someone else's fleet, a stale tool list, or a wrong `--no-save` rule.** It listed seven hostnames and their LAN addresses: a new user has none of those machines, and the published wheel carried the operator's network around with it. The tool section claimed 11 tools and left out ones the agent actually has, so it now tells the agent that the live tool schema is authoritative and that a tool missing from it does not exist. Single-shot mode was documented twice as not saving history while `pengy/cli/main.py` saves by default, and the cron example omitted `--no-save` — a cron job written from that page would have filled the user's chat sidebar. The chats path is `~/.config/pengy/chats/<id>.json`, not a `chats.json` array, and the dangling `../scheduler/` link pointed at a skill the bundle does not contain.
The starter `memory` skill searched the way grep does, which meant half of all
realistic questions came back empty. It now ranks, and it no longer loses notes
when two writes land at once.

- **`memory.py search` is BM25 over the note text, subject and tags, with light stemming — not a substring AND.** Any query word can match, more matching words rank higher, an exact phrase lifts a note further, and plurals/tenses meet each other (`test`/`tests`, `deploy`/`deployed`). Identifiers stay searchable whole and in parts, so `client_max_body_size` is found by `max body size`, and a subject or tag outweighs an incidental mention in prose. Measured on a 73-note store with 24 hand-annotated queries: Recall@5 **.486 → .965**, MRR **.500 → .958**, NDCG@5 **.490 → .948**, queries returning nothing **12/24 → 0/24**. The whole gap was phrasing: literal keyword queries scored .972 before and after, while the 12 paraphrase queries scored **.000 before** and .958 after. A natural-language query could never match, because asking how the tests run requires the store to contain the words *how* and *the*. Exit codes stay usable in a shell chain (`search && act`): 0 when anything matched, 1 when nothing did, 2 for a malformed query.
- **Notes can be corrected without being rewritten.** `add --supersedes ID` marks the older note retired; retired notes stop appearing in `search`/`list` (still available under `--all`, labelled `(superseded by #N)`, counted by `stats`) so a stale note cannot keep getting believed. An identical note is no longer stored twice — `add` reports which id already holds it, and `--force` overrides.
- **Concurrent writers no longer collide, and `forget` no longer takes out a neighbour.** Every write was read-whole-file → compute `max(id)+1` → append with no lock, so two notes written at the same instant got the same id, and `forget --id N` deleted *every* note carrying it. 40 parallel adds produced 36 unique ids; two notes sharing id 7 were both deleted by one `forget`. Writes now take an exclusive `fcntl` lock (best effort where it is unavailable), notes are appended and fsynced individually, and `forget` deletes exactly the record you were shown, writes `memory.jsonl.bak` first, and preserves any hand-broken line verbatim instead of dropping it. Re-measured: 40/40 unique ids, and 60 adds racing 20 forgets kept all 60 new notes with no duplicates.
- **Search no longer re-tokenises the store twice per query** (once for scoring, once for the phrase check), which cuts a 5,000-note search to about 0.1 s.

## v1.14.0 — 2026-10-31

Settings grew a fourth tab, and a new user can now go from "no skills at all"
to a working skills folder with the system message already pointed at it, in one
press.

- **Settings → Extras installs the starter skills, in one press.** New fourth tab (between Tools and About) in the desktop Settings dialog. It detects the skills folder — no folder, or a folder without `skill_index.md`, counts as not installed — and lights up an **Install Skills** button in the accent colour only while something is missing. Installing copies the bundled starter skills into the folder, never overwriting a file that already exists, and appends the skills pointer to the system message on the LLM tab (idempotent: a message that already mentions `skill_index.md` is left alone, and pressing again cannot stack the sentence). The pointer is a checkbox so it can be declined. **Fill In My Profile** then sends one prompt that reads the `user_profile` skill and starts the interview, and **Browse BotSkills** opens the public registry — both only light up when the skill they depend on is actually installed.
- **The starter skills are now their own curated set, distinct from the tutorial folder.** `user_profile` (interviews the user, writes `profile.md`), `memory` (a flat `memory.jsonl` + `memory.py`: add/search/list/stats/forget, `--json` in both positions, `--yes` to delete — the search-before-asking habit with no service, database or key; its doc explains the honest upgrade path to a server-backed memory bus), `pengy_bio`, `botskills` (search/review/install/publish against [skills.catbee.ca](https://skills.catbee.ca), with the real API shape and the untrusted-instructions rule) and `sysinfo` (disk/memory/load/temps/services). All five run immediately with nothing installed, which the old `tts`/`plot`/`weather` copies did not — those stay in `skills/`, where they are the tutorial's ascending-complexity examples. Nothing pins the two copies together any more; a test instead asserts the bundle's index lists exactly the bundle's skill folders.
- **The skills folder is now a setting, and the tab shows which one is in use.** `skills_dir` (empty = `~/skills`, the documented default and what PengyOS seeds through `/etc/skel/skills`) can point at a synced tree; the tab has a path field plus Browse, and a second button adds the pointer to an existing tree without installing anything. When `skills_dir` is unset, the folder named by the system message wins if it exists, so a fleet whose message says `~/Personal/skills/skill_index.md` is not mistaken for an empty install. Buttons are only styled when actionable, and the icons flip to `primary_fg` on the accent fill so the label stays readable.
- **The starter skills ship as package data.** `pengy/assets/skills/` is included in the wheel (`assets/skills/*` plus `assets/skills/*/*`), so `pip install pengy` carries the tree — verified by listing a built wheel and installing from it in a clean venv.
- **An unreadable CLI history file no longer stops `pengy-cli` from starting.** `_setup_readline()` caught only `FileNotFoundError`/`PermissionError`/`FileExistsError`, so `readline.read_history_file` raising anything else propagated out of startup and no prompt was ever shown. Seen on beholaptop: CPython 3.11 (GNU readline) writes a `_HiStOrY_V2_` header and refuses a headerless file, while 3.14 writes headerless and reads both, so one shared `~/.local/state/pengy/cli_history` made the CLI die with `OSError: [Errno 22]` under whichever interpreter did not write it. Any `OSError` now means "start with the current in-memory history", which is what the macOS libedit case already did. Regression test in `tests/test_cli.py`.

## v1.13.1 — 2026-10-27

The `ask_user_question` dialog was unreadable on COSMIC. It opened with its option list collapsed to a ~70px strip, so the choices could not be seen, let alone clicked; GNOME was unaffected.

- **cosmic-comp opens a new toplevel at its *minimum* size, and a dialog that publishes a maximum width loses its requested height.** `setMaximumWidth(680)` on the question dialog made the `resize()` result arrive as the bare layout minimum (header and buttons only) instead of the computed height. Measured on the same session with Qt 6.12: no constraint → 584x394, `setMinimumWidth(450)` → 584x394, `setMaximumWidth(750)` → 584x140, both → 584x140. `resize()` is only a suggestion on Wayland; a minimum size is the part of the request a compositor must honour.
- **The dialog now publishes the size it wants instead of a maximum.** No window min/max constraints: the 680px width cap is applied to the computed content size (and bounded by the screen), the scroll area gets a minimum height so options stay visible, and the wanted height is set as the dialog's minimum before the advisory `resize()`. Verified on COSMIC at 120% scale with the real `QuestionDialog`: 480x372 with all five options visible.
- **The other dialogs were audited for the same pattern and are not affected.** No other toplevel sets a maximum size hint: `ToolConfirmDialog` (840x480), `TaskEditDialog` (560x380), the sudo prompt and the placeholder prompt are honoured in full, `TasksDialog`'s list scrolls, and `ImagePreview` sizes itself from a pixmap-derived minimum. `SettingsDialog` is the only one COSMIC trims (579x570 → 579x494) and it degrades cleanly — every field stays readable and the system-message box keeps its scrollbar.

## v1.13.0 — 2026-10-23

Opt-in proactive context compaction and bounded reply recovery, shipped across the Python, Rust and C++ editions.

- **Opt-in proactive context compaction in Python, Rust and C++.** Set `context_window` or per-model `context_windows`, or explicitly opt into bounded discovery with `context_window_auto`. Defaults remain off; `compact_at_percent` defaults to 75. No legacy model-window table or fixed characters/token divisor.
- **Settings and CLI controls.** Qt LLM Settings and web Settings expose per-model Off / Auto-discover / Explicit window, with a shared threshold. `/auto-compact [off|auto|tokens] [percent]` shows/changes the same policy. Other models, reactive recovery, saved windows and checkpoints are preserved.
- **Provider-calibrated pressure before every tool round.** Pair actual request text/schema/argument characters with `usage.prompt_tokens`. Cold starts send normally; validated calibration survives later turns in the same process. Output reserve, hysteresis, and bounded proactive steps preserve reactive recovery capacity.
- **Reuse the provider-only recovery ladder.** Historical reasoning, tool previews/stubs, and protected-turn history summaries reduce the outgoing view only. Original transcripts and tool outputs remain intact; completed tools are never replayed. Failed proactive summaries keep the previous view and still permit the request. CLI, desktop and web render an accurate proactive notice.
- **Bounded reply recovery.** Long `length` stops with no requested output cap get one additional reduction attempt. Reasoning-only empty `stop` replies get one thinking-off retry when a supported endpoint/model mechanism is configured. Bounded summaries use only that explicitly configured mechanism; normal conversation effort is unchanged.
- **Shared configuration and caches.** Native editions preserve unknown settings. Route-specific window caches and checkpoints share formats across all editions; discovery recognizes selected-model metadata and Strata's explicit context-limit message without confusing prompt size with window size.
- **Validation and local testing guide.** Shared arithmetic and loop fixtures cover 128K/256K/1M windows, thresholds, budgets, missing usage, failure safety and reply retries. Rust live tests passed on DeepSeek V4.1 Flash and Strata/Qwen 3.8, including a 249K-character mid-turn tool result whose unreduced view was genuinely refused. Python/C++ ports are regression-tested, not separately live-validated. See `docs/proactive-context-local-testing.md` and the linked live evidence.

## v1.12.5

- **The LLM client verifies HTTPS against the operating system's trust store.** The OpenAI SDK's httpx client verified against certifi, a frozen copy of the Mozilla roots that depends on whatever version is installed (2026.06.17 here), and kept trusting `emSign ECC Root CA - G3` after the eMudhra compromise (2026-10) had distros remove it. `LLMClient` now passes a `truststore` SSL context (new dependency, `truststore>=0.10`), so it trusts what the OS trusts on Linux, Windows and macOS — as Pengy's `urllib` calls already did. Checked live: with the system store emptied (`SSL_CERT_FILE`), the client now refuses the connection instead of falling back to certifi. Web search is not covered: ddgs uses primp, whose wheels (up to 2.0.1) compile in a root list that still includes that root, and primp merges it with any CA file it is given; that needs a primp release built with webpki-roots >= 1.0.10.

## v1.12.4

- **An interrupted `pengy-cli` cleans up before it dies.** `pengy-cli` is mostly run by other programs as a one-shot subagent, and a caller that gives up on it sends SIGTERM (or SIGINT/SIGHUP). Python's default action killed the process on the spot, skipping the turn's cleanup: the running tool's process group (its own session, so the signal never reached it) kept running, a sudo askpass password file stayed in the temp directory, and the dangling `tool_calls` repair never ran. While a turn runs, SIGTERM/SIGHUP now unwind it the way Ctrl-C already did — the active tool's process group is killed, every live askpass helper is removed (`tools.cleanup_askpass_helpers`, backed by a registry the helper's own `cleanup()` also maintains), the in-flight API request is abandoned without waiting for it, and the chat is repaired and saved — and then the process re-raises the signal with its default action, so the caller sees exactly what it saw before (`returncode == -15`, shell status 143) and an interrupted run never exits 0. With `--output json`, stdout also gets `{"error": {"type": "interrupted", "message": …}}` so it stays a valid document. Ctrl-C during a REPL turn — a slash command such as `/task` included — now stops that turn and returns to the prompt instead of quitting the CLI; Ctrl-C at an empty prompt still quits. A second signal during cleanup ends the process at once; SIGKILL cannot be handled. Windows keeps its default handlers. Spec: “Interrupts and signals” in `spec.md`. Tests in `tests/test_cli_signals.py` (the real CLI against a stub endpoint).

## v1.12.3

- **A removed or submitted file chip no longer leaves a dangling Qt child.** `_remove_chip`/`_clear_chips` called `deleteLater()` on the chip without detaching it from the chips row, so the widget stayed in the row's child list until the deferred delete ran. With no event loop delivering `DeferredDelete` (a pytest run), a later widget teardown walked the freed chip inside `QObject::~QObject` and segfaulted -- the single-process full-suite crash in `test_tabs`. Each chip is now detached with `setParent(None)` before the deferred delete. Regression test in `tests/test_chat_input_drop.py`.

- **Unsupported image inputs are remembered per endpoint/model.** A confirmed unsupported-image API error now records a small persistent route entry in `image_rejections/`. Subsequent turns, new clients, tabs, and app restarts omit image parts for that same route instead of resending the original image and rejecting it again. Other endpoints/models are unaffected; malformed image URLs/formats and unrelated errors never set the flag. Original chat attachments remain available for viewing, export, and a different vision-capable route. The omission notice is attached once beside the first omitted image in the model-facing request, not appended as a new user message after every tool round. Delete the route entry (or the cache directory) to retry if provider capabilities change. Rust additionally removes attachment references before image rehydration. Cache schema/route keys are shared by all three editions; failed cache writes retain the observation in-process without failing the turn. Regression tests cover cross-turn suppression, fresh clients, switching routes/models, new `read_image` results, reset, and unrelated errors.

- **Retry pauses now end visibly on every surface.** The core emits `request_started` when a turn retry launches after backoff, and before context-summary requests. Desktop status returns to Thinking; the browser replaces stale “retrying in 0.9s” text with its live spinner; CLI progress resumes. Context-summary retries also emit live `retrying` notices. Progress events are not stored as assistant messages.
- **Retry chains share a 31-second admission window.** After the first retry is approved, further retry decisions must occur within 31 seconds. Existing attempt-count limits still apply. This limits repeated full-cost requests, but is deliberately **not a hard total wall-clock deadline**: an already admitted request retains its own timeout, and an approved Retry-After wait can extend beyond the window. At the default 300-second timeout, a full-length retry prevents approving another one. The same admission policy is used by the Rust edition.
- **Synchronous recovery progress is delivered live.** `LLMClient.chat(..., event_sink=...)` accepts a same-thread callback for summary progress that cannot be yielded from the synchronous recovery function. GUI, CLI, and web drivers supply it; yielded turn launch events are forwarded by the web worker as well. The announced summary delay is the actual delay used, rather than a separately randomized estimate.
- **GUI status follows core events, not delayed timers.** This avoids a stale retry timer changing a newer run on the same tab. Launch events from background tabs do not affect the active tab.
- **Regression coverage:** post-sleep launch ordering, live summary callbacks, expired chains, CLI callback wiring/output modes, web event forwarding, and GUI worker/tab status behavior.

## v1.12.2

- **`apply_changes` diffs stay small when the edits are far apart.** Rust and C++ editions only; Python uses `difflib`, which was never affected. The diff's line matcher fell back to "one replace" whenever the region between the first and last edit was too big for its LCS table (4M cells, about 2000 x 2000 lines), so two 2-line edits 2042 lines apart in a 4024-line `Cargo.lock` printed a single `@@ -358,2049 +358,2049 @@` hunk: every untouched line in between shown as removed and re-added, ~4100 lines of output for a 2-line change. A region over the cap is now split on lines that occur exactly once on each side (kept in order by a longest increasing subsequence, as patience diff does) and each gap is matched the same way, so the same edit prints two 7-line hunks in any size of file. Only a large region with no such line at all keeps the coarse replace. Python's `difflib` already did this.
- **A failed `does_not_contain` shows the line it matched.** Postconditions are plain substring tests over the whole edited file, comments and strings included, and the error only said "still contains forbidden text", so a guard that matched the caller's own docstring looked exactly like an edit that had left the bad code in, and got retried blind. The error now reads `postcondition 0: <path> still contains forbidden text at line 4: """No longer builds an httpx.Request.""" (+1 more)` (the line trimmed, a line over 160 characters cut to a window around the match), and the schema description says what the check tests. Identical text in all three editions.
- **A timed-out command returns what it printed before it was killed.** `run_bash` (local and `host=`), `run_powershell` and `run_python` threw the output away on timeout and returned only "Command timed out after N seconds", which is the worst case for a watcher or a long build: the last lines are what explain the hang. The result is now `Error: Command timed out after N seconds. Output before it was killed:` followed by the output, snipped and binary-guarded like any other. With no output the message is unchanged.
- **The web prompt lease no longer stops a run for time it was being watched, and covers questions.** `_await_user` kept counting while a browser was attached, so a prompt left open in a tab for more than 30 minutes stopped the run about 25 s after the tab closed, skipping the per-minute notices and claiming no browser had been attached all along. Attached time now never counts: the lease restarts when the last viewer leaves. `ask_user_question` still used a bare `wait()` and hung forever with no browser, so it now uses the lease like confirm and sudo. The viewer counter is updated under a lock (each SSE stream is its own request thread). Tests in `tests/test_unattended_prompts.py`.

## v1.12.0

- **Tool-call arguments are validated against the tool's own schema before anything runs.** Models — small local ones especially — routinely send arguments that are *almost* right: `"3"` for an integer, `"true"` for a boolean, a bare string where a list is expected, or a key in the wrong place. Until now each handler read only the keys it knew about, so a misplaced key (`dry_run` inside a per-file change) or a mistyped value (`dry_run: "true"`) was silently replaced by its default — and a "preview" wrote files. `tool_args.normalize_arguments` now runs once in `execute_tool`: unambiguous slips are coerced silently (a numeric string or integral float for an integer, `"true"`/`"false"` in any case or `0`/`1` for a boolean, a single value where an array is expected, a JSON-encoded string where an array or object is expected, an enum value in the wrong case), `null` counts as an absent key, and anything else rejects the whole call with an error naming the offending key — an unknown key at any depth (the error lists the valid keys, sorted), a missing required key, or a value that can't be coerced. Malformed tool-call JSON is reported to the model ("were not valid JSON") instead of running the tool with `{}`, and one level of double encoding is unwrapped. `ask_user_question` never reaches `execute_tool`; the harness checks it against the same schema first (`tools.validate_question_arguments`), so a malformed or empty `questions` list goes back to the model as an error instead of reaching the user as a broken form. The messages are identical across the three editions.
- **Writes are atomic.** `write_file`, `replace_in_file` and `apply_changes` no longer write a target in place: each stages a hidden temp file beside the target, checks and syncs it, copies the target's permission bits (and owner where allowed), then renames it over the target — so a failed write (disk full, quota) leaves the original intact and no stray file. Symlinks are followed (the link survives, its target is edited), a target the user made read-only is refused as a plain open would be, and a directory that won't allow a temp file falls back to a checked in-place write. `apply_changes` stages every changed file before renaming any (a staging failure reports "no changes applied" and discards all temps), and now returns a difflib-format unified diff (3 lines of context, every line newline-terminated) in all editions. Duplicate paths — including two spellings of one file, or a file and a link to it — are rejected.
- **Editing a Windows file no longer converts it to LF.** Files are read without newline translation, and when an exact-text edit (`old_str`, `old`, `anchor`) has no match as typed, contains `\n` but no `\r`, and the file uses CRLF, it is retried with CRLF and the replacement is written the same way.
- **`replace_in_file` gains `replace_all`.** `old_str` still has to match exactly once by default; the multiple-match error now points at `replace_all=true`, which replaces every occurrence and replies `✅ Replaced N occurrence(s) in <path>.` (zero matches is still an error).
- **`search_content` searches by content, not by extension.** An extension allowlist silently hid whole languages (`.cs`, `.vue`, `.tf`, `.ps1`), logs and extensionless scripts, and the model got "No matches" with no hint that the files were never searched. A file is now skipped only if it has a known binary extension, holds a NUL byte in its first 8 KB, or is over 10 MB; hidden directories and files are searched (`.github`, `.config`, `.env`) and only the noise list (`.git`, `node_modules`, `__pycache__`, tool caches, `.venv`, `.cache`, `*.egg-info`) is pruned, never the search root itself. Adds `ignore_case`, matches `file_glob` against the file name when it has no `/` and the root-relative path when it does, visits files in sorted order, and always reports how many files were searched and how many were skipped on a no-match reply.
- **`glob` matches the whole relative path.** `*` and `?` stay within one path segment, `**/` spans directories, and `{a,b}` lists alternatives. Hidden directories are walked only when the pattern names one (`.github/**/*.yml`) and hidden files only when the last segment starts with `.`; results are directories first (trailing `/`), then by path.
- **`download_file` never clobbers an existing file with a failed download.** The body streams into a hidden temp file that replaces the destination only once complete, so an HTTP error, size cap, stall or write error leaves any same-name file untouched (a successful download still overwrites).
- **Terser tool descriptions.** Descriptions now state only the contract a model wouldn't assume (what comes back, limits, what is skipped); "don't do X" guidance moved into the error the mistake produces, which costs tokens only when the mistake happens. The schemas (names, parameters, every description string, nested ones included) are byte-identical across the three editions. A canary eval on a local Qwen model (24 tasks) showed the terse set (−32% schema tokens) with no loss in pass rate.
- **A headless CLI run no longer reads as a refusal.** `ask_user_question` in a run with no TTY on stdin (`pengy-cli "…" < /dev/null`, scripts, CI) has nobody to answer, and "User cancelled the question." made models read it as a refusal and stop with nothing done. The CLI now sends `{"unavailable": true}` and the model gets `NO_USER_ANSWER`: take the clearly most reasonable option and state the assumption, but leave a pure guess undone and say what is needed. The wording was chosen by eval — "choose and continue" made the model invent a target value for "change the currency"; this version still acts where the repo makes one answer clear ("bump the timeout" → 60, stated) and stops where it doesn't.

## v1.12.1

- **Provider timeouts are retried, not fatal.** Pengy asks for the whole reply in one non-streaming request, so a timeout usually means the endpoint was *busy* — a single-slot llama.cpp server, a proxy whose upstream ran out of time, a slow engine whose prefill ate the budget — and until now it was the one failure with no recovery: the client is built with `max_retries=0` and only 429/529 were retried, so a single timeout ended the turn with "Could not reach … (timed out)". A **408 Request Timeout**, a **504 Gateway Timeout**, and the SDK's own deadline (`llm_timeout` elapsing with no answer at all) now re-send the request on the same backoff ladder as 429/529 (1s, 2s, 4s, honouring `Retry-After`), with a budget of **3 per request** — deliberately smaller than the 5 used for overload, because each attempt costs up to `llm_timeout` of wall clock and five at the 300 s default would hang a turn for ~25 minutes. Cancel is polled during every backoff sleep, so a long chain is escapable. Once the budget is spent the user gets the ordinary timeout message, unchanged. The context-recovery summary request gets the same budget (its prefill is exactly what blows the timeout on a slow engine). Plain connection failures — refused, DNS, TLS — are deliberately *not* retried: the endpoint is not there, and retrying only delays the "is your server running?" help. The `retrying` event gains `reason: "timeout"`, so the CLI, desktop and web now read "Timeout — retrying in 2.1s (2/3)" instead of "Overloaded". Core: `_MAX_TIMEOUT_RETRIES`/`_TIMEOUT_STATUSES`/`_is_timeout_error`/`LLMClient._pause_after_timeout` in `llm_client.py`; tests in `tests/test_timeout_retry.py`.

- **Transient endpoint failures no longer end a long task.** Three shapes used to be fatal on the first hit, which is exactly what a multi-hour task cannot survive: **500/502/503** (a proxy restart, a rolling deploy, a crashed upstream worker — answered for seconds, fatal instantly), a **connection that drops mid-task** (server restart, OOM kill, sleep/wake, a VM's address changing — indistinguishable from "your server is not running", and fatal in 0.0 s), and a **mid-turn history save** (a full disk threw away an answer the model had already produced and tools that had already run). 502/503 now retry 3 times and 500 once — deliberately, because a 500 is often the request's own fault and should not cost three waits — on the same ladder as 429/529. A connection failure is retried (3×, and these failures are instant, so it costs seconds) **only once this endpoint has answered in this session**: first contact keeps failing fast, because that is the case the "is your server running?" help is written for and a wrong URL should not cost three waits. Mid-turn saves are best-effort now: `save_chat_progress` reports failure instead of raising, the CLI/web report it once per run and keep going, and the answer still arrives. One rule binds the retries: **a retry never changes what the user is told about the failure** — when a retry itself fails with nothing more informative (a transport failure carries no provider message), the error that started the chain is reported, so "HTTP 500: boom" is not replaced by "connection refused". The `retrying` event's `reason` now covers `"server"` and `"unreachable"` alongside `"timeout"`, and the CLI/desktop/web label them "Server error" / "Unreachable" / "Timeout" instead of "Overloaded". Core: `_TRANSIENT_STATUSES`/`_MAX_TRANSIENT_RETRIES`/`_MAX_INTERNAL_RETRIES`/`_MAX_UNREACHABLE_RETRIES`/`_transient_retry`/`_chain_failure` and `LLMClient._endpoint_answered` in `llm_client.py`; `save_chat_progress` in `chat_manager.py`. Tests: `tests/test_timeout_retry.py`, `tests/test_save_resilience.py`.

- **A 200 that carries no answer is now a failed turn, in every edition.** Two shapes, one failure, and both used to look like success. **No `choices` at all** — the shape a proxy answers when it loses its upstream mid-generation — made Python die with `IndexError: list index out of range` (Rust and C++ said "No choices in API response" with no retry); now all three retry it **once** (the 500 reasoning: ride out a blip, don't pay three full-cost attempts for a deterministic answer) and then say what happened and what to check. **A message with neither content nor tool calls** ended the turn as a *completed answer*: the CLI exited **0** and the chat stored a blank assistant message that the next turn reads back as something the model said. It is reported as a provider anomaly (`kind: "empty"`) that is never stored as an assistant turn and exits non-zero, so an unattended run fails loudly. The message names the causes that are actually observed — a content filter, a proxy that lost its upstream, and the documented field case (BotTalk `ff4f1c1f`) of a reasoning model whose whole output allowance goes to reasoning tokens; when the reply carried reasoning, it points at the knobs that fix it (`output_token_limit`, `reasoning_effort`, a non-reasoning model). `finish_reason=length` stays on the existing generation-limit path, and an empty message *with* tool calls is still a normal round. Core: `EmptyResponseError`, `_MAX_EMPTY_RETRIES`, `_no_choices_help`/`_empty_reply_help` in `llm_client.py`; `ERROR_KIND_EMPTY`/`no_choices_help`/`empty_reply_help` in `llm_client.rs` and `llmclient.cpp`. Tests: `tests/test_empty_response.py`.

- **A prompt nobody can answer no longer strands a run.** Two shapes. **Headless CLI (cron, script, CI):** a tool call needing confirmation aborted the whole run at the first write tool, and the model was told "declined by user", which reads as a refusal — hours of work lost over one confirmation. It now tells the model the truth (`NO_USER_CONFIRM`: nobody is available to confirm, not a refusal, carry on) and the run continues, with one notice on stderr pointing at `tool_confirmation all|safe`. **Web worker with the tab closed:** a confirm/question/sudo prompt waits indefinitely (v1.11.4 removed the silent expiry on purpose), so with no browser attached the worker's thread stayed alive forever and the chat showed an active task forever. Prompts now have a *lease*: while a browser is attached they still wait indefinitely; with none attached, a notice is emitted each minute and after 30 minutes the run is stopped **with a notice** — announced, never a silent decline. Core: `NO_USER_CONFIRM` in `llm_client.py`; web `_await_user` + `WebWorker._viewers` + the non-terminal `notice` event. Tests: `tests/test_unattended_prompts.py`.

## v1.11.5

- **The token count advances during a turn, not only when it ends.** The sidebar's "Tokens: N in / M out" label and the web navbar badge only updated on `final_response`, so a long agentic turn showed a stale count until control returned to the user. `tool_request` and `question_request` events now carry the turn's running usage, and the GUI and web UI add it to the persisted chat total, so the count ticks after every model round. The value is display-only: the authoritative total is still written once, by `add_usage` on the final response, so repeated events cannot double-count and a failed turn leaves the stored total untouched.
- **Harness notices and turn errors no longer masquerade as assistant messages.** The context-recovery line and the failed-turn error text were appended as ordinary assistant messages, so they carried the "Assistant 🤖" label and read as answers. Both now render on their own highlighted card via new `notice` and `error` roles in `ChatView`, using fixed light/dark `notice_*` (info) and `error_*` (danger) surfaces — Bootstrap's `alert-info`/`alert-danger` colours, so the desktop matches the web. The tokens live only in the base themes, so every accent keeps them. The Rust and C++ editions get the same roles and colours, and their web UIs now show the same highlighted alert the Python web already had for context recovery (they previously rendered a plain grey status line that vanished on the next event).
- **The context-recovery notice is no longer invisible for tool-output compaction.** Full context recovery emits a `message`; the lighter tool-output compaction path emits none, and the Rust/C++ desktops required a non-empty message — so that path showed no notice at all, while the Python desktop fell back to a default line. All three desktops now fall back to the same text (`"Context recovery — full history retained."`).

## v1.11.4

- **Web tool-confirmation, `ask_user_question`, and sudo prompts no longer expire.** The web worker gave the confirmation/question prompts a hardcoded 300 s and the sudo prompt 120 s, after which it silently treated the wait as a *decline* — the tool did not run ("Tool execution was declined by user." / "User cancelled the question.") and the browser modal was left open on a turn that had already moved on. The CLI and GUI prompts wait indefinitely, so the web worker now does too: each wait blocks until the user answers or cancels. Stop still interrupts a pending prompt. There is no new setting — the behaviour simply matches the other surfaces.

## v1.11.3

- **Recover from short truncated replies, not just empty ones.** A `finish_reason: length` reply with a lead-in sentence (e.g. "Redoing it properly:") or a truncated tool call now triggers automatic context recovery when the provider reports fewer than 1,024 completion tokens (and fewer than `output_token_limit`, if set) — too short to be an output cap, so the window was nearly full. Previously only an empty reply qualified, and long agentic runs failed outright. The truncated reply is discarded and no tool from it runs. Longer or unreported completions still fail safely. Length errors now include prompt/completion token counts and say whether recovery was attempted.

- **Reserve the final context-recovery retry for history.** Attempt 4 prioritizes a summary of eligible older completed turns instead of allowing reasoning/tool reductions to consume the entire retry budget. If no eligible turns or insufficient summary-call budget exist, the last attempt remains available for tool compaction. Failed or non-reducing summaries stop safely; the active task, recent-turn protection, full transcript, and four-attempt limit are unchanged.

- **Long-running web tasks survive SSE expiry.** The Python web server now sends an unnumbered, nonterminal rotation frame when a stream reaches its one-hour lifetime instead of a terminal `Stream timeout` error. The browser reconnects to the existing worker from the last real event ID, uses capped exponential backoff with jitter for network failures, and clears pending retries on Stop/completion. Legacy timeout frames no longer advance the replay cursor. Prompts and tools are never resubmitted by reconnects.

## v1.11.2

- **Automatic context recovery.** On explicit context overflow or an empty length-truncated reply, progressively reduce a provider-only conversation view: omit historical reasoning text, preview/stub large tool results, then summarize old completed turns. Protect instructions, the active task/tool chain and recent turns; keep required continuation state and the full transcript. Bounded retries and tool-free summary calls never rerun completed tools. Durable validated checkpoints avoid restoring oversized history next turn; recovery notices explain what changed. Optional output-token allowance and recovery settings are documented in `docs/context-recovery.md`.

## v1.11.1

- **Report generation truncation instead of a successful blank answer.** Completions with `finish_reason: length` now fail clearly before tool execution or assistant-history persistence. Partial text is labelled incomplete in the error; truncated tool calls are never executed. No automatic retry or context reduction is attempted because a generation cap does not prove context overflow. Single-shot CLI returns exit 1 and a structured error in JSON mode. Token-budget and history-compaction policies are unchanged.

## v1.11.0

- **Per-tab reasoning effort and last-response throughput.** The GUI replaces Tool Confirm with an Effort selector saved with each chat. Global setting follows Settings; Provider default explicitly omits the reasoning hint. Minimal is no longer offered in GUI/web Settings or the tab dropdown. Last-response tok/s uses API output tokens divided by the final successful request wall time, including latency/prefill/reasoning but excluding tools and retry waits. The rate is saved separately from cumulative token totals; switching to an empty tab clears both displays. Tool-confirmation policy remains in Settings.

- **Reliable proxy continuation.** Preserve opaque proxy reasoning/continuation envelopes across tool calls and saved-chat resumes, even when visible reasoning preservation is off; drop model-bound proxy state when switching models.
- Coordinated v1.11.0 release across the Python, Rust, and C++ editions.

## v1.10.0

- **Native PowerShell on Windows (`run_powershell`).** On Windows the model now gets `run_powershell` for local commands instead of a `run_bash` that silently ran `cmd.exe`. It uses PowerShell 7 (`pwsh`) when installed and otherwise the Windows PowerShell 5.1 that ships with Windows (never `cmd.exe`). The tool description tells the model which version it has, and whether Pengy is running as Administrator: if not, admin-only steps are reported back to the user instead of attempted through `Start-Process -Verb RunAs` or `sudo`. Scripts are run from a UTF-8 temp file compiled with `[ScriptBlock]::Create`, so there is no command-line quoting, no execution-policy prompt, and no `-EncodedCommand` for endpoint security to flag. Output is plain UTF-8 text with no ANSI colour or progress noise, and a script that throws or fails to parse exits 1. On Windows `run_bash` is kept only for remote hosts (`host` is required); remote sudo works exactly as on Linux and macOS. Linux and macOS are unchanged.
- **Stop and timeouts work on Windows.** Killing a tool's process used `os.killpg`, which does not exist on Windows, so every timeout or Stop raised an error and left the command running. Windows now kills the whole process tree with `taskkill /T /F`.
- **No console flashes from the Windows GUI.** Tool subprocesses (PowerShell, ssh, Python) start without a console window, and `run_python` uses `python.exe` rather than `pythonw.exe` when Pengy was launched through `pengy-gui`, so scripts' output is captured.

- **Retire stale sudo and question dialogs with their worker.** If a tab's worker finished, was stopped, or was replaced while a sudo password prompt or an `ask_user_question` dialog it had raised was still open, the dialog lingered and answered a worker that was gone. Those prompts are now tracked against the worker that raised them and are dismissed when it exits, and queued questions from a retired worker are dropped.
- Coordinated v1.10.0 release across the Python, Rust, and C++ editions.

## v1.9.3

- **Image previews and save controls.** Drag and drop image files into the chat input, preview attached images before sending, remove individual images, and save images shown in chat to disk. Includes regression tests for drag-and-drop, image preview, and saving.
- Coordinated v1.9.3 release across the Python, Rust, and C++ editions.

## v1.9.1

- **Recover from aggregate context-limit errors without rerunning tools.** On an explicit provider context-overflow response (HTTP 400/413/422 with a recognized code or message), retry up to four times with a smaller *provider-only* copy of tool-result content: first keep head/tail previews, then replace older results with short stubs. Preserve assistant tool calls and matching IDs; keep the latest tool result until older candidates are exhausted. Full tool outputs remain in displayed and saved chat history, and no tool is executed again. If nothing can be reduced, return a clear error instead of treating an unrelated bad request as an overflow.
- The CLI shows `context_compacted` retry progress. Regression tests cover overflow recovery, unchanged history and tool-call pairing, bounded attempts, unrelated errors, and interaction with image-input fallback. Verified live against `fast`: a twelve-tool sequence recovered from three provider context-limit errors and completed.
- The configured per-tool output cap remains a separate safety limit; this recovery addresses the *combined* size of several individually permitted outputs. Proactive model-specific aggregate budgeting is not included.
- Refreshed `uv.lock` to match the current project metadata: CLI and web dependencies are included by default, while the optional desktop dependency uses PySide6-Essentials rather than the full PySide6/Addons package. Context-error detection also accepts older OpenAI SDK response shapes.

## v1.9.0

- **Remote sudo over ssh.** `run_bash` takes an optional `host`: the command runs on that machine over ssh (key-based login required), and `sudo` there works exactly like local sudo — explicit `sudo` plus `elevated=true`, a password prompt that names the host in the GUI, Web, and CLI, and delivery through a single-use `SUDO_ASKPASS` helper on the remote side, so the password is never on an argv or in the command's environment. Passwords are cached per host for the run and never offered to another host; a failed sudo authentication (local or remote) now discards the cached password instead of replaying it. Stop kills the remote command and cleans up its askpass directory.

## v1.8.6

- **Polished every CLI surface.** Rust panels now measure ANSI styling and complex emoji at zero/appropriate display width, so wrapped Markdown and tool output keep their right borders aligned. Python, Rust, and C++ preserve complex UTF-8 emoji in model output; C++ raw/JSON/silent output no longer leaks spinner control sequences.
- **More reliable web completion and documented SSE contracts.** Rust web now retains and replays events even when a fast turn completes before the browser opens its SSE connection. Python and C++ already use append-only per-chat logs independent of live subscribers; regression coverage now pins that behavior in all editions.
- **Skills onboarding is clearer.** The Skills guide and README point to [BotSkills](https://skills.catbee.ca), where users can inspect reusable complete skill packages, download and review them before installation, then activate them through `~/skills/` and `skill_index.md`.
- **Documentation now matches the shared application contract.** READMEs identify all 16 built-in tools and durable image attachment interop. The specifications now cover per-chat files plus rebuildable history index, legacy migration, cumulative usage, durable content-addressed attachments, bounded attachment context, and Tasks across GUI, CLI, and Web.

- **The defaults are local now, not OpenAI.** `base_url` is
  `http://127.0.0.1:11434/v1` — Ollama's OpenAI-compatible port, which needs no
  API key — and `model` is **empty**, because a local server ships no model of
  its own (a fresh `ollama list` is empty, so naming one would just fail on the
  user's first message). This is the audience the app is for: people running
  Ollama or llama.cpp on their own machine, not people with an OpenAI account.
  Existing `settings.json` files are untouched — anything you have already
  configured wins, and nothing is rewritten.
- **An unset model explains itself instead of being sent.** Until a model is
  chosen, `LLMClient.chat` raises a `ConfigError` (kind `config`) carrying
  `no_model_help()`: `/models` to list what the endpoint offers, `/model <name>`
  to pick one, `ollama pull <name>` if the list is empty, or Fetch Models in the
  GUI/Web UI. No request is made, so the endpoint never sees `model: ""`. The
  GUI sidebar and Web UI fall back to the first model the endpoint last
  advertised, so what they show is what a send will use.
- **An endpoint that never answers says so usefully.** With a local default, a
  connection failure is the likeliest first-run mistake, and `Error: Connection
  error.` is not an instruction. Local endpoints now get "Nothing answered at
  <url> — is your local model server running?" plus `ollama serve` and
  `/baseurl`; remote endpoints get "Could not reach <url>".
- **The OpenAI SDK's empty-key error can no longer reach a user.** The SDK
  refuses to build a client with an empty key — "Missing credentials. Please pass
  an `api_key` ... or set the `OPENAI_API_KEY` environment variable" — which is
  exactly the message the 1.8.4 work removed, and it is what a local-Ollama user
  got today. A keyless endpoint now uses the sentinel `not-needed`; a hosted
  provider still rejects that, and the rejection is still translated into
  Pengy's own `/apikey` instructions, so a real credentials problem is not
  hidden. `credential_help` also now says the default local endpoint needs no key.

- **Fixed: a failed turn reported success.** `pengy-cli` printed `Error: ...` to
  *stdout* and exited **0**, so scripts, cron jobs and anything parsing
  `--output json` saw a silent failure. A failed single-shot turn now writes the
  human message to **stderr**, emits a valid `{"error": {"type", "message"}}`
  document on stdout in json mode, and exits **2** for missing/invalid credentials
  or **1** for any other error. Interactive mode is unchanged and still exits 0.
- **Fixed: `--output json` stdout was not JSON.** The `⏳ Thinking…` spinner and the
  tool-call / tool-result blocks were written to stdout even in `json`/`silent`
  modes, which is why that output had to be *grepped* rather than parsed
  (`skills/ralph/loop.sh` still does). Decorative output is now suppressed in
  machine-readable modes, and the spinner is also skipped when stdout is not a
  terminal.
- **Missing/invalid credentials now explain Pengy's own configuration.** The raw SDK
  message told users to set `OPENAI_API_KEY` — an environment variable Pengy never
  reads, so following the advice changed nothing. Credential failures are detected
  (401/403, `AuthenticationError`/`PermissionDeniedError`, response phrasings) and
  replaced by instructions naming `pengy-cli /apikey`, `/baseurl`, `/model`,
  `/config`, the shared `settings.json` and the Web UI Settings page, plus an
  explicit note that env vars are not used. The translation lives in `llm_client`,
  so the CLI, Web UI and GUI all benefit (`llm_client.CredentialError`).

- **`pip install pengy` is now the complete CLI + Web experience.** `rich`,
  `flask`, `markdown` and `pygments` moved into the default dependencies, so
  `pengy-cli` and `pengy-web` work immediately with no extras — the same "it just
  works" a user gets from the `.deb` on the other editions. The Qt desktop GUI is
  now the *only* optional piece: `pip install "pengy[gui]"`. This keeps Qt off
  servers, containers and musl-based images, where it previously either was ~80 MB
  of dead weight or could not be installed at all (no PySide6 wheels for musl).
  Rationale: pip has no "default extra" and dependency extras are additive-only,
  so whatever is in `dependencies` is what *everyone* pays for.
- **GUI extra is ~70% smaller.** `pengy[gui]` now depends on
  `PySide6-Essentials` instead of the `PySide6` meta-package. The GUI imports only
  `QtCore`/`QtGui`/`QtWidgets`/`QtSvg`, all of which ship in Essentials, so
  `PySide6-Addons` (~175 MB Linux, ~332 MB macOS, ~168 MB Windows) is no longer
  downloaded. Verified by installing `pengy[gui]` into a clean venv and building
  the main window offscreen with Essentials alone.
- **First-run desktop notice.** pip cannot print anything at install time (a wheel
  install runs none of our code, and pip hides build-backend output unless `-v`),
  so the notice is shown on first run instead: `pengy-cli`/`pengy-web` print it
  once per machine and only on a TTY (cron/systemd stay silent), while `pengy`
  always explains itself when PySide6 is missing and exits 1. It points at both
  desktop paths: `pip install "pengy[gui]"` and the native build downloads.
  Silence permanently with `PENGY_NO_NUDGE=1`.
- `pengy[cli]` and `pengy[web]` are retained for compatibility but are now
  no-ops; `pengy[all]` and the new `pengy[desktop]` both mean "add the GUI".
- **New `pengy --install-launcher` / `--uninstall-launcher` (Linux).** pip only ever
  creates console scripts, so desktop integration has to come from the program:
  these write `~/.local/share/applications/pengy.desktop` (plus a 256x256 icon
  derived from the packaged 1176x1176 artwork) and refresh the desktop/icon caches.
  The `Exec` line is built from `sys.executable`, so it can never launch a different
  Pengy edition that happens to be earlier on `PATH`. Explicit invocation only, and
  it refuses to create an entry when PySide6 is missing (a menu icon that cannot open
  a window is worse than no icon). The generated entry passes
  `desktop-file-validate` with no hints — note `Network;Chat;`, not the two-main-
  category `Utility;Development;` that makes an app list twice in the menu.
- **`--install-launcher` will not silently replace someone else's entry.** If
  `pengy.desktop` already exists with different content — e.g. a launcher for a
  native AppImage build — installation fails and prints the existing `Exec=`/`Icon=`
  lines, so you can see what you would have lost; `--install-launcher --force`
  overwrites it deliberately. (Found the hard way: a hand-run install replaced the
  AppImage launcher on beholaptop on 2026-09-14. The test-suite conftest now also
  redirects `XDG_DATA_HOME` and aborts if it points at the real `~/.local/share`.)
- **New `pengy-gui` entry point (gui_scripts).** On Windows, a `gui_scripts` entry
  point is packaged with a console-less launcher, so shortcuts no longer show a black
  console window behind the GUI. `pengy` deliberately stays a console script (moving
  it would make `pengy --version` print nothing in a Windows terminal). When such a
  shortcut is launched without PySide6 installed, Pengy now shows a native message
  box instead of silently doing nothing.
- New module `pengy/core/nudge.py` (notice text + marker handling) with
  regression tests.

## v1.8.4

- **Fix: `run_bash` `elevated=true` without a `sudo` invocation no longer runs
  silently unprivileged.** `elevated` was only a guard for a literal `sudo`
  command word; a command with `elevated=true` and no `sudo` fell through and
  ran as the ordinary user — no password prompt, no elevation, no error. It now
  fails loudly with an explicit message, so every elevation stays an explicit,
  auditable `sudo` call. The `run_bash` tool description no longer implies that
  `elevated=true` elevates on its own. Regression tests added.

## v1.8.3

- **Reliable image attachments from every input path.** Content-addressed image
  objects intentionally have extensionless SHA-256 filenames. Image preprocessing
  now derives MIME type from the decoded image format rather than that filename,
  so PNG, GIF, WebP, and other stored images retain correct transport handling.
  Added regression coverage for extensionless attachment objects.

## v1.8.2

- **Version bump to keep all three Pengy editions in lockstep.** The C++ and
  Rust AppImages were crashing on Wayland-only compositors (niri/sway/Hyprland)
  because they shipped only the `xcb` Qt platform plugin; this release fixes
  that by bundling the wayland plugin and requiring `qt6-wayland` at build time.
  The Python edition ships as a pip package (no AppImage), so it is functionally
  unchanged here — this is a coordinated version bump only.

## v1.8.1

- **CLI: escape rich markup and sanitize ANSI/control in tool & error display.**
  Untrusted tool/compiler output was interpolated directly into rich markup, so a
  bracketed path (e.g. `tests/test_mediainfo.cpp(125)`) raised a `MarkupError`
  and stripped `[bracketed]` text from tool-result Panels. The error handler now
  escapes `{exc}`, the tool-request panel escapes the name/args, and tool output
  is rendered as literal `Text`. A new `_sanitize_display()` strips ANSI escape
  sequences (CSI/OSC/DCS/single-byte) and non-`\n`/`\t` C0/DEL control chars
  from what's shown on the tty, so injected terminal control sequences can't move
  the cursor or clear the screen — raw bytes sent to the model are unchanged, and
  emoji/wide glyphs pass through untouched. Covered by
  `tests/test_cli.py::TestMarkupSafety`.
- **About window & page.** A new `About` tab in the desktop Settings dialog and an
  `/about` web page — backed by a shared `pengy/core/about.py` — show the edition
  name + version, a short description, the project repo/website/license links, and
  a Catbee attribution, consistent across the CLI, GUI, and web.

## v1.8.0

- **Durable, content-addressed attachment storage** (attachment schema v1):
  chat JSON now stores small `sha256:` references; validated source bytes and
  bounded image derivatives live under `<config>/attachments/objects|derivatives`,
  written atomically and never stored as base64/data URLs.
- **Attachment rendering across the CLI, desktop GUI, and web UI.** CLI shows
  `[image: …]`/`[attachment: …]` labels and a read-only `/attachments` storage
  report; GUI and web render image thumbnails from a new
  `/attachments/<digest>/<derivative>` route, with an "attachment unavailable"
  placeholder for missing or unknown kinds.
- **Provider message handling improvements.** Provider data URLs are derived
  transiently only during request assembly, and only for the most recent
  `attachment_context_keep_turns` user turns (new config option, default 4).
  Legacy `[Image: filename]` strings remain plain text and are never inferred as
  attachment records.
- **Web chat export** now supports self-contained HTML and ZIP bundles
  (`/chat/<id>/export/html`, `/export/zip`) in addition to Markdown; both embed
  attachment images instead of referencing external paths.
- **Expanded attachment tests** (storage layout, missing/unknown kinds, legacy
  placeholders, markdown/html/zip exports).

## v1.7.3

- **Safer sudo handling.** `run_bash` now requires explicit `elevated=true` before invoking sudo, ignores sudo mentions in quotes/comments/data, and scopes cached sudo credentials to each web worker. Rust and C++ editions flush tool output before the hidden-password prompt for reliable terminal ordering.
- **Sudo password no longer sits in the child environment.** The `SUDO_ASKPASS` helper no longer receives the password through the environment; it's written to a private `0600` file that only the `0700` askpass script reads, so grandchildren / `printenv` can't observe it. Single-use and cleaned up on exit.
- **Binary guard for file/URL tool reads.** `read_file`, `read_multiple_files`, and `fetch_url` now reject content that decodes as UTF-8 but is actually binary (e.g. UTF-16 NUL-interleaved text) that would flood context, on top of the v1.7.2 command-output guard.
- **The LLM "retrying" (429/529) backoff event is now surfaced.** The CLI, Qt GUI, and web UI show it instead of hanging silently.
- **Delete-chat hygiene.** Deleting a chat now also trims it out of the legacy `chats.json` seed, so a later legacy re-import can't silently resurrect it.
- Tests added/updated for all of the above (including the resolve-attachments missing-path warning).

## v1.7.2

- **Binary output guard.** `_snip_tool_output()` — the shared truncation point
  for `run_bash`, `run_python`, `directory_tree`, `search_content`, and
  `glob` — now runs a `_looks_binary()` heuristic first: a NUL byte anywhere
  in the first 4KB, or a non-printable/control-char ratio over ~25%, blocks
  the output outright with a short diagnostic instead of loading a binary
  blob into context. `run_bash`/`run_python` decode command output leniently
  (`errors="replace"`) instead of strictly, so output that isn't valid UTF-8
  reaches the guard as text instead of raising.
- **Redact last message.** `chat_manager.redact_last_message()` pops exactly
  one raw message off the end of a chat per call, repeatable all the way to
  an empty chat. A popped tool result strikes its id directly from the
  assistant's `tool_calls` rather than falling through to
  `clean_dangling_tool_calls()`'s "cancelled" synthesis, which would
  regenerate an identical stub forever and never let redaction advance.
  Wired as `/redact [N]` in the CLI, a redact button in the Web navbar
  (`POST /chat/<id>/redact`, 409 while a turn is in flight), and a "Redact"
  button in the GUI input row.
- **Tasks in the CLI and Web UI.** Previously GUI-only; `/tasks` and
  `/task <#>` in the CLI, and a Tasks modal (`GET /tasks`, `POST
  /tasks/render`) in the Web UI, both routing the rendered prompt through the
  normal send path.
- **Cumulative token usage.** `chat_manager.add_usage()` accumulates each
  turn's token counts into `chat["usage"]` (persisted, not session-only
  state), so the running total for a chat survives reloads and tab switches
  instead of only ever showing the last turn's numbers. All three frontends
  show it next to the model/tool-confirmation status.
- **GUI: "New Chat" sidebar performance.** Two stacked costs scaling with
  total chat count made "New Chat" visibly slow with more than a couple dozen
  chats: `themed_icon()` rebuilt a 15-pixmap `QIcon` from scratch on every
  call even though every sidebar row requests the same `(name, color)` (fixed
  with an `lru_cache`), and `create_new_chat()` called `load_chat_list()`'s
  full clear-and-rebuild on every click (fixed with
  `ChatHistoryWidget.add_chat()`, a single-row insert). Fixing the full
  rebuild uncovered a real regression: `_close_tab()`/`_load_into_new_tab()`
  delete an abandoned empty "New Chat" from disk but never removed its
  sidebar row, previously masked by the full rebuild that ran right after —
  without it, closing an empty chat and clicking New Chat again left a
  permanent ghost row each time. Fixed with the matching
  `ChatHistoryWidget.remove_chat()`.
- **GUI: fixed a crash on `ask_user_question` and on any cancel.**
  `ChatWorker.__init__` never initialized `_question_event` /
  `_pending_question_response`, even though `run()`, `cancel()`, and
  `send_question_response()` all reference them — any model call to
  `ask_user_question`, or any worker cancellation at all (Stop, closing a tab
  mid-run, sending a new message while one's in flight), crashed with
  `AttributeError: 'ChatWorker' object has no attribute '_question_event'`.
- **GUI: quick-settings whitespace gap.** The "no cached model list" hint
  label was only text-cleared once populated, not hidden — an empty `QLabel`
  still claims a line of layout height, leaving a permanent gap above "Tool
  Confirm:". Now hidden outright when a model list exists.
- **Settings: two more UI scale options.** 110% and 135% added alongside the
  existing 75/100/125/150/175/200% steps.

## v1.7.0

- **Ask the user a question, interactively.** The web UI now surfaces
  `ask_user_question` in an interactive modal showing the model's options and a
  free-text "Other" field, and routes the answers (submit or cancel) back through
  a new `POST /chat/<id>/answer` endpoint. The assistant's preamble narration is
  also streamed live instead of only appearing after a reload.
- **Narration now renders before the tool cards.** The text the model writes
  alongside its tool calls is persisted with the turn but was dropped from the
  live run — and the reload path put it *after* the tool cards, the reverse of
  the order it was written in. All three frontends (CLI, desktop GUI, web) now
  render it live, and the reload path renders it first.
- **Web hardening:** tool cards are de-duplicated on SSE reconnect, and
  attribute content is escaped (`escAttr`) so model-supplied text can't break
  out of `title="…"` and the markup.

## v1.6.4

- **Incremental persistence — a turn reaches disk before it finishes.** Every
  message a run produces (assistant tool calls, tool results, question answers,
  final reply) is written to `chats.json` as it lands instead of only when the
  turn finishes; the user message is persisted up front before the model has
  answered. A crash, cancel, or API error mid-tool-loop used to silently drop
  the whole turn's tool calls while the user message stayed on disk.
- **Mid-run renames are preserved.** The web worker now saves with
  `save_chat_progress()`, which re-reads the on-disk title before each write, so
  a `/rename` landing during a run is no longer clobbered by the worker's stale
  in-memory snapshot.
- **Dangling tool calls are repaired on any run end.** The GUI and CLI now run
  `clean_dangling_tool_calls()` before their last save on every exit path
  (final response, error, cancel, Ctrl-C), synthesizing a placeholder tool
  message for any orphaned assistant `tool_calls` so the next request does not
  HTTP 400.
- New web tests (`TestIncrementalPersistence`) cover crash recovery, question
  answers, and mid-run renames.

## v1.6.3

- **Fix: Stop button left the sidebar status bubble stuck.** Pressing Stop cleared
the tab's thinking/tool-running state but never refreshed the quick-settings
status dot, so the bubble stayed on "Thinking…" (blinking red) or
"Running Tool…" (orange) instead of returning to green "Idle". The Stop handler
now repaints the status bubble, matching the normal completion and error paths.
Fixed in all three editions (Python, C++, Rust).

## v1.6.2

- **Persistent model list and per-tab model selection (desktop GUI):** the sidebar
  "Model:" field is now an editable dropdown, pre-populated from a persistent model
  list cached in `~/.config/pengy/models_cache.json` (shared across the Python, Rust
  and C++ editions). Each chat tab remembers its own model — stored on the chat
  record — overriding the global default, and the dropdown follows the active tab.
  Settings → Fetch refreshes and re-persists the list; a hint appears under the
  dropdown when no cache has been fetched yet.

## v1.6.1

- **Qt local-image rendering fix:** raw HTML `<img>` tags now render canonical
  `file:///…` local URLs correctly in the desktop chat view. The loader also
  accepts absolute local paths emitted by models.

- **Tooling updates:**
  - `download_file` now streams directly to a configurable directory (default
    `~/Downloads`), returns the saved path and byte size, overwrites same-name
    files, supports per-call `max_size_mb` limits (`0` = unlimited), and uses a
    120-second no-data stall timeout so large transfers can finish.
  - `fetch_url` and `read_multiple_files` now follow the configured global tool
    output limit; `fetch_url` also accepts a `max_chars` override.
  - `run_bash` and `run_python` accept an optional `cwd` working directory.
  - `search_content` matches literal text by default; pass `regex=true` for
    regular-expression searches. Tool descriptions now document their limits,
    safety behavior, and argument semantics more precisely.
- **Tool defaults and controls:** tool execution now defaults to 300 seconds
  (matching the documented setting), and the new `download_max_mb` setting
  controls the default download cap (100 MB by default, `0` = unlimited).

## v1.6.0

- **New `read_image` tool** — the agent can inspect local images (screenshots,
  photos, diagrams, charts, rendered plots) and attach them to the conversation
  so vision-capable models can describe what they show.
  - Images are decoded, preprocessed (resize/compress to configurable limits:
    `image_max_dimension`, `image_max_mb`, `image_quality`), and base64-encoded
  - Parked on `ToolContext` (not the tool return value) because OpenAI-compatible
    APIs only accept string content in `role: "tool"` messages
  - Attached as a follow-up user message with `image_url` parts after the tool
    loop completes
  - Added to `READONLY_TOOLS` safe-list for auto-approval in "safe" mode
  - Limits shared via `set_image_limits()` across all frontends
  - Full test coverage: image attachment, error handling, LLM loop integration
- **Graceful degradation for text-only models**: if the API returns HTTP 400
  because the model doesn't support vision inputs, the `image_url` parts are
  automatically stripped from all messages, a clarifying note is appended
  (`"[This AI model does not support image/vision inputs…]"`), and the
  conversation retries without the image — instead of crashing with a raw
  "API error (HTTP 400)" that kills the chat. Implemented in all three editions
  (Python, C++, Rust).
- **Fix: tool output truncation now cuts on line boundaries and separates file
  reads from command output**:
  - `read_file` / `read_multiple_files`: truncate from the head only
    (contiguous, no middle gap) — the head has imports/declarations, the rest
    can be paged via `offset`
  - `run_bash` / `run_python`: remain tail-biased (head + tail, middle snipped)
    — command echo at the start, errors at the end, disposable middle
  - Both seams cut on full line boundaries so the model never sees a broken
    half-line fragment it might try to "fix"
  - Whole-file reads that fit within the limit stay bare — no `[Lines X-Y]`
    header to parse
  - Truncated file headers now show the exact continuation offset for easy
    paging
  - Giant single-line files fall back to character-boundary cutting
- **Updated README screenshots** — new settings, templates, and main UI images.

## v1.5.9

- Fix web SSE reconnect race: events are now stored in an append-only log with
  monotonic IDs and `Last-Event-ID` resume, so a dropped connection can no
  longer lose the `final_response` and leave the UI stuck on "Thinking…".
- Mobile web layout fixes: removed the double-counted safe-area padding that
  created a gap below the input bar, allowed body scroll so Firefox Android can
  bring the focused input above the keyboard, and added a focus handler that
  forces the prompt into view when the on-screen keyboard appears.

## v1.5.7

- `run_bash` now authenticates sudo via `SUDO_ASKPASS` instead of piping the password to stdin — fixes sudo in pipelines (`echo x | sudo tee f`), with redirected stdin, after a command that reads stdin, and for the second and later `sudo` in one command
- Fixed `search_content` tool output limits — wasn't respecting the global snip setting
- `glob` tool now auto-extracts directory prefix from patterns like `~/src/*.rs`
- `QuestionDialog` sizes to fit content instead of scrolling

## v1.5.4

- Fixed `todowrite` and `apply_changes` tool schemas so the LLM generates valid calls
- Added schema-content tests to catch this class of bug automatically

## v1.5.3

- Fixed scrollbar jumping in chat view when new content arrived
- Refreshed the UI with consistent icon set (attach, close, delete, edit, file, image, new chat, play, refresh, save, settings, stop, tasks)

## v1.5.2

- Added `apply_changes` tool — multi-file transactional edits with dry-run diff preview
- Harmonized output limits across tools so `directory_tree` and `read_multiple_files` use the same global cap
- Raised default tool output limit from 50 KB to 250 KB (less context cramping)

## v1.5.1

- Added origin guard for web UI (CSRF/DNS rebinding protection) with `--trusted-host` flag
- Robust CLI argument parsing across all entry points
- Status dot in GUI sidebar shows live connection state

## v1.5.0

- **Three new tools** — `glob` (fast file matching that respects `.gitignore`), `todowrite` (structured task lists for multi-step ops), `ask_user_question` (lets the agent clarify instead of guessing)
- **Tabbed chat** — multiple concurrent sessions, each with its own worker thread
- Proper threading for tool execution — per-tab context means stopping one tab won't kill another

## v1.4.5

- Context management: tool results are now snipped (head + tail) when they exceed the configured limit, preventing context window blowout from large file reads or search results

## v1.4.4

- Chat history rewritten: each session stored as its own file + index.json for faster loading
- HTML render cache turned O(n²) re-renders into O(n) — big speedup for long conversations
- Sidebar performance improvements

## v1.4.3

- UI audit: better confirmation dialog labels, delete confirmations, auto-growing input field, tab completion in CLI, sticky scroll in web UI, narrower API key input, theme system prep

## v1.4.2 – v1.4.1

- Performance: faster chat load and render, cleaned up old hardcoded paths

## v1.4.0

- Configurable LLM timeout setting
- Mobile-friendly web UI
- Default tool timeout bumped from 60s to 300s

## v1.3.13

- Fixed `pengy-cli` single-shot mode — no longer hangs waiting for input after printing the answer

## v1.3.12 – v1.3.11

- Image preprocessing for LLM vision APIs (resize/compress before sending)
- Inline image rendering in web UI when skills generate pictures
- Exponential backoff on 429/529 HTTP status from LLM providers

## v1.3.6 – v1.3.5

- Reasoning traces now displayed for models that emit them
- CLI and Web UX/UI improvements
- Bugfixes for tool call display and orange bubble issue

## v1.3.3 – v1.3.1

- Added `--model`, `--output`, `--config-dir`, `--system`, `--no-browser` CLI flags
- Stop button in web UI
- Many GUI fixes

## v1.3.0

- **Theme system** — light/dark/system modes with accent colours, font scaling
- **Tasks** — reusable prompt templates with `%placeholder%` tokens
- Font scaling fixes

## v1.2.x

- Reasoning effort and reasoning history options for compatible models
- GitHub Actions CI/CD and automated PyPI releases
- Initial cross-edition interop documentation
