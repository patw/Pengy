# Pengy — Application Specification

## Overview

Pengy is a local-first AI agent application that connects to any OpenAI-compatible LLM API and gives the model a set of tools to operate on the user's machine. It provides three interfaces backed by the same core:

| Interface | Entry Point | Description |
|-----------|------------|-------------|
| **Desktop GUI** | `pengy/main.py` | Qt6 three-pane chat with markdown rendering, file attachments, multi-session sidebar |
| **CLI** | `pengy/cli/main.py` | Terminal REPL with slash commands or single-shot mode for scripting |
| **Web UI** | `pengy/web/main.py` | Flask server-side-rendered chat; SSE streaming (live replies, tool events); tool confirmation modals; responsive Bootstrap layout |

All three write to the same `~/.config/pengy/` directory — settings and chat history are shared.

---

## How to Read This Spec

This document exists so someone can build their own Pengy from it — in another language, with a
different UI, different libraries, and different UX choices. To make that possible, every section
is one of two kinds:

| Marker | Meaning |
|--------|---------|
| **Conformance: required** | Build it this way or it is not Pengy. Wire formats, on-disk formats, API invariants, tool contracts, and safety rules. Another edition must interoperate: all editions read and write the same `~/.config/pengy/` files, so a chat written by one must load in another. |
| **Conformance: reference** | This is *how the Python edition happens to do it*, recorded so you can see a working answer. Reimplement freely. Threading models, widget toolkits, prompt libraries, rendering, layout, and every class or method name are reference-only. |

Where this document names a Python symbol — `LLMClient.chat()`, `ChatWorker`, `QThread`,
`threading.Event`, `rich.prompt.Prompt.ask()` — treat it as an illustrative pointer to the
reference implementation, never as a requirement. The Rust and C++ editions satisfy the same
contracts with tokio tasks and `QWaitCondition` respectively.

**The required sections are:** Data Storage, Tools, Tool Execution Flow, LLM Loop Contract, and
the parts of Design Decisions that state an invariant rather than a preference. If you read
nothing else before writing code, read **LLM Loop Contract** — it is the part that is invisible
in a demo and fatal in production.

Two things this spec deliberately does *not* pin down, because they are yours to choose: how many
frontends you build (the Python edition has three; one is fine), and what your agent's personality
and default system message are.

---

## Technology Stack

*Conformance: **reference** — reimplement freely.*

- **Language:** Python 3.11+
- **GUI Framework:** PySide6 (LGPL)
- **CLI Framework:** `rich` (tables, panels, markdown rendering, prompts)
- **Web Framework:** Flask (threaded dev server; SSE streaming responses)
- **LLM Client:** `openai` Python SDK (streamed by default; non-streaming via `stream: false`)
- **Markdown Rendering:** `markdown` + `pygments` (syntax highlighting, desktop + web); `rich.markdown` (CLI)
- **Web UI:** Bootstrap 5.3 (responsive layout, light/dark via `data-bs-theme`, offcanvas sidebar)
- **Web Search:** `ddgs` (DuckDuckGo)
- **Storage:** JSON files in `~/.config/pengy/`

---

## Architecture

*Conformance: **reference** — reimplement freely.*

```
pengy/
├── main.py                    # Desktop GUI entry point (--install-launcher, --version)
├── assets/                    # icon.png, themed SVG icons, bundled starter skills
├── cli/
│   └── main.py                # CLI entry point — PengyCLI class (interactive + single-shot)
├── core/
│   ├── config.py              # Settings load/save + render_system_message()
│   ├── chat_manager.py        # Per-chat files + index; title_source, redact, usage
│   ├── chat_search.py         # Chat search (see "Chat Search")
│   ├── chat_title.py          # Edit Chat / Bulk Rename title generation
│   ├── llm_client.py          # OpenAI-compatible API client (generator protocol)
│   ├── tools.py               # Tool schemas (TOOLS), execution (execute_tool), sudo provider
│   ├── tool_args.py           # Tool-call argument validation and coercion
│   ├── task_manager.py        # Tasks (prompt templates)
│   ├── attachments.py         # Durable content-addressed image attachments
│   ├── image_utils.py         # Image preprocessing for vision APIs
│   ├── image_capabilities.py  # Remembered image-input rejections per endpoint/model
│   ├── context_pressure.py    # Context-size estimates calibrated by provider usage
│   ├── context_recovery.py    # Context-overflow recovery (never rewrites the transcript)
│   ├── context_windows.py     # Opt-in per-route context-window discovery
│   ├── model_cache.py         # Cached model list per base URL
│   ├── skills_install.py      # Detect, seed and announce a skills directory
│   ├── launcher.py            # Linux menu entry for pip/uv installs
│   ├── nudge.py               # First-run notice pointing at the desktop options
│   └── about.py               # Edition name, links and blurb for every frontend
├── ui/
│   ├── main_window.py         # Tabbed main window; wires all signals
│   ├── chat_history.py        # Left sidebar — search, chat list, quick settings
│   ├── chat_view.py           # Right-top — markdown chat renderer (QTextBrowser)
│   ├── chat_input.py          # Right-bottom — input field + attachment button
│   ├── chat_worker.py         # QThread worker driving the LLM generator
│   ├── settings_dialog.py     # Settings dialog (UI / LLM / Tools / Extras tabs)
│   ├── edit_chat_dialog.py    # Edit Chat: rename, Generate, Export as Markdown
│   ├── bulk_rename.py         # Settings → UI → Bulk Rename Chats
│   ├── tasks_dialog.py        # Tasks manager
│   ├── theme.py, icons.py     # Light/dark/accent theming, themed SVG icons
│   └── image_preview.py, image_save.py  # Chat image preview and Save As
└── web/
    ├── app.py                 # Flask app — routes, WebWorker, SSE streaming
    ├── main.py                # Web entry point (--host, --port, --trusted-host, --debug)
    └── templates/
        ├── base.html          # Bootstrap 5.3 base — theme, navbar, sidebar + search, CSS
        ├── chat.html          # Chat view — server-rendered history + SSE live updates
        ├── settings.html      # Settings form
        └── about.html         # About page
```

### Core Package (`pengy/core/`)

Pure Python — no Qt or terminal dependencies. Shared by both GUI and CLI.

| Module | Responsibility |
|--------|---------------|
| `config.py` | Load/save `~/.config/pengy/settings.json` with default merging; `render_system_message()` fills `{date}`, `{username}`, `{hostname}`, `{osinfo}` placeholders at call time |
| `chat_manager.py` | Per-chat CRUD and a derived history index under `~/.config/pengy/chats/`; imports legacy `chats.json` as a compatibility seed |
| `attachments.py` | Durable content-addressed image attachment references, source objects, display derivatives, and provider-message resolution |
| `llm_client.py` | `LLMClient.chat()` — a Python generator that yields `tool_request`, `assistant_tool_calls`, `tool_result`, or `final_response` dicts (plus `delta` / `reasoning_delta` view events and `stream_reset` when streaming). Callers `.send()` confirmation dicts back into the generator to resume after tool calls |
| `stream_markdown.py` | `stream_markdown_prefix(text)` — the settled-block boundary rule shared by the desktop, CLI and web live renderers |
| `tools.py` | 16 OpenAI function-calling tool schemas (`TOOLS`; 17 on Windows) and `execute_tool(name, arguments)`. Also manages `_sudo_password_provider` (callback set by UI or CLI) and `_tool_timeout` |
| `tool_args.py` | Validates and coerces every tool call's arguments against its schema before dispatch (see "Tools") |
| `chat_title.py` | One tool-free completion that titles a chat from its user/assistant text (Edit Chat, `/title`, Bulk Rename) |
| `chat_search.py` | Case-insensitive word search over titles and user/assistant text (see "Chat Search") |
| `task_manager.py` | Tasks — prompt templates with `%placeholder%` substitution (see "Tasks") |
| `context_*.py`, `image_capabilities.py`, `model_cache.py` | Context-pressure estimates and overflow recovery, opt-in context-window discovery, remembered image rejections, cached model lists |

### Desktop UI Package (`pengy/ui/`)

Qt6 widgets wired together in `main_window.py`. See [Desktop UI Layout](#desktop-ui-layout) below for details.

### CLI Package (`pengy/cli/`)

Terminal interface built on `rich`. See [CLI](#cli) section below for details.

### Web Package (`pengy/web/`)

Flask server-side-rendered interface. See [Web UI](#web-ui) section below for details.

---

## Desktop UI Layout

*Conformance: **reference** — reimplement freely.*

```
┌────────────────────┬──────────────────────────────────────────────────┐
│ [+ New Chat][⚙][☰] │                                                  │
│ [🔍 Search chats ] │           Chat View (Markdown)                   │
│                    │                                                  │
│  ─────────────     │  You 🧑                                          │
│  Chat 1            │  Can you list files in /tmp?                     │
│  Chat 2            │                                                  │
│  Chat 3            │  🔧 Using tool: run_bash [command=ls /tmp]       │
│                    │                                                  │
│  ─────────────     │  Tool output                                     │
│  Model: llama3.2   │  file1.txt  file2.py                             │
│  Effort: Global    │                                                  │
│                    │  Assistant 🤖                                    │
│                    │  Here are the files in /tmp: ...                 │
│                    │                                                  │
│                    │  ─────────────────────────────────────────────   │
│                    │  📄 notes.md  ✕                                  │
│                    │  [📎] [Type a message...                      ]  │
└────────────────────┴──────────────────────────────────────────────────┘
```

### Left Pane (Sidebar)
- **Top row** — **+ New Chat** (stretches), then **⚙ Settings** and **Tasks** as square icon buttons (tooltip + accessible name carry the label). Sharing one row frees the row the search box uses.
- **Search box** — see "Chat Search" below. Ctrl+K (or Ctrl+Shift+F) focuses it; Esc clears it.
- **Chat history list** — Scrollable, sorted newest first; click to load, right-click or trash icon (🗑) to delete; pencil to Edit Chat. While a message search is showing, the results list takes its place.

### Chat Search
Case-insensitive word matching over chat history, newest first. No index and no scoring: a scan of the per-chat files (~0.1–0.4 s for 360 chats / 112 MB), so it runs on **Enter**, off the UI thread, while typing only filters titles. Core: `pengy/core/chat_search.py`; the Rust and C++ editions must follow these rules exactly.

- **Query** — split on whitespace; `"double quotes"` keep a phrase as one word (inner whitespace collapsed to one space); words are lowercased (`str.lower()` / `to_lowercase()` / `QString::toLower()`) and de-duplicated. An empty query searches nothing.
- **What is searched** — the title, plus the text of `user` and `assistant` messages (string content, or the `text` parts of list content). **Not** tool calls or tool results: on a real history, raw-file matching hit 31 chats for "nfs" where 2 actually discussed it — the rest was tool output.
- **Match** — every word must appear somewhere in the chat (title or any searched message; words may be in different messages). Substring match, no stemming or accent folding.
- **Order** — first, chats whose *title* holds every word (from the index, no file read, `hits` empty), newest first; then the remaining chats with messages, newest first. Stop after 100 results and report `truncated`.
- **Pre-check** — before parsing a chat file, each word that is plain ASCII and contains no `"` or `\` must occur in the file's lowercased bytes, or the file is skipped. Other words can only be decided after parsing (Python writes non-ASCII as `\uXXXX`; every edition escapes quotes and backslashes).
- **Hits** — per chat, up to 3 messages containing words, preferring those holding more of the words, then earlier ones; returned in message order as `{index, role, snippet, spans}`. `index` is the position in `chat["messages"]`, which jump-to-message uses (below).
- **Snippet** — strip Markdown markers (```` ```lang ````, `**`, `__`, `` ` ``), collapse whitespace, take 80 characters starting 30 before the first matching word (shifted left at the end of the text), with `…` where cut; `spans` are `[start, end)` offsets of every word inside the returned snippet, for bolding, counted in **Unicode code points** (Python `str` indexing) in every edition — UTF-16 consumers (JS, `QString`) convert, or an emoji before a match shifts the bolding. If lowercasing changes the text's length, start at the beginning and return no spans.
- **Events** (`search_chats()`): `result` `{id, title, created_at, title_match, hits}`, `progress` `{scanned, total}` after each file, `done` `{results, truncated, cancelled}`; cancellation is checked between files.

Frontends: the desktop sidebar (typing hides rows whose title lacks a word; Enter shows results with snippets in place of the list, streamed with an `n/total` status; any edit or Esc returns to the list; clicking a result opens the chat); the web sidebar (same, results from `GET /search?q=` in one JSON response); the CLI `/search <words>`, which numbers results with their `/list` index so `/load <#>` opens one.

**Jump to message.** Opening a result with hits shows its hit messages instead of the end of the chat. Title-only matches (no hits) open normally.
- **Desktop** — clicking a result opens (or switches to) the chat, marks the words in each hit message (`search-hit` span: theme `selection` background, bold; only in the message body, not its label or reasoning), and scrolls so the first hit sits just below the top edge. Each rendered user/assistant message records its `chat["messages"]` index (`source`), including messages appended live, so this also works on an already-open tab. The view stops following new output until the user scrolls to the bottom or sends a message; sending clears the marks. If no hit is in the view (e.g. redacted since the search ran), the chat is just shown.
- **Web** — user and assistant turns carry `id="msg-<index>"` (index taken *before* the dangling-tool-call repair, which can insert placeholders). A result links to `/chat/<id>#hits=<i>,<j>&terms=<JSON array>`; on load (and on `hashchange`, for a result in the chat already open) the page wraps each word in the hit messages' text nodes in `<mark class="search-hit">`, scrolls the first into view instead of to the bottom, drops the hash with `history.replaceState`, and closes the phone sidebar.
- **CLI** — `/search` prefixes each snippet with `#N`, the 1-based message number `/show` uses. `/load <#> <N>` (a leading `#` on N is accepted) loads the chat and prints message N in full as plain text in a panel, the last `/search`'s words highlighted, instead of the last 3 messages; an out-of-range N says how many messages the chat has.

**Shared code across editions.** The web sidebar search script (`chat-search.js` in PengyR/PengyCPP `web/templates/`, inlined in Python's `base.html`) and the hit-revealing script (`search-hits.js`, inlined in Python's `chat.html`) are the same JavaScript in all three web UIs; the desktop sidebar (`chathistory.*`) and `chatsearch.h` are shared verbatim between the two Qt GUIs, with `ChatSearch::run()` implemented natively in PengyCPP (`chatsearch.cpp`) and over FFI in PengyR (`chatsearch_ffi.cpp` → `pengy_search_chats`).

### Rendering model output in the web UIs
Assistant text is untrusted (it can echo a fetched page) and the page that shows it can drive the whole API, so: raw HTML in a reply renders as text, never markup (Python removes Python-Markdown's `html_block`/`html` handlers; Rust and C++ escape before applying markdown), and a link or image keeps its URL only for `http`, `https`, `mailto`, `file` or scheme-less URLs (scheme compared after dropping whitespace/control characters and lowercasing). Link URLs may contain one level of balanced parentheses.
- **Quick settings panel** — Status dot, per-tab model and Effort selectors, cumulative chat token totals, and last-final-response tok/s. Tool confirmation remains in Settings.

### Per-chat Effort and last-response throughput (v1.11.0)

The desktop sidebar replaces the Tool Confirm display with an **Effort** dropdown; the
confirmation policy remains global and accessible in Settings. **Global setting** follows
`config.reasoning_effort`; **Provider default** explicitly omits the request hint. The offered
levels are `none`, `low`, `medium`, `high`, `xhigh`, and `max`, subject to provider support.
`minimal` is not offered in GUI/web Settings or the sidebar; legacy raw values remain readable.
Changes are saved immediately and apply to the next message, not an already-running worker.

The optional per-chat `reasoning_effort` string is an override: missing/null means use the
global setting, while `""` explicitly means omit the provider option. The optional numeric
`last_response_tokens_per_second` stores only the last final API response's throughput.
Both fields survive chat save/reload and cumulative-usage updates across editions; neither
is a provider message field. New chats omit both. Switching tabs refreshes effort and metrics,
including clearing token labels for an empty/unmeasured chat.

The core final-response event adds optional `tokens_per_second`: API-reported
`usage.completion_tokens` for that final response divided by monotonic wall time for its
successful HTTP request through complete body consumption. Do not divide accumulated turn
usage or time the whole tool loop. The rate includes latency, prompt processing, and reasoning;
it excludes preceding API calls, tool execution, human confirmation waits, and retry backoff.
No provider-specific generation-duration heuristic is used. Missing usage or invalid duration
means no rate (`—`); zero output tokens is a valid zero rate. The GUI saves the metric even
when final text is empty. Existing cumulative `chat.usage` remains separate.

### Right-Top Pane (Chat View)
- Markdown-rendered chat messages via `QTextBrowser`
- **User messages:** bold dark-blue "You 🧑" label, plain body text
- **Assistant messages:** bold dark-green "Assistant 🤖" label, HTML-rendered markdown
- **Tool calls:** a collapsible card per call — `▶ Tool: <name> [<args, truncated to 60 chars>]`, with *(running…)* until the result arrives or *(declined)*; click to show the arguments and output
- **Reasoning:** a collapsible card above the assistant message when the model returned reasoning
- **Live streaming (default):** the reply paints into the live bubble as the model writes — settled markdown blocks render as markdown, the growing tail as plain text; live reasoning uses the reasoning card, expanded while thinking and auto-collapsed once answer text starts; `final_response` replaces the bubble in one markdown render. A reasoning-only assistant message (a tool-call round writes no narration) still renders its reasoning card, live and on reload
- **Notice / error cards:** harness messages (context recovery, failed turns) on their own surface, never labelled as the assistant
- Syntax-highlighted code blocks (Pygments; the theme's style — friendly in light, monokai in dark)
- Follows new output by default and stays on the last line as it arrives. Scrolling back (wheel, keyboard, scrollbar) holds the reading position, and coming back to the bottom resumes following. Intent comes from real input events only — the view re-rendering itself must never flip the mode — and the position held is a document position, not a pixel offset, so output growing below it (or an image finishing its load above it) does not drag the view. A scrollbar drag defers re-rendering until the thumb is released. A search jump (see "Chat Search") marks the hit messages and holds position until the next send. Every render settles on the **laid-out** end of the document (`documentLayout()->documentSize()`, computed before returning), never on the scrollbar's own maximum: `setHtml()` resets the bar and reports a guessed range until Qt's lazy layout finishes, so settling on it painted the window at the wrong place and again a tick later — the streaming flash

### Right-Bottom Pane (Chat Input)
- **📎 Attach button** — Opens file picker; accepts text files (detected by extension, MIME type, and UTF-8 sniff) and images (JPEG, PNG, GIF, WebP); other binary files are rejected with an error dialog
- **Image paste** — Clipboard images are pasted directly into the chat
- **File chips** — Selected files shown as removable badges above the input (🖼 for images, 📄 for text); cleared after send
- **Text input** — Multi-line QPlainTextEdit; Enter to send, Shift+Enter for newline
- On send: each attached text file is injected as `[File: <name>]` plus a fenced code block before the user's text; images are imported as durable attachments (see "Durable image attachments") and sent as image content parts

---

## CLI

*Conformance: **reference** for the terminal implementation (prompt library, colours, layout).
The **slash-command set below is required** if you ship a CLI — it is kept identical across the
Python, Rust, and C++ editions so muscle memory and scripts carry over.*

The CLI provides two modes — interactive REPL and single-shot — both driven by the `PengyCLI` class in `pengy/cli/main.py`.

### Entry Points

```bash
# Interactive REPL
python -m pengy.cli.main
./run_pengy_cli.sh

# Single-shot
python -m pengy.cli.main "What is the capital of France?"
./run_pengy_cli.sh "List all files in /tmp"
```

### Invocation: where the prompt comes from

*Conformance: all three editions implement this contract (v1.17.1). Python is
the reference implementation and its `tests/test_cli_invocation.py` drives the
table end to end; the compiled editions pin the same rows as unit tests
(`plan_invocation()` in PengyR's `cli/src/main.rs`, `planInvocation()` in
PengyCPP's `cli/invocation.h`).*

A prompt is read from argv, or from stdin when stdin is a pipe or a redirected
file. Nothing is inferred from the *absence* of a prompt alone: a non-terminal
stdin with nothing on it is an error, never a REPL nobody can see or answer.

| stdin | prompt source | behaviour |
|:--|:--|:--|
| pipe or redirect, with content | stdin, as **one turn** | single-shot, **ephemeral** (fresh in-memory chat, nothing written) |
| pipe or redirect, empty | — | **exit 2**, `error: no prompt given on argv or stdin` |
| `/dev/null`, a closed descriptor, no stdin | — | **exit 2** — the cron/systemd case |
| a terminal, no prompt | — | REPL, resuming the newest chat |
| argv (`pengy-cli "q"`, `… -- "q"`) | argv | single-shot; history kept unless `--no-save` |
| `-i` / `--interactive` | argv prompt runs as the session's first line | REPL (the escape hatch for scripted `/command` sessions) |

Two rules carry the table, and both are easy to get wrong in a fix:

1. **Ephemeral keys on the prompt's *source*, not on "stdin is not a TTY".** A
   cron entry, a systemd unit and `< /dev/null` all run without a terminal, and a
   caller that passes its prompt as argv must keep recording history there. A
   prompt that arrived on stdin, and only that, makes the run ephemeral.
2. **An explicit state flag beats the piped default.** `printf … | pengy-cli -c`
   resumes and saves, and `-n` persists, because the caller asked.

The whole pipe is one turn. The REPL reads a line at a time, so before this a
three-line prompt became three API calls, each re-sending everything before it.

### Chat state: `--no-save`, `--new`, `--continue`

State is explicit in both directions. `--no-save` used to govern only the *write*
side, so a script could avoid persisting a chat and still inherit a 400k-token
conversation it never asked for; it now means "load nothing and save nothing",
including the empty record `create_chat()` used to leave behind.

| invocation | loads | saves |
|:--|:--|:--|
| `pengy-cli` (terminal, no flags) | newest chat | yes |
| `pengy-cli --new` | nothing | yes |
| `pengy-cli --no-save` | **nothing** | **no** |
| `pengy-cli --continue` | newest chat | yes |
| `pengy-cli -c --no-save` | newest chat | no (read the last session, dirty nothing) |
| `printf … \| pengy-cli` | nothing (piped default) | **no** (piped default) |
| `printf … \| pengy-cli -c` | newest chat | yes (explicit beats the default) |

In an ephemeral session nothing at all reaches the store — not the turn, not the
mid-turn progress saves, not a `/rename`, `/redact`, `/compact` or `/new`. The
chat lives in memory and is gone when the process exits.

### Interactive Mode

On startup:
1. Loads the most recent per-chat record from `chats/` (or creates a new one if none exist)
2. Shows a welcome panel with model name and tool confirmation status
3. Enters the REPL loop: prompt → send → stream generator → loop

The `_drive_generator()` method runs the LLM generator **in the main thread** (unlike the GUI which uses a QThread). Tool confirmation blocks on user input via `rich.prompt.Prompt.ask()` with a 3-choice menu: Execute / Yes to all this turn / Decline.

### Single-Shot Mode

1. Creates a throw-away chat (persisted unless `--no-save` is passed, or unless the prompt came from stdin)
2. Sends the prompt, drives the generator to completion, and exits
3. Useful for scripting: `pengy-cli "summarize this file" && pengy-cli "translate to French"`
4. The `--no-save` flag prevents single-shot chats from polluting the sidebar history, and a piped prompt is ephemeral by default

Flags: `--no-save`, `-n/--new`, `-c/--continue`, `-i/--interactive`, `--model NAME`, `--system MSG`, `--output pretty|raw|json|silent`, `--config-dir PATH`, `-v/--version`. `--model` and `--system` are in-memory overrides — they never modify `settings.json`.

### Interrupts and signals

*Conformance: **required**, identical across the Python, Rust, and C++ CLIs (POSIX; Windows keeps its defaults).*

Single-shot mode is mostly run by other programs as a subagent, and a caller that gives up on it sends SIGTERM, SIGINT or SIGHUP. While a turn runs, each of these:

1. kills the running tool's process group — tools run in their own session, so the signal never reaches them on its own, and they used to outlive the CLI;
2. removes any live sudo askpass helper (its 0600 password file would otherwise stay in the temp directory);
3. abandons the in-flight API request without waiting for it;
4. repairs dangling `tool_calls` and saves the chat, as every run-ending path does.

Then:

- **Single-shot**, or SIGTERM/SIGHUP in interactive mode: print `Interrupted by SIGTERM.` (etc.) to stderr — in `--output json`, stdout also gets `{"error": {"type": "interrupted", "message": ...}}` so it stays a valid document — and **die by that same signal**, re-raised with its default action. The caller sees exactly what it saw before the handlers existed (Python `returncode == -15`, shell status 143); in particular an interrupted run never exits 0.
- **Interactive Ctrl-C during a turn**: stop the turn, print `Interrupted.`, return to the prompt. Ctrl-C at the tool confirmation aborts the run, as before; anything typed before it is not an answer. Ctrl-C at the empty prompt still quits.

Exit is bounded: cleanup takes milliseconds, and if the main thread cannot get there (blocked in a prompt or a network-only tool) the edition ends the process itself about a second after killing the tool, restoring the terminal settings first. A second signal during cleanup ends the process at once. SIGKILL cannot be handled; a tool's grandchildren can still outlive a SIGKILLed CLI.

### Slash Commands

| Command | Description |
|---------|-------------|
| `/help` | Show the command reference table |
| `/new` | Start a new chat session |
| `/show [n]` | Show the full conversation (optional: last n messages) |
| `/tail [n]` | Show the last n messages (default 5) |
| `/rename <title>` | Rename the current chat (marks the title `"user"`) |
| `/title` | Generate a title for the current chat with the configured model (marks it `"model"`) |
| `/clear` | Clear the terminal screen |
| `/export [path]` | Export the current chat as Markdown |
| `/yolo [all\|safe\|none]` | Set tool confirmation: all (YOLO), safe (read-only), none — cycles if no arg |
| `/config` | Show current configuration (base URL, model, timeout, etc.) |
| `/model <name>` | Switch models (e.g. `/model llama3.2`) |
| `/models` | Fetch available models from the endpoint's `GET /v1/models` |
| `/baseurl <url>` | Change the API base URL |
| `/apikey <key>` | Set the API key |
| `/timeout <sec>` | Set tool execution timeout |
| `/agent <string>` | Set the user agent string |
| `/context-keep <n>` | Set context elision keep-turns (0 = keep all) |
| `/list` | List recent chats with index, title, message count, and creation date |
| `/load <index> [msg#]` | Load a chat by its `/list` index; with `msg#` (as `/search` and `/show` number messages), print that message instead of the last 3 |
| `/search <words>` | Search titles and user/assistant messages (see "Chat Search"); results are numbered with their `/list` index |
| `/delete <index>` | Delete a chat by its `/list` index |
| `/attach` | Show attachment help; use `@path` inline in a prompt |
| `/attachments` | Show durable attachment-storage usage (read-only) |
| `/tasks` / `/task <#>` | List or run saved prompt templates |
| `/redact [n]` | Remove the last raw message(s), repeatable to an empty chat |
| `/llm-timeout <sec>` / `/download-max <mb>` | Set LLM request timeout or default download cap |
| `/system [message]` | Show or set the system message template |
| `/compact` | Elide old tool results to free context window space |
| `/auto-compact [off\|auto\|<tokens>] [percent]` | Show or set proactive context compaction for the selected model; the percent is shared |
| `/about` | Show edition, version and links |
| `/quit`, `/exit`, `/q` | Exit the CLI |

### CLI Rendering

Built on `rich`:
- **Welcome:** `Panel.fit()` with app branding
- **Assistant response:** `Panel(Markdown(...))` with green border
- **Tool requests:** `Panel` with yellow border showing tool name and full JSON args
- **Tool results:** `Panel` with dim border, content truncated to 2,000 chars for display
- **Chat list:** `rich.Table` with #, title, message count, created columns
- **Config display:** `rich.Table` with setting/value columns
- **Sudo password:** `Prompt.ask(..., password=True)` — masked input
- **"Thinking…" indicator:** Overwritten with `\r` so the cursor sits on the same line
- **Live streaming (interactive terminal only):** deltas paint into a `rich` `Live` region — settled markdown blocks rendered as `Markdown`, the growing tail as plain text, reasoning dim under "Thinking…" while there is no answer yet — and the round ends by replacing the region with the same `Panel(Markdown(...))` the batch path prints (final answer and tool-call preamble are not printed twice). `--output json|raw|silent` and piped runs stay batched

---

## Web UI

*Conformance: **reference** — reimplement freely.*

The web interface is a single-user Flask application intended to be run on a personal server and accessed remotely (e.g. from a phone). SSL and authentication are expected to be handled by a reverse proxy (nginx).

### Entry Points

```bash
pengy-web                            # localhost:5000
pengy-web --host 0.0.0.0             # all interfaces (for nginx reverse proxy)
pengy-web --host 0.0.0.0 --port 8080
```

### Layout

```
┌──navbar: 🐧 Pengy  [model] [Confirm badge]  [⚙]──────────┐
│                                                             │
│  ┌─sidebar (260px)─┐  ┌─chat area──────────────────────┐  │
│  │  [+ New Chat]   │  │  message history (scrollable)  │  │
│  │  [🔍 Search   ] │  │                                │  │
│  │  💬 Chat 1 [×] │  │  User bubble (right-aligned)   │  │
│  │  💬 Chat 2 [×] │  │  🔧 tool card (collapsed)       │  │
│  │  💬 Chat 3 [×] │  │  Assistant bubble (markdown)   │  │
│  └─────────────────┘  │                                │  │
│   (offcanvas on mob.) │  ┌──input + [Send]────────────┐│  │
│                        │  └────────────────────────────┘│  │
│                        └────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────┘
```

- **Sidebar** — 260 px fixed column on md+ screens; offcanvas drawer on mobile. "New Chat" at top, then the search box (see "Chat Search"; Ctrl+K), then every chat with a delete button. Each row's chat bubble is the Edit Chat button (a pencil on hover): rename, Generate a title (`POST /chat/<id>/title/generate`, which only suggests), Export.
- **Theme** — follows the shared `theme_mode` through Bootstrap's `data-bs-theme` on `<html>`: explicit light/dark rendered server-side, `system` resolved by an inline head script before the stylesheets load and followed live. Colours beyond Bootstrap's own are `--pengy-*` tokens defined for both themes.
- **Chat area** — Server-rendered message history on page load; SSE appends new content live during generation.
- **Input** — Auto-expanding textarea; Enter to send, Shift+Enter for newline.
- **Navbar** — Shows current model, tool confirmation mode badge and cumulative token count; Tasks, Export and Redact Last buttons (a ⋮ menu on phones); gear icon links to settings. Double-click the title to Edit Chat.

### Message Rendering

| Message type | Appearance |
|---|---|
| User | Right-aligned rounded bubble |
| Assistant | Left-aligned bubble, full markdown + syntax highlighting (Pygments `friendly` in light, `monokai` in dark; see "Rendering model output in the web UIs" for what is never rendered as markup) |
| Tool request | Collapsed accordion card with amber left border; click header to expand args |
| Tool result | Injected into card body on completion; green border = done, red = declined |
| Reasoning | Collapsible card with a first-line preview, collapsed by default (same collapse pattern as tool cards); live streaming shows it expanded until answer text starts |
| Thinking | Spinner with "Thinking…" text, removed when response arrives |

While streaming (default), the worker's `delta` events paint a live bubble: a committed-markdown element (server-rendered HTML for the settled prefix, sent only when it changed) plus a plain-text growing tail, and a dim reasoning card while there is no answer text yet. `final_response` replaces the live bubble with the finished message (which carries the collapsed reasoning card in its `html` when the message has `reasoning_content`). `assistant_message`, `tool_request`, `question_request`, `stream_reset` and `error` clear the live bubble.

### WebWorker

`WebWorker` mirrors the GUI's `ChatWorker` pattern. It drives `LLMClient.chat()` in a daemon thread and communicates with the SSE endpoint via a `queue.Queue`. For tool confirmation it blocks on a `threading.Event` until the browser POSTs `/confirm`. For sudo it blocks similarly until the browser POSTs `/sudo`.

When streaming, it forwards the `delta` / `reasoning_delta` / `stream_reset` events onto the SSE log too, rendering the settled-block prefix to HTML (`_render_md`) as it grows. Every `delta` is self-contained state — the current tail plus the committed HTML when it changed — so a browser that reconnects mid-reply rebuilds the live bubble from whichever event it lands on, with no delta replay math.

The worker remains in the `_workers` dict until the SSE endpoint has drained its event queue, preventing a race condition where fast failures (e.g. bad API key) would be lost before the browser's SSE connection opened.

### Routes

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Redirect to most recent chat (or create new) |
| POST | `/chat/new` | Create a new chat session |
| GET | `/chat/<id>` | Render chat page (server-side history) |
| POST | `/chat/<id>/send` | Append user message, start WebWorker |
| GET | `/chat/<id>/stream` | SSE endpoint — streams events until final response |
| POST | `/chat/<id>/confirm` | Unblock tool confirmation (confirmed/declined/yolo) |
| POST | `/chat/<id>/sudo` | Provide sudo password to blocked worker |
| POST | `/chat/<id>/stop` | Cancel running generation for a chat |
| POST | `/chat/<id>/delete` | Delete chat and redirect to index |
| GET | `/chat/<id>/export` | Download the chat as a Markdown file |
| GET | `/chat/<id>/export/<fmt>` | Export bundle (with attachments) |
| POST | `/chat/<id>/rename` | Rename a chat (marks the title `"user"`) |
| POST | `/chat/<id>/title/generate` | Suggest a model-generated title (Edit Chat); saves nothing |
| POST | `/chat/<id>/answer` | Answer an `ask_user_question` card |
| POST | `/chat/<id>/redact` | Remove the last raw message (409 while a turn runs) |
| POST | `/chat/<id>/command` | Web slash commands (`/new /yolo /model /rename /title /export /help`) typed in the chat input |
| GET | `/search?q=<words>` | Chat search (see "Chat Search"): `{results: [...], truncated}` |
| GET | `/models` | Fetch available models from the endpoint (settings page Fetch button) |
| GET | `/tasks`, POST `/tasks/render` | List Tasks; render one with its placeholder values |
| GET | `/files?path=` | Serve a local file the model linked (`file://` links are rewritten to this) |
| GET | `/attachments/<digest>/<derivative>` | Serve a durable attachment's display derivative |
| GET/POST | `/settings` | View/update all config fields |
| GET | `/about` | About page |

### SSE Event Types

| Type | Payload | Browser action |
|------|---------|---------------|
| `assistant_message` | `html` | Append the narration the model wrote alongside its tool calls (includes the collapsed reasoning card when the message carries reasoning) |
| `tool_request` | `name`, `args`, `auto_approved` | Append tool card; if not auto-approved, show confirmation modal |
| `question_request` | `questions` | Show the `ask_user_question` card/modal |
| `tool_result` | `content`, `declined` | Update tool card body and badge |
| `delta` | `tail`, plus `html` only when the settled-block HTML changed | Update the live assistant bubble: committed markdown HTML + plain growing tail |
| `reasoning_delta` | `text` | Append live thinking to the live reasoning card; hidden once answer text starts |
| `stream_reset` | `message` | Discard the live bubble (mid-reply drop before the one retry); show a notice |
| `final_response` | `html`, `usage`, `cumulative_usage` | Replace any live bubble with the assistant bubble; update the navbar token count |
| `retrying` / `request_started` / `context_compacted` | reason, delay, attempt / — / message | Status line during backoff; notice card on compaction |
| `notice` | `message` | Harness notice card (never an assistant bubble) |
| `stream_rotate` | — | Server is cycling the SSE connection; reconnect with the cursor |
| `sudo_request` | `host` (string, or null for local) | Show sudo password modal naming the host |
| `error` | `message` | Append error alert, re-enable input |
| `keepalive` | — | SSE comment (`: keepalive`); browser ignores |

### Tool Confirmation Flow (Web)

```
SSE sends tool_request (auto_approved=false)
       │
       ▼
Browser shows Bootstrap modal (tool name + args JSON)
       │
       ├── Execute              → POST /confirm {confirmed: true}
       ├── Yes to all this turn → POST /confirm {confirmed: true, yolo_turn: true}
       └── Decline              → POST /confirm {confirmed: false}
              │
              ▼
       WebWorker._confirm_event is set → generator resumes
```

---

## Data Storage

*Conformance: **required**.*

### Settings File: `~/.config/pengy/settings.json`

```json
{
  "base_url": "http://127.0.0.1:11434/v1",
  "api_key": "",
  "model": "",
  "system_message": "You are a helpful assistant named Pengy. The current date is {date} and the user is {username} on host {hostname} which is {osinfo}.",
  "tool_confirmation": "none",
  "reasoning_effort": "",
  "preserve_reasoning": false,
  "context_keep_turns": 0,
  "attachment_context_keep_turns": 4,
  "ui_scale": 100,
  "theme_mode": "system",
  "theme_accent": "default",
  "user_agent": "PengyAgent/1.0",
  "llm_timeout": 300,
  "tool_timeout": 300,
  "tool_output_max_chars": 250000,
  "download_max_mb": 100,
  "image_max_dimension": 4096,
  "image_max_mb": 4.5,
  "image_quality": 85
}
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `base_url` | string | `http://127.0.0.1:11434/v1` | OpenAI-compatible API endpoint — a local Ollama server by default |
| `api_key` | string | (empty) | API key; a local server needs none |
| `model` | string | (empty) | Model name. No default on purpose: a local server ships no model, so an unset model makes Pengy print "pick a model" instructions (`/models`, `/model <name>`) rather than send `model: ""` |
| `system_message` | string | (see above) | Template; `{date}`, `{username}`, `{hostname}`, `{osinfo}` filled at send time |
| `tool_confirmation` | string | `"none"` | Tool confirmation mode: `"all"` (YOLO — skip all confirmations), `"safe"` (auto-approve read-only tools; confirm write/execute), `"none"` (confirm every tool) |
| `reasoning_effort` | string | `""` | Passed as `reasoning_effort` on API calls when set: `none`/`low`/`medium`/`high`/`xhigh`/`max` (legacy raw `minimal` remains readable) (`""` = provider default) |
| `preserve_reasoning` | bool | `false` | Keep reasoning fields (`reasoning_content`, `reasoning`, `reasoning_details`) on assistant messages sent back to the API |
| `stream` | bool | `true` | Python frontends: request a streamed completion and show the reply live as it arrives (settled markdown blocks format as they complete; the CLI's Live region and the web SSE stream do the same as the Qt view). `false` restores the classic all-at-once render. The persisted message is identical either way |
| `context_keep_turns` | int | `0` | Number of recent turns whose tool results are kept; older ones are elided to `[tool output from earlier turn elided]`. 0 = keep all. |
| `attachment_context_keep_turns` | int | `4` | Recent turns whose durable image attachments are resolved into provider requests; `0` sends no historical attachments. |
| `auto_context_recovery` | bool | `true` | Recover from a context-overflow error by summarising older turns into a checkpoint (see "Context-overflow recovery") |
| `recovery_keep_turns` | int | `3` | Most recent user turns kept verbatim when recovery summarises |
| `output_token_limit` | int | `0` | Output cap sent to the provider; `0` omits it. Must be smaller than the context window when one is known |
| `output_token_parameter` | string | `"max_tokens"` | Name the cap is sent under: `max_tokens` or `max_completion_tokens` |
| `context_window` / `context_windows` | int / object | `0` / `{}` | Context window in tokens: global, and per model (overrides) |
| `context_window_modes` | object | `{}` | Per-model proactive compaction mode: `off`, `auto` (discover the window), `explicit` (use `context_windows`) |
| `context_window_auto` | bool | `false` | Default to `auto` window discovery for models with no mode set |
| `compact_at_percent` | int | `75` | Compact proactively once a request reaches this percent of the window (1–100) |
| `empty_reply_thinking_off` / `…_models` | string / object | `""` / `{}` | How to retry with thinking off after an empty reply: `""` (don't), `reasoning_effort`, or `enable_thinking`; global and per model |
| `skills_dir` | string | `""` | Skills folder; empty means `~/skills`. Settings → Extras shows and edits it |
| `ui_scale` | int | `100` | Sets `QT_SCALE_FACTOR` on next launch (75/100/110/125/135/150/175/200); CLI ignores this |
| `theme_mode` | string | `"system"` | Theme for the desktop app and the web UIs: `"system"`, `"light"`, or `"dark"` |
| `theme_accent` | string | `"default"` | Desktop accent color: `default`/`blue`/`teal`/`green`/`orange`/`red`/`pink`/`purple` |
| `user_agent` | string | `PengyAgent/1.0` | User-Agent header for HTTP requests (downloads, URL fetches) |
| `llm_timeout` | int | `300` | HTTP timeout in seconds for each LLM API request |
| `tool_timeout` | int | `300` | Timeout in seconds for tool execution (-1 = no timeout) |
| `tool_output_max_chars` | int | `250000` | Tool output longer than this is snipped head+tail with a `[... snipped N chars from middle ...]` marker. 0 = no limit |
| `download_max_mb` | int | `100` | Default maximum download size for `download_file` in MB. Per-call `max_size_mb` overrides it; `0` = no limit |
| `image_max_dimension` | int | `4096` | Attached images are downscaled so neither side exceeds this (px) |
| `image_max_mb` | float | `4.5` | Attached images are re-encoded until under this size (MB) |
| `image_quality` | int | `85` | JPEG quality (0–100) used when re-encoding attached images |

### System Message Templating

`config.render_system_message(template)` is called at send time (not at save time), so `{date}` always reflects today. Variables:

| Placeholder | Source |
|------------|--------|
| `{date}` | `datetime.date.today().strftime("%B %d, %Y")` |
| `{username}` | `getpass.getuser()` |
| `{hostname}` | `socket.gethostname()` |
| `{osinfo}` | `f"{platform.system()} {platform.release()}"` |

### Chat storage: `~/.config/pengy/chats/`

**Conformance: required.** Each authoritative chat is one JSON file at
`chats/<uuid>.json`; `chats/index.json` is a rebuildable cache used for fast history listings.
The index contains only `{id, title, created_at, msg_count, preview, title_source}` summaries and
is never the source of truth. `title_source` is always written (null = absent on the chat); an
entry *without* the key (an older index) means "unknown — read the chat file". If it is missing, stale, corrupt, or loses a cross-process update, rebuild it by
scanning the per-chat files. Writes use temp-file plus rename.

A legacy `~/.config/pengy/chats.json` array remains a compatibility seed for older editions. Import
its chats when absent from the per-chat store; never append new turns to it. When deleting a chat,
remove its legacy entry too so it cannot be resurrected by a later import.

An authoritative chat is:

```json
{
  "id": "uuid-here",
  "title": "First message preview...",
  "messages": [
    {"role": "user", "content": "Hello"},
    {"role": "assistant", "content": "Hi there!"}
  ],
  "created_at": "2026-05-13T21:00:00",
  "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
  "reasoning_effort": "high",
  "last_response_tokens_per_second": 42.5,
  "model": "qwen3:8b",
  "title_source": "model"
}
```

Optional fields, each round-tripped by every edition: `usage`, `reasoning_effort` and
`last_response_tokens_per_second` (see "Per-chat Effort"), `model` (per-tab model override; absent
follows the global setting), and `title_source` — where the title came from: `"model"`
(generated: Edit Chat's Generate, `/title`, Bulk Rename), `"user"` (typed: Edit Chat Save,
`/rename`, web rename), or absent (the automatic first-message title, and every chat from before
the field). Bulk Rename only retitles absent ones ("rename all again" also redoes `"model"`, never
`"user"`), which makes it resumable; it re-reads each chat's own marker before spending a request,
and writes a title by re-reading the chat immediately before saving so it never writes back stale
messages. A frontend saving its in-memory copy of a chat adopts the on-disk title and
`title_source`, so a rename landing mid-run is not undone.

Only `user`, `assistant` (including those with `tool_calls`), and `tool` messages are persisted.
The optional `usage` object is the cumulative total for the chat, not merely its last turn. This
lets a chat reload and render without re-running tools, then continue from its stored messages.

### Durable image attachments: `~/.config/pengy/attachments/`

**Conformance: required for editions that support image attachments.** Chat messages store compact
attachment references in `message.attachments`, never base64 image data. An image reference uses
schema version 1 and a content ID: `{"v":1,"id":"sha256:<64 lowercase hex>","kind":"image",
"name":"...","media_type":"image/...","byte_size":N,"created_at":"RFC3339","image":{"width":W,"height":H}}`.

The immutable source bytes live under `attachments/objects/sha256/<first-two-hex>/<digest>`. Derived
safe JPEG representations live under `attachments/derivatives/sha256/<first-two-hex>/<digest>/` as
`image-display-v1.jpg` and `thumbnail-256-v1.jpg`. Validate the digest/path shape before serving or
loading; write objects/derivatives atomically and keep source files private. Preserve unknown fields
in references for forward compatibility. Resolve only bounded recent attachment turns into OpenAI
image content parts at request time; persisted history stays compact.
---

## Tools

*Conformance: **required**.*

All tools are defined in `tools.py` as OpenAI function-calling schemas (`TOOLS`) and executed via `execute_tool(name, arguments)`.

**Descriptions.** Tool and parameter descriptions state only the contract a model wouldn't assume (what comes back, limits, what is skipped); "don't do X" guidance lives in the error a mistake produces, which costs tokens only when the mistake happens. Every sentence must be true of the tool — a description that promises behaviour one edition lacks is a bug. The schemas (names, parameters, all description strings, nested ones included) are byte-identical across the three editions. A canary eval on a local Qwen model (24 tasks) showed the terse set (−32% schema tokens) with no loss in pass rate.

**Argument validation.** Before any handler runs, `execute_tool` checks the arguments against the tool's own JSON schema (`tool_args.normalize_arguments`; `tool_args.rs` / `Tools::normalizeArguments` in the ports). Unambiguous slips are coerced silently: a numeric string or integral float for an integer, `"true"`/`"false"` (any case) or `0`/`1` for a boolean, a single value where an array is expected, a JSON-encoded string where an array or object is expected, and an enum value in the wrong case. `null` counts as an absent key. Anything else rejects the whole call and nothing runs: an unknown key at any depth (the error lists the valid keys, sorted, and names a top-level key used in a nested object as "a top-level argument"), a missing required key, or a value that can't be coerced. Malformed tool-call JSON is reported to the model ("were not valid JSON") instead of running the tool with `{}`, and one level of double encoding is unwrapped. `ask_user_question` never reaches `execute_tool`; the harness checks it against the same schema first (`tools.validate_question_arguments`), and an empty `questions` list is also rejected, so a malformed call goes back to the model as an error instead of reaching the user as an empty or broken form. The messages are identical across editions.

**Safe writes.** `write_file`, `replace_in_file` and `apply_changes` never write a target in place. Each writes a hidden temp file beside the target (`.<name>.pengy-tmp-…`), checks every write, syncs it, copies the target's permission bits (and owner where allowed), and renames it over the target, so a failed write (disk full, quota) leaves the original intact and no stray file. Symlinks are followed: the link survives and its target is edited. A target the user made read-only is refused ("Permission denied"), as a plain open would; if the directory doesn't allow a temp file but the target is writable, the write falls back to a checked in-place write.

**Line endings.** Files are read without newline translation. When an exact-text edit (`old_str`, `old`, `anchor`) has no match as typed, contains `\n` but no `\r`, and the file uses CRLF, it is retried with CRLF line endings and the replacement text is written the same way, so editing a Windows file never converts it to LF.

### `read_file(path, offset=None, limit=None)`
Reads a local text file. Expands `~`. `offset` (1-based first line) and `limit` (line count) select a range; a long file is truncated at a line boundary with a header saying how many lines exist and how to continue with `offset`/`limit`, so paging is discoverable. Lines are counted the way `wc -l` counts them: a trailing newline does not add a line, so `"a\nb\n"` is 2 lines and `offset=3` is past the end. An empty file reads as an empty string. Binary files are refused (see the binary guard). Returns file contents or an error string.

### `read_image(path)`
Loads a local PNG, JPEG, GIF, WebP, BMP, or TIFF for the model to inspect. It produces an image
content part for the next provider request rather than pretending image bytes are ordinary tool text.
Large images are bounded by the configured image limits.

### `read_multiple_files(paths)`
Reads up to 20 files at once, each under a clear header. The per-file budget equals `tool_output_max_chars`; the total batch budget is five times that value. `0` disables these output limits. Binary files are rejected with a clear error.

### `write_file(path, content)`
Writes content to a file (see Safe writes). Creates parent directories as needed. Returns success or error.

### `replace_in_file(path, old_str, new_str, replace_all=False)`
Performs an exact string replacement in an existing file. `old_str` must match **exactly one occurrence** — if zero or multiple matches are found, the edit is rejected with specific line-number diagnostics, and the multiple-match error points at `replace_all`. With `replace_all=true` every occurrence is replaced and the reply is `✅ Replaced N occurrence(s) in <path>.` (zero matches is still an error). This is the preferred tool for targeted edits (safer than full rewrites).

### `apply_changes(changes, dry_run=False, postconditions=[])`
Applies a bounded, **transactional** set of exact-text edits across multiple files. Every operation is validated in memory first; if any one fails, **no file is written**. Use this instead of a sequence of `replace_in_file` calls when an edit must land atomically across files.

Each entry in `changes` is `{path, operations[]}`. Each operation has a `kind`:

| `kind` | Required fields | Behaviour |
|--------|-----------------|-----------|
| `replace` | `old`, `new` | Replace exact text |
| `insert_after` | `anchor`, `text` | Insert `text` at the end of the `anchor` match — a character splice, not a line insert |
| `delete` | `old` | Remove exact text |

Splicing, not line-aware: `insert_after` places `text` at the end of the matched substring, wherever that is. An anchor that does not end with a newline joins the first line of `text` onto its own line (`beta` + `INSERTED-1` becomes `betaINSERTED-1`); an anchor that does end with one joins the last line of `text` onto the next (`beta\n` + `X` becomes `beta\nXgamma`); and an anchor may end mid-token (`et` + `-MID-` becomes `bet-MID-a`). The first two stay valid text in `.env`, YAML, CSV, a Makefile or a commented-out setting, so the damage would be silent — so the result announces it, on a dry run and a real write alike: `note: insert_after joined text to the end of line 2 in <path>: the anchor does not end a line and text does not start with a newline. Start text with a newline to insert whole lines.` (`(+K more)` when `expected_matches` covers several joined locations; the other direction reads `joined text to the start of line N`). Start `text` with a newline — and end it with one when the anchor ends the line — to insert whole lines. The splice semantics are deliberately unchanged: inline and mid-token insertion is a legitimate effect that auto-newlining would break.

Every operation also accepts `expected_matches` (positive int, default `1`); the operation fails unless the match count is exactly that. `dry_run=true` returns the unified diff without writing. `postconditions` is a list of `{path, contains?, does_not_contain?}` checks evaluated *before* any write; a failed check aborts the whole transaction. Each check is a plain substring test over the file's whole edited text, comments and strings included. A failed `does_not_contain` names where it matched: `postcondition N: <path> still contains forbidden text at line L: <line> (+K more)`: the first match's line number, that line trimmed (a line over 160 characters is cut to the 160-character window starting 60 characters before the match, with `...` marking each cut), and `(+K more)` only when there are further non-overlapping matches.

Safety limits (rejected with an error if exceeded): 20 files, 100 total operations, 1,000,000 total bytes, 256,000 bytes per individual text block. Paths are expanded, resolved to absolute with symlinks followed, and must already exist; duplicate paths in one call — including two spellings of one file, or a file and a link to it — are rejected (combine the operations instead). Each entry accepts only `path` and `operations`; `dry_run` or `postconditions` inside an entry is rejected by argument validation rather than ignored.

Writing is two-phase: every changed file is staged to a temp file first (a staging failure discards all temps and reports "no changes applied"), then the temps are renamed over their targets. Returns a unified diff (difflib format, 3 lines of context, every line newline-terminated) on success and for `dry_run`, in all editions. The Rust and C++ editions match lines with an exact LCS while the region between the first and last change fits a 4,000,000-cell table; a larger region is split on lines occurring exactly once on each side (longest increasing subsequence, as patience diff) and each gap matched the same way, so far-apart edits stay separate small hunks. Only a large region with no such line is reported as one replace.

### `run_bash(command, cwd=None, elevated=False, host=None)`
Executes a bash command via `subprocess.Popen` in its own process group. An optional `cwd` is expanded and must name an existing directory. Timeout configurable via `tool_timeout` (default 300s). Captures stdout and stderr.

**sudo support:** If the command contains `sudo`, the password provider callback is invoked. In the GUI this shows a `QInputDialog`; in the CLI it uses `Prompt.ask(..., password=True)`. The password reaches sudo via `SUDO_ASKPASS` (every `sudo` rewritten to `sudo -A`; see Design Decisions), not stdin — the command's own stdin is `/dev/null`. The password prompt line is stripped from stderr. Cancelling returns a cancellation message to the LLM. The password is cached for the duration of the LLM run (so multi-step sudo workflows within one turn don't re-prompt) and cleared when the run completes.

"Contains `sudo`" means a lexical pass over the command, not a substring test, and all three editions must agree case for case (shared table, `test_sudo_span_parser_matches_the_shared_case_table`; Rust `sudo_span_parser_matches_the_python_case_table`): a mention in a quoted string, a comment or a heredoc **body** is data, not an invocation, and nothing there may cause a prompt or a rewrite. A **here-string** (`<<<`) opens no body and `<<-` names the same delimiter as `<<`, so neither may swallow the rest of the command — a genuine `sudo` after one must still be seen. `command sudo …` and `env … sudo …` count as invocations; `sudo` inside a subshell (`( … )`) does too. A heredoc body that never terminates swallows the rest of the command, which is bash's own reading.

**Remote execution (`host`):** with `host` set, the command runs on that machine over ssh instead of locally (see Design Decisions, "Remote sudo"). `cwd` is then a remote path. The sudo rules are identical — explicit `sudo` plus `elevated=true` — and the provider is called with the host, so the prompt names the machine. Passwords are cached per host (`None` = local) and never offered to another host; a failed sudo authentication (classic sudo or sudo-rs wording) discards that host's cached password and says so in the result.

**Windows:** `run_bash` is remote-only on Windows — `host` is required in the schema and a local call is rejected with a pointer to `run_powershell`. See below.

### `run_powershell(command, cwd=None)` (Windows only)
Exposed instead of a local `run_bash` on Windows; POSIX editions never list it. One local-shell tool per platform, named for the shell it really runs, because the tool name is the strongest hint a model gets about which syntax to write. No shell translation in either direction.

**Resolution:** `pwsh` on PATH (PowerShell 7), else `powershell` on PATH, else `%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe` (Windows PowerShell 5.1, present on every Windows 10/11). Never `cmd.exe`. If none is found the tool returns an error naming what was searched. The tool description names the resolved version (5.1 gets a short list of syntax differences from 7) and the process's elevation state.

**Privilege:** commands run with Pengy's own token. There is no elevation flow: if Pengy is not running as Administrator, the description tells the model that admin-only work (HKLM, services, SYSTEM scheduled tasks, firewall, Windows features) will fail and that it must not try `Start-Process -Verb RunAs` or `sudo`, but tell the user to restart Pengy with *Run as administrator*.

**Invocation:** the script is written to a UTF-8 temp file (`pengy-*.ps1`, deleted afterwards) and run as `<ps> -NoLogo -NoProfile -NonInteractive -Command <prelude>`, where the fixed prelude reads that file with an explicit UTF-8 encoding and runs it through `[ScriptBlock]::Create`. This avoids `-File` (blocked by the default Restricted execution policy on client SKUs; `-ExecutionPolicy Bypass` is flagged by EDR), avoids `-EncodedCommand` (a well-known malware indicator that corporate EDR blocks), and keeps every model-authored byte off the command line. The prelude contains no double quotes. It also:
- sets `$ProgressPreference = 'SilentlyContinue'` (progress records otherwise leak onto redirected output, as CLIXML on 5.1);
- sets `$PSStyle.OutputRendering = 'PlainText'` when present (pwsh 7 emits ANSI colour into pipes);
- sets `[Console]::OutputEncoding` (inside `try`) and `$OutputEncoding` to UTF-8 without BOM, and output is decoded as UTF-8;
- exits 1 with the parser message if the script fails to parse;
- otherwise exits with `$LASTEXITCODE` (the last native command's code, reset to 0 first), or 1 if the script throws; `exit N` in the script ends the process with `N`.

stdin is `/dev/null` (`NUL`), and the process gets `CREATE_NO_WINDOW` so the console-less `pengy-gui` launcher never flashes a console. Timeout and Stop kill the whole tree with `taskkill /T /F` (see Tool execution safety net).

### `run_python(code, cwd=None)`
Writes code to a temp file and executes it with the interpreter running Pengy (`python.exe` in place of `pythonw.exe` when launched via `pengy-gui` on Windows). An optional `cwd` is expanded and must name an existing directory. Timeout configurable via `tool_timeout` (default 300s). Captures stdout and stderr.

### `web_search(query, max_results=5)`
Searches the web using DuckDuckGo (`ddgs`). 5-second hard timeout on the search call. Returns numbered results with title, URL, and snippet.

### `download_file(url, filename=None, dir=None, max_size_mb=None)`
Streams an HTTP(S) file to `dir` (default `~/Downloads/`), deriving the filename from the URL when needed. The body streams into a hidden temp file that replaces `dest` only once complete: an existing same-name file is overwritten by a successful download and never touched by a failed one (HTTP error, size cap, stall, write error). The default size cap is `download_max_mb` (100 MB); `max_size_mb=0` disables the cap. Uses the configured `user_agent` and a 120-second no-data stall timeout.

### `fetch_url(url, max_chars=None)`
Fetches a URL and returns its text content. HTML is stripped to readable text (scripts, styles, and head removed via `HTMLParser`). Responses are limited by `tool_output_max_chars` by default; `max_chars` overrides the limit and `0` disables it (subject to the 2 MB response cap).

### `directory_tree(path, max_depth=3, show_hidden=False)`
Shows a visual tree of the directory structure. Skips common noise directories (`.git`, `node_modules`, `__pycache__`, etc.) by default. Entries capped at 500; output capped at 40,000 characters. Uses Unicode box-drawing characters (├── └── │).

### `search_content(pattern, path, file_glob=None, context_lines=0, max_results=50, regex=False, ignore_case=False)`
Searches for text in files under a directory, or in a single file. Matching is literal by default; set `regex=true` to interpret the pattern as a regular expression (invalid regexes return an error). Returns matching lines with file path, line number, context lines, and a `▸` marker on matched lines. Results are grouped into contiguous regions to avoid duplicate context, and `max_results` counts those **regions, not matched lines**: one run of adjacent matches is a single block however long it is, so `max_results=5` over a log where every line matches returns one long block rather than five. A capped directory search says `(results truncated)` in its summary line; a capped single-file search ends with `(results truncated at N match blocks; raise max_results or narrow the pattern)`. Matching is case-sensitive unless `ignore_case=true`.

Every file is a candidate regardless of extension: a file is skipped only if it has a known binary extension, contains a NUL byte in its first 8 KB, or is over 10 MB. (An extension allowlist used to hide whole languages — `.cs`, `.vue`, `.tf`, `.ps1` — plus logs and extensionless scripts, and the model got "No matches".) Hidden directories and files are searched (`.github`, `.config`, `.env`); only the noise directories (`.git`, `node_modules`, `__pycache__`, tool caches, `.venv`, `.cache`, `*.egg-info`) are pruned, and never the search root itself. Files are visited in sorted order. `file_glob` matches the file name when it has no `/` (`*.py`, `*.{js,ts}`) and the path relative to the root when it does (`src/*.py`, `**/test_*.py`). A no-match reply always reports how many files were searched and how many were skipped as binary or over 10 MB, and says when `file_glob` matched no file at all.

### `glob(pattern, path=None)`
Finds files matching a glob pattern against the whole relative path: `*` and `?` stay within one path segment, `**/` spans any number of directories, `{a,b}` lists alternatives. Skips `.gitignore`-style directories (`node_modules`, `__pycache__`, `.git`, `venv`, `build`, `dist`, `target`, etc.). Hidden directories are walked only when the pattern names one (`.github/**/*.yml`), hidden files only when the last segment starts with `.` (`**/.env`). Returns up to 200 matches, directories first (with a trailing `/`), then by path, files with human-readable sizes. Prefer this over `run_bash('find ...')` or `run_bash('ls ...')` — it's faster, safer, and respects project boundaries.

### `todowrite(todos)`
Creates and updates a structured task list for tracking progress during complex multi-step operations. The LLM must send the **complete** list every time — not incremental updates. At most one task may be `in_progress` at any time (zero is allowed); tasks may be `pending`, `in_progress`, or `completed`. The tool validates these rules and echoes back the formatted list with status icons (`[ ]`, `[→]`, `[✓]`). This gives the LLM a persistent scratchpad that survives context window limits and tool-call round-trips.

### `ask_user_question(questions)`
Asks the user one or more multiple-choice questions to clarify requirements, gather preferences, or resolve ambiguity. Each question includes a short header, the question text, and a list of options with descriptions. This tool should be used when instructions are vague, multiple valid approaches exist, or the LLM needs a decision before proceeding. The harness handles rendering the form and returning the user's choices — this tool should never reach `execute_tool` directly.

The description says when to use it: instead of guessing when the request is ambiguous, or when what the model found contradicts what the user said. (An eval of wrong-premise requests — wrong file, wrong setting, "delete this unused file" when it is used — showed this cue is what makes local models push back instead of complying.)

**No user to ask.** A CLI run without a TTY on stdin (`pengy-cli "…" < /dev/null`, scripts, CI) has nobody to answer, and a cancel would be wrong: models read "User cancelled" as a refusal and stop with nothing done. The frontend sends `{"unavailable": true}` instead, and the model gets `NO_USER_ANSWER`: take the clearly most reasonable option and state the assumption, but leave a pure guess undone and say what is needed. The wording was chosen by eval: "choose and continue" made the model invent a target value for "change the currency"; this version still acts where the repo makes one answer clear ("bump the timeout" → 60, stated) and stops where it doesn't. The text is identical in all three editions.

**No user to confirm.** The same rule applies to tool confirmation: a headless frontend sends
`unavailable: true` and the model gets `NO_USER_CONFIRM` — explicitly *not* a refusal, so the
run carries on where the choice is clear and never claims the tool ran. Aborting the run at the
first write tool, and auto-approving it, are both wrong.

---

#### Why These Three Tools?

The original 11 tools cover filesystem operations, code execution, web access, and codebase exploration — the mechanical layer of an agent. `glob`, `todowrite`, and `ask_user_question` address the **cognitive** and **interaction** gaps:

- **`glob`** replaces the common anti-pattern of the LLM calling `run_bash('find . -name "*.py"')` or `run_bash('ls -R')`, which is slow, noisy, and often misses `.gitignore`-style exclusions. `glob` is fast, structured, and respects project boundaries — the agent gets exactly what it needs in one call.
- **`todowrite`** gives the LLM a persistent scratchpad that survives context-window truncation and tool-call round-trips. Without it, the LLM either repeats work after context elision or drifts from its plan across multiple turns. The structured format (exactly one in-progress, send the full list) was deliberately chosen over free-form notes because it forces the model to maintain a single source of truth.
- **`ask_user_question`** closes the loop on ambiguous requests. Before this tool, the LLM had to either guess or produce a long-winded "I need more information" response that the user then had to manually address in a follow-up message. Now the agent can pause, ask a structured question, and resume with the answer — turning vague prompts into precise results without breaking the conversation flow.

`apply_changes` was added later for the same reason at the *filesystem* layer: a multi-file refactor expressed as N separate `replace_in_file` calls can fail halfway, leaving the tree in a state neither the user nor the model expected. Making the whole edit set transactional — validate everything in memory, write only if all of it holds — means a failed edit is always a no-op the model can retry cleanly.



## Tool Execution Flow

*Conformance: **required**.*

```
LLM responds with tool call(s)
       │
       ├─ tool_confirmation = "all" ──► show tool + args → execute → feed result → loop
       │
       ├─ tool_confirmation = "safe" & tool is read-only ──► auto-approve → execute → loop
       │
       └─ Otherwise
              │
              ▼
        Confirmation dialog (tool name + full args JSON)
              │
              ├── Execute              → execute → feed result → loop
              ├── Yes to all this turn → execute (yolo for rest of this LLM round-trip) → loop
              └── Cancel / Decline     → "Tool execution was declined by user." → loop
              └── No user available    → NO_USER_CONFIRM (headless: not a refusal) → loop
```

Both the GUI and CLI "Yes to all this turn" auto-approves all remaining tool calls
from the current API response (it resets on the next assistant message with tool_calls).

### Desktop Flow

The `ChatWorker` (a `QObject` moved to a `QThread`) drives `LLMClient.chat()` via the generator protocol. For tool confirmation and sudo password prompts, the worker blocks on a `threading.Event` while the main thread shows the dialog. The main thread unblocks the worker via `send_confirmation()` or `send_sudo_password()` which set the event.

**Token usage:** The GUI sidebar shows cumulative prompt/completion totals persisted in `chat.usage`, summed across all completed turns and their tool-call round trips. A separate last-response tok/s label uses only the final successful request; see the per-chat control contract above.

### CLI Flow

The `PengyCLI._drive_generator()` method runs the generator **synchronously in the main thread**. Tool confirmation blocks on `rich.prompt.Prompt.ask()` — a simple 1/2/3 menu. No threading is involved. Sudo passwords use the same password-masked prompt.

**Token usage:** Displayed in a dim footer line after the assistant's response.

---

## Message Flow

*Conformance: **required**.*

```
User types + optionally attaches files → Enter
       │
       ▼
Attached files injected as fenced blocks into message text (GUI only)
       │
       ▼
User message appended to chat view and message history
       │
       ▼
System message rendered (templates filled) and prepended
       │
       ▼
LLM API call (streamed by default; stream: false = one full response)
       │
       ├── No tool calls → render final response → save chat
       │
       └── Tool call(s) → confirm/execute loop → final response → save chat
```

**Note:** The system message is **not** stored in `chat["messages"]` — it is prepended at request time so templates are always fresh.

---

## LLM Loop Contract

*Conformance: **required**.*

Everything in this section is wire-level behaviour against an
OpenAI-compatible endpoint. An implementation that skips it will appear to work in demos and
then fail on real conversations — usually as an HTTP 400 that poisons a saved chat permanently,
or as a hard failure the first time a provider rate-limits. Language, threading model, and UI
are free choices; the rules below are not.

### Request shape

Every request sends the full message list, the complete tool schema array, and `tool_choice: "auto"`.
`reasoning_effort` is included **only** when the setting is a non-empty string (sending `""`
is an error on some providers). The HTTP timeout is `llm_timeout` seconds — total wall clock
per attempt for a batch request, the longest silence between chunks for a streamed one.

The system message is never stored in the chat. It is rendered (templates filled) and prepended
to a copy of the message list at request time, so `{date}` is always current.

### Message sequence invariants

These are enforced by the API, not by convention. Violating any of them returns a 400 for the
whole conversation, not just the offending message:

1. An `assistant` message carrying `tool_calls` **must** be followed by one `tool` message per
   `tool_calls[].id`, before any other role appears.
2. Every `tool` message **must** carry a `tool_call_id` matching an id declared by the immediately
   preceding `assistant` message.
3. A `tool` message with no matching preceding declaration is invalid.

The dangerous part is that a conversation can violate these *after the fact*. If the user presses
Stop, or the process dies, between an assistant tool-call message and its results being appended,
the saved chat is permanently unloadable — every future request replays the corruption.

Implementations therefore **must** repair the message list before sending. The reference
implementation does this in `clean_dangling_tool_calls()`:

- Walk the list, tracking tool-call ids that have been declared but not yet satisfied.
- For an `assistant` message with `tool_calls`, consume the `tool` messages that immediately
  follow and match. For any declared id left unsatisfied, **synthesize** a result:
  `{"role": "tool", "tool_call_id": <id>, "content": "Tool execution was cancelled by user."}`
- Drop any `tool` message whose id was never declared (orphan).
- Return a new list; never mutate the caller's.

Synthesizing rather than deleting matters: deleting the assistant message would erase the model's
own record of what it tried to do, and the user's transcript would silently lose a turn.

### Streaming transport (v1.18.0)

*Conformance: **required in every edition** (Python, Rust and C++ all shipped it in v1.18.0).*

`stream: true` (the default — `DEFAULTS["stream"]`) requests a server-sent-events
completion: `stream=true` with `stream_options={"include_usage": true}` (an endpoint that
rejects `stream_options` with a 400 is retried once without it). The transport changes
nothing about the conversation: the chunk stream is reassembled into the ordinary
completion shape (content, `reasoning_content` / `reasoning_details`, tool-call fragments
keyed by index, `finish_reason`, usage), and everything downstream — the length/context
checks, the tool loop, the retry policy, persistence — runs the non-streaming code path
unchanged. `stream: false` restores batch requests exactly.

**Deltas are view events, never state.** `LLMClient.chat()` emits two extra events while
the stream is read — `delta` (answer text) and `reasoning_delta` (live thinking) —
coalesced into one 64-character / 0.05-second run from a shared pending queue that keeps
arrival order. Only the assembled `final_response` / `assistant_tool_calls` events are
persisted; a partial reply is never written to the chat, never executed as a tool call,
and never sent back to the provider. Tool-call names and argument fragments are buffered
until the stream ends and the call parses.

**Mid-stream failure policy.** A failure *before* the first delta was shown is an ordinary
failure: the outer retry machinery retries it invisibly, exactly like batch. A failure
*after* deltas were shown discards the partial answer — a `stream_reset` event, and the
frontends clear their live bubble — resets the HTTP client, and retries **once** on a
fresh connection. If that retry drops mid-reply too (or a non-retryable error hits after
a delta), the turn fails with `StreamInterruptedError`; the partial stays visible to the
user labelled as not saved, and nothing partial is persisted.

**Frontends render by settled blocks.** `pengy/core/stream_markdown.py::stream_markdown_prefix(text)`
returns the length of the longest prefix that can no longer change: a block settles at a
blank line outside a fenced code block, at a closing fence line, or at the end of an ATX
heading line. Settled blocks are parsed as markdown once and cached; the growing tail
renders as escaped plain text — a half-typed construct (open fence, `**half a bold span`,
a table header without its separator) is never shown formatted. That is the rule that
keeps a live reply from flashing. Live reasoning uses the ordinary collapsible reasoning
card, expanded while it is being generated and auto-collapsed once answer text starts
(a manual click on the card overrides the auto state for the rest of the turn). On
`final_response` the live bubble is replaced by the finished message in one markdown
render.

**Per frontend:** the desktop buffers deltas and repaints on a 120 ms timer (≤ ~8
renders/s); the CLI uses this only when output is `pretty` on a TTY — `--output
json|raw|silent` and piped runs stay batched — and its `rich` `Live` region is replaced
by the same final `Panel` the batch path prints; the web worker adds state-based `delta`
(`tail`, plus `html` only when the settled prefix changed) and `reasoning_delta` SSE
events, so a reconnecting browser rebuilds the live bubble from any single event.

### Persistence

Only `user`, `assistant` (including those with `tool_calls`), and `tool` messages are persisted.
A reloaded chat therefore renders without re-running any tool, and can be continued by passing
the stored messages straight back to the API.

### Context elision

Controlled by `context_keep_turns` (0 = keep everything). A **turn** is a `user` message and every
message up to — but not including — the next `user` message.

Tool results outside the most recent *N* turns have their `content` replaced with the literal
string `[tool output from earlier turn elided]`. The message is otherwise left intact — role and
`tool_call_id` are preserved, because removing it would violate the pairing invariants above.
This is a copy, not a mutation: elision applies to what is *sent*, never to what is *saved*.

### Context-overflow recovery (v1.9.1)

A single tool's output limit does not bound the *combined* request. If the provider explicitly
reports a context-limit error (HTTP 400, 413, or 422 with a recognized error code or context/token
limit wording), the LLM loop retries the same API request with a smaller **request-only** copy of
tool messages. Generic bad requests must not be mistaken for context errors, nor may context
errors that mention images trigger the unsupported-image fallback.

The first reduction keeps up to 1,500 characters from both the head and tail of eligible large
tool results, with an omission marker. Further failures replace eligible outputs/previews with a
short stub. Reduce older eligible results before touching the newest tool result; skip short,
declined, and cancelled results. Each retry must reduce content; stop after at most four
reductions, or immediately when there is nothing safe to shorten. If recovery is impossible,
report a context-limit error rather than claiming the model answered.

Preserve all `assistant.tool_calls`, their paired `tool_call_id` values, message order, and the
current user/system messages. Tool results already emitted to the UI and saved in chat remain
**full and unchanged**; retrying the request never reruns a tool or asks for confirmation again.
A `context_compacted` progress event carries `attempt`, `max_attempts`, and `chars_removed`.
This is reactive recovery, not proactive token counting or a model-specific context budget.

### Retry and backoff

**429** and **529** use exponential backoff: up to `_MAX_RETRIES = 5` retries (6 attempts
total). Explicit context-limit failures instead use the separate reduction policy above.
Other errors propagate immediately.

**Provider and transport timeouts get their own, smaller budget.** A timeout is the failure
that usually means the endpoint was *busy*, not that the request was wrong. `llm_timeout`
bounds the request: total wall clock per attempt in batch mode, the longest silence between
chunks when streaming. Three shapes are retried:
HTTP **408** (Request Timeout), HTTP **504** (Gateway Timeout, a proxy answering for an
upstream that ran out of time), and the SDK's own deadline (`APITimeoutError`, which carries
no HTTP status). Up to `_MAX_TIMEOUT_RETRIES = 3` retries per request — deliberately below 5,
because five attempts at the 300 s default would hang a turn for ~25 minutes. The context
summary request shares this budget. Once it is spent, the ordinary timeout message is raised
unchanged.

**5xx and dropped routes are transient too.** HTTP **502** and **503** (proxy/upstream not
available right now — a restart, a rolling deploy, a crashed worker) get
`_MAX_TRANSIENT_RETRIES = 3`; HTTP **500** gets `_MAX_INTERNAL_RETRIES = 1`, because a 500 is
often the request's own fault and should not cost three waits. A **connection failure**
(refused, DNS, TLS) is retried `_MAX_UNREACHABLE_RETRIES = 3` times **only after this endpoint
has answered at least once in the session** — mid-task that means a restart or a dropped
route, while first contact means the endpoint is not there and the "is your server running?"
help must arrive immediately. These failures are instant, so those retries cost seconds, not
`llm_timeout`.

**A retry never changes the reported failure.** When a retry itself fails with nothing more
informative — a transport failure carries no provider message — the error that *started* the
chain is the one reported, so "HTTP 500: boom" is not replaced by "connection refused".

**A 200 that carries no usable answer is a failed turn, not a completed answer.** Two shapes:
no `choices` at all, and a message with neither content nor tool calls. The first is retried
`_MAX_EMPTY_RETRIES = 1` time (a proxy that lost its upstream mid-generation is a blip; a
deterministic empty answer is not worth three full-cost attempts) and then reported. The
second is never retried and never stored as an assistant turn — it is reported as an anomaly
(`kind: "empty"`) that exits non-zero, so an unattended run fails loudly. The message names
the observed causes (content filter, proxy that lost its upstream, a reasoning model whose
whole output allowance went to reasoning tokens) and points at the knobs that fix the last
one. `finish_reason=length` stays on the generation-limit path; an empty message *with* tool
calls is a normal round.

**A prompt nobody can answer is announced, not stranded.** A confirm/question/sudo prompt
waits indefinitely **while a frontend is attached** — it must not expire under a user who
stepped away (v1.11.4 removed the silent expiry for that reason). With no viewer attached, the
web run emits a `notice` each minute and stops the run **with a notice** after a 30-minute
lease: a worker blocked forever on a prompt nobody can see keeps its thread alive and leaves
the chat showing an active task forever.

The lease is armed only by a prompt that actually waits for an answer — a tool request that
needs confirming, an `ask_user_question`, a sudo password — never by an auto-approved tool
request, and it is cleared when the prompt is answered. A viewer is an attached SSE stream for
its whole lifetime. Time spent with a viewer attached never counts: when the last viewer
leaves, the 30 minutes start over. On expiry every wait is released (confirm, question and
sudo alike), not just flagged, and the run is marked finished so the chat stops showing it as
active.

On a terminal, Ctrl-C or Ctrl-D at the CLI's tool confirmation aborts the run, the same as
"[4] Abort run", which declines that tool and then ends the run. Neither may ever read as
"Execute".

A **headless CLI run** (no TTY: cron, script, CI) has nobody to confirm a tool. It must not
abort the run, and must not auto-approve the tool; it declines and reports `NO_USER_CONFIRM`
("no user is available", explicitly not a refusal), so the model carries on where the choice
is clear. A real user decline keeps the "declined by user" wording.

Anything else (400, 401, 403, 404, 422, context limits) is the request's fault and fails
immediately: no amount of waiting makes the explanatory message arrive faster.

**Mid-turn persistence is best effort.** `save_chat_progress` reports a failed write
(`False`) rather than raising, and the CLI/web report it once per run and continue: the
model's answer and the tool results are already real, so a full disk must not throw a
finished turn away.

Delay for attempt *n* (0-indexed):

- If the response carries a retry hint, use it: `retry-after-ms` (OpenAI, integer milliseconds)
  takes precedence over the standard `retry-after` (seconds or HTTP-date). Cap at 60s.
- Otherwise exponential: `min(1.0 * 2^n, 60.0)` seconds.
- Apply ±25% jitter to whichever base was chosen, with a 0.1s floor.

The sleep must be **interruptible** — a user pressing Stop during a 60-second backoff cannot be
made to wait it out. Cancelling during backoff yields a normal final response
(`"Request cancelled during backoff."`), not an error.

Each retry emits a `retrying` event so the UI can show progress; it carries `attempt`,
`max_attempts`, `delay_secs`, `status_code`, and `message`, plus `reason` — `"timeout"`,
`"server"`, `"unreachable"` or `"empty"` for the transient shapes above, absent for 429/529 —
so the frontends can label them ("Timeout", "Server error", "Unreachable", "Empty response",
"Overloaded"). A client-side timeout or a transport failure reports `status_code: 0`. The HTTP
client is recreated between attempts.

### Token usage

Usage is accumulated across *every* API call in a turn, including tool-call round-trips and
retries, and reported once on the final response as `prompt_tokens` / `completion_tokens` /
`total_tokens`. Providers that omit `usage` must not break the turn.

### Tool execution safety net

Tool dispatch runs with two independent deadlines, because they catch different failures:

- Subprocess tools (`run_bash`, `run_powershell`, `run_python`) enforce `tool_timeout` at the process level and are
  killed by **process group** (POSIX `killpg`; on Windows `taskkill /T /F` on the process tree, falling
  back to `TerminateProcess`), so orphaned grandchildren die with them. The result keeps what
  the command printed before the kill: `Error: Command timed out after N seconds. Output before it
  was killed:` (`Python execution timed out` for `run_python`), then stdout and stderr joined as
  for a normal run but without an exit code, snipped and binary-guarded like any tool output. With
  no output the error stands alone.
- Every tool additionally runs under an outer deadline of `tool_timeout + 30` seconds. This
  catches tools with no internal deadline — `read_file` on a hung network mount, `fetch_url`
  against a trickling server — without requiring each one to implement its own guard. On expiry
  the loop returns a timeout string and moves on rather than blocking forever.

Tool output longer than `tool_output_max_chars` is snipped head-and-tail with a marker naming the
setting, so the model can see the output was truncated and why.

### Per-run isolation

Sudo provider, cached sudo passwords (keyed by host), and the set of running subprocesses are **per-run** state,
not global. Any implementation supporting more than one concurrent run (tabs, multiple web
sessions) must scope them, or a sudo prompt raised by one run will be answered into another, and
a Stop on one run will kill another run's subprocesses. Single-run frontends may share one
default context.

### Images

Attached images are sent as OpenAI-style content parts on the user message:
`{"type": "image_url", "image_url": {"url": "data:<mime>;base64,<data>"}}`, alongside any
`{"type": "text", ...}` part. Before encoding, images are downscaled so neither side exceeds
`image_max_dimension`, then re-encoded at `image_quality` until under `image_max_mb`.

---

## Settings Dialog (Desktop)

*Conformance: **reference** — reimplement freely.*

Five tabs:

| Tab | Fields |
|-----|--------|
| **UI** | UI Scale (75–200%, takes effect on relaunch); Theme mode (System / Light / Dark); Accent color (Default / Blue / Teal / Green / Orange / Red / Pink / Purple); **Stream replies as they arrive** (streaming on/off, default on); **Bulk Rename Chats** (warning with a "rename all again" checkbox, then a progress dialog; see `title_source`) |
| **LLM** | Base URL; API Key (masked, stored in settings.json); Model (editable combo, **Fetch** calls `GET /v1/models`); System Message (`{date}`, `{username}`, … templates); Reasoning effort; Preserve reasoning; LLM timeout; Proactive compaction (mode and window for the selected model, threshold for all) |
| **Tools** | Tool Confirmation (YOLO / Safe / None); Keep tool results (turns, 0 = all); Tool timeout (s, -1 = none); Max tool output (chars); Max download (MB); User Agent |
| **Extras** | Skills folder (Browse…), Install Skills, Add to System Message, Open Folder, Browse BotSkills — all local operations, none invokes the LLM |
| **About** | Edition, version, links, license |

## Tasks (Prompt Templates)

*Conformance: **required**.*

Tasks are reusable prompt templates stored in `~/.config/pengy/tasks.json` (same format across all Pengy editions). Each task has a stable id, title, template, `created_at`, and `updated_at`; `%placeholder%` tokens are collected once in first-occurrence order, then the rendered prompt is sent through the normal chat path. All three frontends expose Tasks: desktop manager/player, CLI `/tasks` and `/task <#>`, and Web task picker/render endpoint. Keep task storage interoperable even when a frontend chooses a different editor or picker.

---

## App Identity

*Conformance: **reference** — reimplement freely.*

- **Application name:** "Pengy" (set via `QApplication.setApplicationName`)
- **Icon:** `pengy/assets/icon.png` — PNG penguin, loaded at startup via `QApplication.setWindowIcon`
- The desktop app shows in taskbar, alt-tab, and window decorations on X11/XWayland. On native Wayland, the provided `pengy.desktop` file may be needed for taskbar icon.
- The CLI has no icon but uses the penguin emoji (🐧) in its welcome panel.

---

## Dependencies

*Conformance: **reference** — reimplement freely.*

| Package | Version | Purpose | Installed |
|---------|---------|---------|-----------|
| openai | >= 3.0.0 | OpenAI-compatible API client | default |
| ddgs | >= 9.0.0 | DuckDuckGo web search | default |
| Pillow | >= 10.0.0 | Image attachments and preprocessing | default |
| rich | >= 13.0.0 | CLI formatting (tables, panels, markdown) | default |
| flask | >= 3.0.0 | Web UI | default |
| markdown | >= 3.5 | Markdown to HTML (desktop + web) | default |
| pygments | >= 2.17.0 | Syntax highlighting (desktop + web) | default |
| PySide6-Essentials | >= 6.10, < 6.11 | Qt6 desktop GUI (not the `PySide6` meta-package, which adds ~175–330 MB of unused Addons) | `pengy[gui]` |

```
pip install pengy            # CLI + web UI
pip install "pengy[gui]"     # + Qt desktop GUI
```

---

## Design Decisions

*Conformance: **mixed**. These record why the reference implementation chose what it did. Where a
decision states an invariant (message ordering, per-run isolation, transactional edits) it is
required; where it states a preference (Qt, single-threaded CLI, …) you may diverge —
but read the reasoning first, because most of these were paid for with a bug.*

**Generator protocol for tool flow:** `LLMClient.chat()` is a Python generator that yields tool request / result / final response dicts. This allows both the GUI (via QThread + threading.Event) and the CLI (synchronous) to drive the same core with different concurrency models. The generator pauses on `yield` during tool confirmation, and resumes when the caller `.send()`s a confirmation dict.

**Streaming by default, batch as fallback (v1.18.0):** The OpenAI client requests a streamed
completion by default (`stream: true`). The founding 1.0 design was deliberately batched — full
responses at once, no incremental state — and that reasoning is still honoured: deltas are
**view events only** (never persisted, never executed, never sent back), the stream is
reassembled into the ordinary completion shape, and every check, retry and persistence path
runs the batch code unchanged. The incremental state lives in the frontends' live bubble,
never in chat history. `stream: false` restores batch requests exactly. The transport is a
setting because some proxies mishandle server-sent events; the batch path remains the
known-good fallback. (See "Streaming transport" under LLM Loop Contract.)

**System message templating at send time:** Templates are resolved fresh on every send so `{date}` is always accurate regardless of when the config was saved.

**Sudo via `SUDO_ASKPASS`:** Rather than a PTY (which would handle any interactive prompt but adds significant complexity), the app specifically detects `sudo` in bash commands, prompts for a password, and hands it to sudo's askpass interface: every `sudo` in the command is rewritten to `sudo -A`, and `SUDO_ASKPASS` points at a mode-0700 script in a private 0700 temp directory that `cat`s a 0600 password file beside it. The password is deliberately *not* passed in an environment variable: every child of the command could read and print one. The directory is removed when the command finishes (and by the CLI's signal handling if it is killed mid-command). The password is cached in memory for the duration of the LLM run to avoid re-prompting on multi-step workflows, and cleared when the run completes.

The original design piped the password to the shell's stdin and rewrote only the *first* `sudo` to `sudo -S`. That quietly failed whenever anything else in the command touched stdin, which an LLM emits routinely: a pipeline (`echo x | sudo tee f`) gave sudo the pipe instead of the password, a redirect (`sudo cmd < /dev/null`) overrode it, an earlier command that reads stdin (`cat`, `read`) consumed the password first, and a second `sudo` had nothing left to read and died with `no tty present`. Only the single-`sudo`, no-stdin case worked. Askpass has none of those constraints — it is per-invocation and independent of stdin — so every occurrence can be rewritten safely. The command's own stdin is now `/dev/null` in all cases, which also stops a non-sudo command from hanging on a terminal read.

**Portability of the askpass approach:** `-A`/`SUDO_ASKPASS` is supported by both sudo implementations Ubuntu ships. Verified on Ubuntu 26.04 against **sudo-rs 0.2.13** (the default since 25.10, `/usr/bin/sudo` via the alternatives system) and **legacy sudo 1.9.17p2** (`/usr/bin/sudo.ws`): both invoke the helper exactly once per `sudo` for every command shape above. Flag combinations the rewrite can produce (`-A -u`, `-A -g`, `-A --`) parse on both. The helper script only `cat`s the password file, so the password's bytes reach sudo unchanged — including quotes, `$`, `%s`, backslashes, and spaces — with no shell or `printf` interpretation in between. Note that the earlier `sudo -S` approach was *not* broken by the sudo-rs switch; sudo-rs supports `-S` too. The stdin collisions above were the sole cause.

**Remote sudo (`run_bash` `host`):** Pengy never infers a target host from `ssh …` text — ssh option parsing, config aliases and nested quoting make that undecidable, and a guess is wrong at a privilege boundary. The model names the host explicitly; the sudo lexer, elevation rules and `sudo -A` rewrite run unchanged on the bare command. Pengy then runs `ssh -T -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -- <host> sh -s` and writes `_REMOTE_WRAPPER` to ssh's stdin with the password, command and cwd substituted as POSIX single-quoted literals (so nothing sensitive is on any argv and the remote login shell only ever parses `sh -s`). The wrapper recreates the askpass helper remotely — 0600 password file in a 0700 `mktemp -d` under `$XDG_RUNTIME_DIR`, `~/.cache` or `/tmp`, whichever proves executable — never exports the password, runs the command with `bash -c` (or `sh`) in its own session with stdin `/dev/null`, and removes the directory on exit. Key-based ssh login and an existing `known_hosts` entry are required; `BatchMode` makes anything else fail fast, and exit 255 with ssh's error text gets a hint appended.

Stop works without a pty: Pengy holds ssh's stdin open for the whole run (a raw `os.pipe`, written from a thread) and waits on the ssh process rather than on output EOF. Killing ssh closes the channel; a watcher in the wrapper blocked on `cat` of the saved stdin fd sees EOF and SIGTERMs the command's process group (sudo relays it to its root child). Two details are load-bearing: `exec 3<&0` before backgrounding (POSIX gives background jobs `/dev/null` as stdin, so the watcher would otherwise fire immediately), and `trap 'exit 141' PIPE` (after the disconnect dash writes a job notice to the dead channel and would die of SIGPIPE before its EXIT trap removed the password directory). Host strings must match `[A-Za-z0-9._@:%-]+` without a leading `-`. The wrapper script must be byte-identical across editions.

**File attachment injection (GUI):** Attached text files are formatted as `[File: <name>]` plus a fenced code block and prepended to the message text before sending. The LLM sees them as part of the user turn, so no special API handling is needed.

**JSON storage:** Human-readable, easy to backup, no database dependencies. Shared between GUI and CLI.

**PySide6 over PyQt6:** LGPL license is more permissive than GPL.

**CLI shares core with GUI:** Same config, same chat history, same tool execution, same LLM client. The CLI is not a separate project — it's an alternative frontend to the same agent.

**Single-threaded CLI:** The CLI runs the generator in the main thread. No threading complexity. Tool confirmation blocks on user input, which is natural in a terminal.
