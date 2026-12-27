"""Main window for Pengy — tabbed chat UI."""
import base64
import json
from dataclasses import dataclass, field
from PySide6.QtWidgets import (
    QMainWindow, QSplitter, QWidget, QVBoxLayout, QHBoxLayout,
    QDialog, QPushButton, QDialogButtonBox, QLabel, QInputDialog, QLineEdit,
    QApplication, QPlainTextEdit, QTabWidget, QToolButton, QRadioButton,
    QButtonGroup, QScrollArea, QGroupBox, QTabBar, QMessageBox, QStackedWidget,
)
from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtGui import QKeySequence, QShortcut, QTextOption, QIcon

from pengy.core.config import recovery_options
from pengy.core.config import DEFAULTS, load_config, save_config, render_system_message, chat_identity
from pengy.core.model_cache import cached_models_for
from pengy.core.chat_manager import (
    load_index, create_chat, save_chat, get_chat, delete_chat, TITLE_SOURCE_MODEL,
    clean_dangling_tool_calls, elide_old_tool_results, redact_last_message,
    add_usage, now_ts,
)
from pengy.core.llm_client import LLMClient
from pengy.core.attachments import attachment_label, import_image, resolve_history
from pengy.core import tools
from pengy.ui.chat_history import ChatHistoryWidget
from pengy.ui.chat_view import ChatView
from pengy.ui.chat_input import ChatInputWidget
from pengy.ui.chat_worker import ChatWorker
from pengy.core.message_queue import MessageQueue
from pengy.ui.settings_dialog import SettingsDialog
from pengy.ui.tasks_dialog import TasksDialog
from pengy.ui.edit_chat_dialog import EditChatDialog
from pengy.ui.bulk_rename import (
    BulkRenameDialog, BulkRenameWorker, bulk_rename_targets, confirm_bulk_rename,
)
from pengy.ui.theme import get_theme, qt_app_stylesheet, scaled_size
from pengy.ui.icons import apply_button_icon
from pengy.ui.status_dot import render_dot


@dataclass
class _TabSession:
    """Per-tab state for a single chat."""
    chat: dict
    chat_view: ChatView
    worker: ChatWorker | None = None
    worker_thread: QThread | None = None
    tools_approved_for_session: bool = False  # Memory-only; never saved to chat/config.
    thinking: bool = False
    tool_running: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    # This tab's unsent draft, attachments, and queue strip are tab-local. Drafts
    # live only in this widget and are never written to chat/config storage.
    chat_input: ChatInputWidget | None = None
    # Messages typed while this tab's turn was running. Memory only: a message
    # that was never sent must not appear in chats.json as if it had been.
    queue: MessageQueue = field(default_factory=MessageQueue)
    # Live streaming: received but not yet painted, and whether the flush timer
    # is armed. View state only -- never read by persistence.
    stream_pending: str = ""
    stream_reasoning_pending: str = ""
    stream_flush_scheduled: bool = False


# ~8 repaints/s ceiling for live streaming (deltas buffer between flushes).
_STREAM_FLUSH_MS = 120


def _end_stream(session: _TabSession) -> None:
    """Disarm the stream clock and forget unflushed text.

    Called at every stream-ending transition: the final markdown render (or
    the error card) supersedes pending deltas, so painting them first would
    show one frame of text that is about to be replaced.
    """
    session.stream_pending = ""
    session.stream_reasoning_pending = ""
    session.stream_flush_scheduled = False


class MainWindow(QMainWindow):
    """Main application window with tabbed chats."""

    def __init__(self):
        super().__init__()
        self.config = load_config()
        self.llm_client = None
        # UI scale is fixed for this process. Theme/accent can change live, but
        # changing typography and geometry piecemeal leaves QTextDocuments and
        # existing size hints in inconsistent states across platforms.
        self._runtime_ui_scale = self.config.get("ui_scale", 100)
        self._theme = get_theme(self.config)

        # tab state
        self.open_tabs: dict[str, _TabSession] = {}
        self.active_chat_id: str | None = None
        self._composer_stack: QStackedWidget | None = None
        # map worker id() → chat_id so signal handlers can find their session
        self._worker_to_chat: dict[int, str] = {}
        # workers that have been abandoned but threads are still running
        self._abandoned_workers: list[tuple[QThread, ChatWorker]] = []

        # question dialog queuing (Option B: one-at-a-time across tabs)
        self._pending_questions: list[tuple[str, ChatWorker, dict]] = []  # chat, originating worker, request
        self._question_dialog_open = False
        self._active_question_dialog: QDialog | None = None
        self._active_question_worker: ChatWorker | None = None

        self.setup_ui()
        self.apply_theme()
        self.update_llm_client()
        self.load_chat_list()

        self.chat_history.chat_selected.connect(self._on_chat_selected)
        self.chat_history.search_hit_selected.connect(self._on_search_hit_selected)
        self.chat_history.settings_requested.connect(self.open_settings)
        self.chat_history.tasks_requested.connect(self.open_tasks)
        self.chat_history.edit_requested.connect(self.edit_chat)
        # Ctrl+K (and the familiar Ctrl+Shift+F) jump to the sidebar search.
        for keys in ("Ctrl+K", "Ctrl+Shift+F"):
            QShortcut(QKeySequence(keys), self, activated=self.chat_history.focus_search)
        self.chat_history.model_changed.connect(self._on_model_changed)
        self.chat_history.effort_changed.connect(self._on_effort_changed)
        self._refresh_model_combo()

        # Restore open tabs or create initial chat
        open_ids = self.config.get("open_tabs", [])
        restored = False
        if open_ids:
            for chat_id in open_ids:
                chat = get_chat(chat_id)
                if chat:
                    self._add_tab(chat, switch_to=(chat_id == open_ids[-1]))
                    restored = True

        if not self.open_tabs:
            chats = load_index()
            if not chats:
                self.create_new_chat()
            else:
                self._load_into_new_tab(chats[0]["id"])

    # ── UI setup ──────────────────────────────────────────────────

    def setup_ui(self):
        """Build the main window UI with tabbed chat view."""
        self.setWindowTitle("Pengy 🐧")
        self.resize(1100, 700)

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setSpacing(0)
        main_layout.setContentsMargins(0, 0, 0, 0)

        # Left sidebar
        left_splitter = QSplitter(Qt.Orientation.Vertical)
        self.chat_history = ChatHistoryWidget()
        self.chat_history.set_status_dot_style(self.config.get("status_dot_style", "circle"))
        self.chat_history.new_chat_requested.connect(self.create_new_chat)
        left_splitter.addWidget(self.chat_history)

        # Right pane: tab widget + input row
        right_splitter = QSplitter(Qt.Orientation.Vertical)

        self.tab_widget = QTabWidget()
        # Qt's platform styles disagree on alignment and close-button side.
        # Use our own right-side close buttons for predictable placement and
        # theme contrast on macOS, Linux, and Windows.
        self.tab_widget.setTabsClosable(False)
        self.tab_widget.setMovable(True)
        self.tab_widget.setUsesScrollButtons(True)
        self.tab_widget.tabBar().setExpanding(False)
        self.tab_widget.tabCloseRequested.connect(self._close_tab)
        self.tab_widget.currentChanged.connect(self._on_tab_changed)
        right_splitter.addWidget(self.tab_widget)

        # Input row
        input_row = QWidget()
        input_layout = QHBoxLayout(input_row)
        input_layout.setContentsMargins(8, 4, 8, 4)

        # Each chat owns its composer; only the active tab's page is visible.
        self._composer_stack = QStackedWidget()
        self.chat_input = ChatInputWidget()  # empty placeholder before the first tab
        self._empty_composer = self.chat_input
        self._composer_stack.addWidget(self.chat_input)
        input_layout.addWidget(self._composer_stack)

        self._redact_btn = QPushButton("Redact")
        apply_button_icon(self._redact_btn, "delete", self._theme, size=16,
                          color_role="muted", active_role="danger")
        self._redact_btn.setFixedHeight(scaled_size(32, self._theme))
        self._redact_btn.setToolTip(
            "Delete the last message from the active chat. Repeatable up to "
            "the top — a way to prune context after the model goes down a "
            "wrong path. Wrecks prompt caching for this chat."
        )
        self._redact_btn.setAccessibleName("Redact last message")
        self._redact_btn.clicked.connect(self._redact_last)
        input_layout.addWidget(self._redact_btn)

        self._stop_btn = QPushButton("Stop")
        apply_button_icon(self._stop_btn, "stop", self._theme, size=16,
                          color_role="primary_fg", active_role="primary_fg")
        self._stop_btn.setFixedHeight(scaled_size(32, self._theme))
        self._stop_btn.clicked.connect(self._stop_worker)
        self._stop_btn.hide()
        input_layout.addWidget(self._stop_btn)

        right_splitter.addWidget(input_row)
        right_splitter.setStretchFactor(0, 1)

        # Main splitter
        main_splitter = QSplitter(Qt.Orientation.Horizontal)
        main_splitter.addWidget(left_splitter)
        main_splitter.addWidget(right_splitter)
        main_splitter.setStretchFactor(0, 0)
        main_splitter.setStretchFactor(1, 1)
        main_splitter.setSizes([300, 800])

        main_layout.addWidget(main_splitter)

        # Accept drops anywhere in the window, not just on the input box.
        # Qt delivers a drag to the deepest widget that accepts it, so the
        # chat input keeps priority; this is the fallback for the rest of the
        # window (chat view, sidebar, tab bar, splitter gutters).
        self.setAcceptDrops(True)

    # ── Window-wide drag & drop ───────────────────────────────────

    def _active_composer(self) -> ChatInputWidget | None:
        session = self._tab_for_chat(self.active_chat_id or "")
        return session.chat_input if session else None

    def dragEnterEvent(self, event):
        composer = self._active_composer()
        if composer and composer.can_accept_drag(event.mimeData()):
            composer.show_drop_cue(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        composer = self._active_composer()
        if composer and composer.can_accept_drag(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        composer = self._active_composer()
        if composer:
            composer.show_drop_cue(False)
        event.accept()

    def dropEvent(self, event):
        composer = self._active_composer()
        if composer:
            composer.show_drop_cue(False)
        if composer and composer.handle_drop(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    # ── Tab management ────────────────────────────────────────────

    def _add_tab(self, chat: dict, switch_to: bool = True) -> _TabSession:
        """Create a TabSession and add its ChatView as a new tab."""
        chat_view = ChatView()
        session = _TabSession(chat=chat, chat_view=chat_view)
        # Seed the cumulative token display from what's already on disk, so
        # reopening a chat shows its running total instead of resetting to 0.
        usage = chat.get("usage") or {}
        session.prompt_tokens = usage.get("prompt_tokens", 0)
        session.completion_tokens = usage.get("completion_tokens", 0)

        # Apply theme FIRST so render_now() uses the correct colours
        chat_view.apply_theme(self._theme)
        # Labels come from this node's config, not from the chat (chat_identity).
        # getattr keeps harnesses that build only the pieces _add_tab needs working.
        chat_view.apply_identity(*chat_identity(getattr(self, "config", {})))

        # Render existing messages into the new ChatView
        for index, msg in enumerate(chat.get("messages", [])):
            self._render_message(chat_view, msg, index)
        chat_view.render_now()

        self.open_tabs[chat["id"]] = session
        title = chat.get("title", "New Chat")[:30]
        # Lightweight test harnesses may exercise tab rendering without building
        # the input row; normal windows always have the composer stack.
        if getattr(self, "_composer_stack", None) is not None:
            session.chat_input = self._build_composer_for(session)
        idx = self.tab_widget.addTab(chat_view, title)
        self._install_tab_close_button(idx)
        self._update_tab_title(session)  # install the initial idle dot and tooltip

        if switch_to:
            self.tab_widget.setCurrentIndex(idx)

        self._save_open_tabs()
        return session

    def _install_tab_close_button(self, index: int):
        """Install a movable-tab-safe, themed close button on the right."""
        button = QToolButton(self.tab_widget.tabBar())
        button.setAutoRaise(True)
        button.setCursor(Qt.CursorShape.ArrowCursor)
        button.setToolTip("Close tab")
        button.setAccessibleName("Close tab")
        button.setFixedSize(scaled_size(22, self._theme), scaled_size(22, self._theme))
        apply_button_icon(button, "close", self._theme,
                          size=scaled_size(13, self._theme),
                          color_role="muted", active_role="danger")
        button.setStyleSheet(f"""
            QToolButton {{ background: transparent; border: none; border-radius: 5px; padding: 3px; }}
            QToolButton:hover {{ background: {self._theme['hover']}; }}
            QToolButton:focus {{ border: 1px solid {self._theme['focus']}; }}
        """)
        # Look up the current index at click time: tabs are movable, so a
        # captured numeric index becomes stale after the user reorders them.
        button.clicked.connect(lambda _checked=False, b=button: self._close_tab(
            next((i for i in range(self.tab_widget.count())
                  if self.tab_widget.tabBar().tabButton(i, QTabBar.ButtonPosition.RightSide) is b), -1)
        ))
        self.tab_widget.tabBar().setTabButton(
            index, QTabBar.ButtonPosition.RightSide, button
        )

    def _close_tab(self, index: int):
        """Close a tab: save chat, clean worker, remove from state."""
        if index < 0:
            return
        chat_view = self.tab_widget.widget(index)
        # Find which session owns this chat_view
        chat_id = None
        for cid, session in self.open_tabs.items():
            if session.chat_view is chat_view:
                chat_id = cid
                break

        if chat_id is None:
            self.tab_widget.removeTab(index)
            return

        session = self.open_tabs.get(chat_id)
        if session:
            self._abandon_worker_for(session)

        # Save or delete the chat
        is_empty_new = (session and session.chat
                        and session.chat.get("title") == "New Chat"
                        and not session.chat.get("messages"))
        if session and session.chat:
            if is_empty_new:
                delete_chat(session.chat["id"])
                # add_chat() put a row in the sidebar for this chat when it
                # was created; deleting it from disk without also dropping
                # that row left a phantom "New Chat" entry that a later
                # create_new_chat() would never recognize as already gone
                # (its dedup check only looks at *open* tabs), so every
                # close-then-reopen added another ghost row — endless "New
                # Chat" entries piling up in the sidebar.
                self.chat_history.remove_chat(session.chat["id"])
            else:
                save_chat(session.chat)

        self.tab_widget.removeTab(index)
        if session and session.chat_input:
            closing_composer = session.chat_input
            self._composer_stack.removeWidget(closing_composer)
            closing_composer.deleteLater()
            session.chat_input = None
            if self.chat_input is closing_composer:
                self.chat_input = self._empty_composer

        self.open_tabs.pop(chat_id, None)
        self._save_open_tabs()

        # If the user closed the last tab, always give them a fresh one
        if self.tab_widget.count() == 0:
            self.create_new_chat()

    def _on_tab_changed(self, index: int):
        """Update active tab state when user switches tabs."""
        if index < 0:
            return
        chat_view = self.tab_widget.widget(index)
        for cid, session in self.open_tabs.items():
            if session.chat_view is chat_view:
                self.active_chat_id = cid
                self.chat_history.select_chat_by_id(cid)
                if session.chat_input:
                    self._composer_stack.setCurrentWidget(session.chat_input)
                    self.chat_input = session.chat_input
                self._update_quick_settings_for(session)
                self._stop_btn.setVisible(session.thinking)
                self._refresh_queue_ui(session)
                return

    def _tab_for_chat(self, chat_id: str) -> _TabSession | None:
        return self.open_tabs.get(chat_id)

    def _build_composer_for(self, session: _TabSession) -> ChatInputWidget:
        composer = ChatInputWidget()
        composer.message_sent.connect(
            lambda text, images, s=session: self.send_message(text, images)
            if s is self._tab_for_chat(self.active_chat_id or "") else None
        )
        composer.queue_recall_requested.connect(
            lambda direction, s=session, c=composer: self._recall_queued_for(s, c, direction)
        )
        composer.empty_submit.connect(
            lambda s=session: self._release_queued(s)
            if not self._session_busy(s) else None
        )
        composer.apply_theme(self._theme)
        composer.set_queue_state(session.queue.previews(), session.queue.held, self._session_busy(session))
        self._composer_stack.addWidget(composer)
        return composer

    def _save_open_tabs(self):
        """Persist the list of open chat IDs to config."""
        self.config["open_tabs"] = list(self.open_tabs.keys())
        save_config(self.config)

    def _update_tab_title(self, session: _TabSession):
        """Update the title and per-chat status indicator for this tab."""
        base = session.chat.get("title", "New Chat")[:30]
        for i in range(self.tab_widget.count()):
            if self.tab_widget.widget(i) is session.chat_view:
                self.tab_widget.setTabText(i, base)
                self._refresh_tab_indicator(i, session)
                return

    def _refresh_tab_indicator(self, index: int, session: _TabSession):
        """Draw this tab's own live state; the tooltip provides non-color text."""
        if session.tool_running:
            color, label = self._theme["running"], "Running Tool…"
        elif session.thinking:
            color, label = self._theme["danger"], "Thinking…"
        else:
            color, label = self._theme["success_soft"], "Idle"

        screen = self.tab_widget.screen()
        if screen is None:
            screen = QApplication.primaryScreen()
        dpr = screen.devicePixelRatio() if screen is not None else 1.0
        diameter = scaled_size(13, self._theme)
        pixmap = render_dot(diameter, dpr, color, self._theme.get("mode", "dark"),
                            self.config.get("status_dot_style", "circle"))
        icon = QIcon()
        # QTabBar may request Selected/Active/Disabled variants. Pin every
        # combination so Qt does not recolor a status color with the highlight.
        for mode in (QIcon.Mode.Normal, QIcon.Mode.Disabled, QIcon.Mode.Active, QIcon.Mode.Selected):
            for state in (QIcon.State.Off, QIcon.State.On):
                icon.addPixmap(pixmap, mode, state)
        self.tab_widget.setTabIcon(index, icon)
        title = session.chat.get("title", "New Chat")
        self.tab_widget.setTabToolTip(index, f"{title} — {label}")

    def _refresh_all_tab_indicators(self):
        for index in range(self.tab_widget.count()):
            view = self.tab_widget.widget(index)
            session = next((s for s in self.open_tabs.values() if s.chat_view is view), None)
            if session is not None:
                self._refresh_tab_indicator(index, session)

    # ── Chat list / sidebar interaction ───────────────────────────

    def _on_chat_selected(self, chat_id: str):
        """User clicked a chat in the sidebar."""
        existing = self._tab_for_chat(chat_id)
        if existing:
            # Already open — switch to its tab
            for i in range(self.tab_widget.count()):
                if self.tab_widget.widget(i) is existing.chat_view:
                    self.tab_widget.setCurrentIndex(i)
                    return
        else:
            self._load_into_new_tab(chat_id)

    def _on_search_hit_selected(self, chat_id: str, sources: list, terms: list):
        """A search result was clicked: open its chat and show the hits."""
        self._on_chat_selected(chat_id)
        session = self._tab_for_chat(chat_id)
        if session and sources:
            session.chat_view.reveal_hits(sources, terms)

    def _load_into_new_tab(self, chat_id: str):
        """Load a chat from disk into a new tab and switch to it."""
        # If there's a single empty "New Chat" tab, replace it
        if len(self.open_tabs) == 1:
            only_id = next(iter(self.open_tabs))
            only_session = self.open_tabs[only_id]
            if (only_session.chat.get("title") == "New Chat"
                    and not only_session.chat.get("messages")):
                # Delete the empty chat, remove its tab, and drop its sidebar
                # row (added by create_new_chat()'s add_chat() call) — same
                # ghost-row leak as _close_tab() if skipped.
                delete_chat(only_session.chat["id"])
                self.chat_history.remove_chat(only_session.chat["id"])
                for i in range(self.tab_widget.count()):
                    if self.tab_widget.widget(i) is only_session.chat_view:
                        self.tab_widget.removeTab(i)
                        break
                old_composer = only_session.chat_input
                self._composer_stack.removeWidget(old_composer)
                old_composer.deleteLater()
                only_session.chat_input = None
                if self.chat_input is old_composer:
                    self.chat_input = self._empty_composer
                self.open_tabs.pop(only_id, None)

        chat = get_chat(chat_id)
        if not chat:
            return

        session = self._add_tab(chat, switch_to=True)
        self.active_chat_id = chat_id
        self.chat_history.select_chat_by_id(chat_id)
        self._update_quick_settings_for(session)

    # ── Theme ─────────────────────────────────────────────────────

    def apply_theme(self):
        """Apply live colors while retaining this process's startup UI scale."""
        runtime_config = dict(self.config)
        runtime_config["ui_scale"] = self._runtime_ui_scale
        self._theme = get_theme(runtime_config)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(qt_app_stylesheet(self._theme))
        for session in self.open_tabs.values():
            if session.chat_input:
                session.chat_input.apply_theme(self._theme)
        self.chat_history.apply_theme(self._theme)
        self._refresh_all_tab_indicators()
        self._redact_btn.setFixedHeight(scaled_size(32, self._theme))
        apply_button_icon(self._redact_btn, "delete", self._theme, size=16,
                          color_role="muted", active_role="danger")
        self._stop_btn.setFixedHeight(scaled_size(32, self._theme))
        apply_button_icon(self._stop_btn, "stop", self._theme, size=16,
                          color_role="primary_fg", active_role="primary_fg")
        self._stop_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {self._theme['danger']};
                color: white;
                border: none;
                border-radius: 8px;
                padding: 4px 14px;
                font-weight: bold;
                font-size: 11pt;
            }}
            QPushButton:hover {{ background-color: {self._theme['danger_hover']}; }}
        """)
        # Re-theme all open chat views and their custom tab controls.
        for session in self.open_tabs.values():
            session.chat_view.apply_theme(self._theme)
            session.chat_view.apply_identity(*chat_identity(getattr(self, "config", {})))
        bar = self.tab_widget.tabBar()
        for i in range(self.tab_widget.count()):
            button = bar.tabButton(i, QTabBar.ButtonPosition.RightSide)
            if button:
                button.setFixedSize(scaled_size(22, self._theme), scaled_size(22, self._theme))
                apply_button_icon(button, "close", self._theme,
                                  size=scaled_size(13, self._theme),
                                  color_role="muted", active_role="danger")
                button.setStyleSheet(f"""
                    QToolButton {{ background: transparent; border: none; border-radius: 5px; padding: 3px; }}
                    QToolButton:hover {{ background: {self._theme['hover']}; }}
                    QToolButton:focus {{ border: 1px solid {self._theme['focus']}; }}
                """)

    def update_llm_client(self):
        """Recreate the LLM client with current config."""
        self.llm_client = LLMClient(
            base_url=self.config["base_url"],
            api_key=self.config["api_key"],
            model=self.config["model"],
            llm_timeout=self.config.get("llm_timeout", 300),
        )
        tools.set_user_agent(self.config.get("user_agent", "PengyAgent/1.0"))
        tools.set_tool_timeout(self.config.get("tool_timeout", 300))
        tools.set_tool_output_max_chars(self.config.get("tool_output_max_chars", 250000))
        tools.set_download_max_mb(self.config.get("download_max_mb", 100))
        tools.set_image_limits(
            self.config.get("image_max_dimension", 4096),
            self.config.get("image_max_mb", 4.5),
            self.config.get("image_quality", 85),
        )

    def _refresh_model_combo(self):
        """Populate the sidebar model dropdown from the persistent cache."""
        models = cached_models_for(self.config.get("base_url", ""))
        session = self._tab_for_chat(self.active_chat_id) if self.active_chat_id else None
        current = self._model_for_session(session) if session else self.config.get("model", DEFAULTS["model"])
        self.chat_history.set_models(models, current)

    def _model_for_session(self, session: _TabSession) -> str:
        """Resolve the model for a tab: its per-tab override, else the default.

        The configured default is empty until a model is chosen, because a local
        endpoint ships none (a fresh `ollama list` is empty).  Falling back to the
        first model the endpoint last offered keeps the sidebar honest: without
        it the dropdown could be showing a model while a send still failed with
        "no model is selected".
        """
        return (session.chat.get("model")
                or self.config.get("model", DEFAULTS["model"])
                or self._first_cached_model())

    def _first_cached_model(self) -> str:
        """First model cached for the configured endpoint, if any."""
        models = cached_models_for(self.config.get("base_url", ""))
        return models[0] if models else ""

    def _on_model_changed(self, model: str):
        """Handle a model committed in the sidebar dropdown (active tab only)."""
        model = (model or "").strip()
        session = self._tab_for_chat(self.active_chat_id) if self.active_chat_id else None
        if not session or not model:
            return
        if session.chat.get("model") == model:
            return
        session.chat["model"] = model
        save_chat(session.chat)
        self._update_quick_settings_for(session)

    def _on_effort_changed(self, effort: str):
        session = self._tab_for_chat(self.active_chat_id)
        if not session:
            return
        if effort == "global":
            session.chat.pop("reasoning_effort", None)
        else:
            session.chat["reasoning_effort"] = effort
        save_chat(session.chat)
        self._update_quick_settings_for(session)

    def load_chat_list(self):
        """Load and display chat history."""
        chats = load_index()
        self.chat_history.load_chats(chats)

    # ── Chat lifecycle ────────────────────────────────────────────

    def create_new_chat(self):
        """Create a new chat in a new tab, or switch to an existing empty one."""
        # If any open tab is an empty "New Chat", just switch to it
        for cid, session in self.open_tabs.items():
            if (session.chat.get("title") == "New Chat"
                    and not session.chat.get("messages")):
                for i in range(self.tab_widget.count()):
                    if self.tab_widget.widget(i) is session.chat_view:
                        self.tab_widget.setCurrentIndex(i)
                        return

        chat = create_chat()
        session = self._add_tab(chat, switch_to=True)
        self.active_chat_id = chat["id"]
        # A single insert, not a full load_chat_list() rebuild: that rebuilds
        # every row in the sidebar (one QWidget with icon-bearing buttons per
        # *existing* chat) and was the dominant cost behind "New Chat feels
        # slow" once the sidebar has more than a handful of chats. The new
        # chat is always the newest, so it always belongs at the top.
        self.chat_history.add_chat(chat["id"], chat.get("title", "New Chat"))
        self.chat_history.select_chat_by_id(chat["id"])
        self._update_quick_settings_for(session)

    def open_settings(self):
        """Open the settings dialog."""
        dialog = SettingsDialog(self.config, self)
        dialog.bulk_rename_requested.connect(lambda: self.bulk_rename_chats(dialog))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            dialog.get_config()
            save_config(self.config)
            self.chat_history.set_status_dot_style(self.config.get("status_dot_style", "circle"))
            self._refresh_all_tab_indicators()
            self.apply_theme()
            self.load_chat_list()
            if self.active_chat_id:
                self.chat_history.select_chat_by_id(self.active_chat_id)
            self.update_llm_client()
            self._refresh_model_combo()
            session = self._tab_for_chat(self.active_chat_id) if self.active_chat_id else None
            if session:
                self._update_quick_settings_for(session)

    def open_tasks(self):
        """Open the task/template manager."""
        dialog = TasksDialog(theme=self._theme, parent=self)
        dialog.task_played.connect(lambda prompt: self.send_message(prompt))
        dialog.exec()

    def bulk_rename_chats(self, parent=None):
        """Retitle every chat with the saved default model (Settings → UI)."""
        parent = parent or self
        redo = confirm_bulk_rename(parent, self.config)
        if redo is None:
            return
        chat_ids = bulk_rename_targets(redo)
        worker = BulkRenameWorker(self.config, chat_ids, redo)
        worker.renamed.connect(self._apply_title)
        dialog = BulkRenameDialog(worker, len(chat_ids), parent)
        worker.start()
        dialog.exec()

    def _apply_title(self, chat_id: str, title: str):
        """Reflect a bulk-rename title (already on disk) in the sidebar and any open tab."""
        session = self.open_tabs.get(chat_id)
        if session:
            # The tab saves its own copy, and one of those saves may have landed
            # between the worker's write and this slot, so put the title in the
            # copy and write it again.
            session.chat["title"] = title
            session.chat["title_source"] = TITLE_SOURCE_MODEL
            save_chat(session.chat)
            self._update_tab_title(session)
        self.chat_history.update_chat_title(chat_id, title)

    def edit_chat(self, chat_id: str):
        """Rename / generate a title for / export a chat from the sidebar."""
        # An open tab's chat dict is the live copy (it may hold messages the
        # disk hasn't caught up with, and its next save would clobber a title
        # written only to disk), so edit that one when there is one.
        session = self.open_tabs.get(chat_id)
        chat = session.chat if session else get_chat(chat_id)
        if not chat:
            return
        dialog = EditChatDialog(chat, self.config, theme=self._theme, parent=self)
        if dialog.exec() != EditChatDialog.DialogCode.Accepted:
            return
        title, source = dialog.title(), dialog.title_source()
        if title == chat.get("title") and source == chat.get("title_source"):
            return
        chat["title"] = title
        if source:
            chat["title_source"] = source
        else:
            chat.pop("title_source", None)
        save_chat(chat)
        self.chat_history.update_chat_title(chat_id, title)
        if session:
            self._update_tab_title(session)

    # ── Message rendering ─────────────────────────────────────────

    def _render_message(self, chat_view: ChatView, msg: dict, index: int):
        """Render ``chat["messages"][index]`` into a ChatView (used when loading a tab)."""
        role = msg.get("role")
        if role == "user":
            labels = "\n".join(attachment_label(ref) for ref in msg.get("attachments", []) if isinstance(ref, dict))
            content = msg.get("content", "")
            chat_view.append_message("user", {"content": content, "attachments": msg.get("attachments", [])},
                                     render=False, source=index)
        elif role == "assistant":
            # Narration comes first: the model wrote it *before* deciding on the
            # tool calls in the same message, and that is the order the live
            # stream renders it in.  A reasoning-only round still gets a card
            # for its reasoning.
            reasoning = msg.get("reasoning_content") or msg.get("reasoning")
            if msg.get("content") or reasoning:
                chat_view.append_message(
                    "assistant", msg.get("content") or "",
                    reasoning_content=reasoning,
                    render=False, source=index,
                )
            if msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    try:
                        args = json.loads(tc["function"]["arguments"]) if isinstance(
                            tc["function"].get("arguments"), str
                        ) else tc["function"].get("arguments", {})
                    except (json.JSONDecodeError, KeyError):
                        args = {}
                    chat_view.append_message("tool_request", {
                        "tool_call_id": tc["id"],
                        "name": tc["function"]["name"],
                        "args": args,
                    }, render=False)
        elif role == "tool":
            chat_view.append_message("tool_result", {
                "tool_call_id": msg.get("tool_call_id", ""),
                "content": msg["content"],
                "declined": False,
            }, render=False)

    # ── Sending messages ──────────────────────────────────────────

    def send_message(self, text: str, images: list = None):
        """Send a message from the active tab to the LLM.

        A turn that is already in flight used to be abandoned from here
        (``_process_response`` -> ``_abandon_worker_for``), so typing a second
        thought while the agent worked silently threw the first one away. Now it is
        queued, shown above the composer, and sent when the turn ends.
        """
        if not self.active_chat_id:
            return
        session = self._tab_for_chat(self.active_chat_id)
        if not session:
            return
        if self._session_busy(session):
            self._enqueue_for_turn(session, text, images or [])
            return
        self._start_turn(session, text, images)

    @staticmethod
    def _session_busy(session: _TabSession) -> bool:
        return bool(session and (session.worker is not None or session.thinking))

    def _start_turn(self, session: _TabSession, text: str, images: list = None):
        """Begin a turn in *session*: the old send_message body."""
        if images is None:
            images = []

        refs = []
        for image_path in images:
            try:
                refs.append(import_image(image_path, image_path.name,
                    max_dimension=self.config.get("image_max_dimension", 4096),
                    max_mb=self.config.get("image_max_mb", 4.5),
                    quality=self.config.get("image_quality", 85)))
            except Exception as exc:
                QMessageBox.warning(self, "Image unavailable", f"Could not import {image_path.name}: {exc}")
        user_msg = {"role": "user", "content": text, "ts": now_ts(), **({"attachments": refs} if refs else {})}
        session.chat["messages"].append(user_msg)
        display_content = "\n".join([*(attachment_label(ref) for ref in refs), text]).strip()
        session.chat_view.append_message("user", {"content": text, "attachments": refs},
                                         source=len(session.chat["messages"]) - 1)
        # Persist before request construction: pasted/temp images are now durable.
        save_chat(session.chat)

        # Build message history
        messages = []
        system_msg = self.config.get("system_message", "")
        if system_msg:
            messages.append({"role": "system", "content": render_system_message(system_msg)})
        raw = clean_dangling_tool_calls(list(session.chat["messages"]))
        raw = elide_old_tool_results(raw, self.config.get("context_keep_turns", 0))
        messages.extend(resolve_history(raw,
            attachment_keep_turns=self.config.get("attachment_context_keep_turns", 4),
            max_dimension=self.config.get("image_max_dimension", 4096),
            max_mb=self.config.get("image_max_mb", 4.5),
            quality=self.config.get("image_quality", 85)))

        # Update chat title from first message
        if session.chat["title"] == "New Chat":
            title_source = text or (images[0].name if images else "")
            short = title_source[:50] + ("..." if len(title_source) > 50 else "")
            session.chat["title"] = short
            self.chat_history.update_chat_title(session.chat["id"], short)
            save_chat(session.chat)
            self._update_tab_title(session)

        self._stop_btn.show()
        session.thinking = True
        # A new turn makes the queue live again (a Stop parks it until the user
        # releases it) and the composer has to say that Enter now queues.
        session.queue.held = False
        self._refresh_queue_ui(session)
        self._update_tab_title(session)
        self._update_quick_settings_for(session)
        self._process_response(session, messages)

    # ── Queued input (typed while a turn runs) ────────────────────

    def _enqueue_for_turn(self, session: _TabSession, text: str, images: list):
        session.queue.enqueue(text, images)
        self._refresh_queue_ui(session)

    def _refresh_queue_ui(self, session: _TabSession):
        """Refresh this tab's queue strip, including while it is in background."""
        if not session or not session.chat_input:
            return
        session.chat_input.set_queue_state(
            session.queue.previews(), session.queue.held, self._session_busy(session)
        )

    def _release_queued(self, session: _TabSession):
        """Send the oldest queued message. Callers check the tab is idle first: a
        running turn's own end is what releases the queue, and a Stop parks it."""
        if not session or self._session_busy(session) or not session.chat:
            return
        if session.queue.is_empty():
            return
        nxt = session.queue.take_head()
        session.queue.held = False
        self._refresh_queue_ui(session)
        self._start_turn(session, nxt.text, nxt.images)

    def _on_empty_submit(self):
        """Compatibility helper for the active tab's empty-submit action."""
        session = self._tab_for_chat(self.active_chat_id) if self.active_chat_id else None
        if session and not self._session_busy(session):
            self._release_queued(session)

    def _recall_queued(self, direction: int):
        """Compatibility helper for recalling from the active tab."""
        session = self._tab_for_chat(self.active_chat_id) if self.active_chat_id else None
        if session and session.chat_input:
            self._recall_queued_for(session, session.chat_input, direction)

    def _recall_queued_for(self, session: _TabSession, composer: ChatInputWidget,
                           direction: int):
        """Move a queued message back into the owning tab's composer for editing."""
        if not session or session.queue.is_empty() or not composer.composer_empty():
            return
        item = session.queue.take_newest() if direction < 0 else session.queue.take_oldest()
        if not item.text and not item.images:
            return
        composer.set_composer_text(item.text)
        if item.images:
            composer.attach_paths(item.images)
        self._refresh_queue_ui(session)

    def _process_response(self, session: _TabSession, messages: list[dict]):
        """Launch a background worker for a tab's LLM request."""
        chat_id = session.chat["id"]
        self._abandon_worker_for(session)

        tool_confirmation = self.config.get("tool_confirmation", "none")
        worker = ChatWorker(
            self.llm_client,
            messages,
            tool_confirmation=tool_confirmation,
            reasoning_effort=(session.chat["reasoning_effort"]
                if isinstance(session.chat.get("reasoning_effort"), str)
                else self.config.get("reasoning_effort", "")),
            preserve_reasoning=bool(self.config.get("preserve_reasoning", False)),
            model=self._model_for_session(session),
            recovery_options={"chat_id": chat_id, **recovery_options(self.config)},
            timestamps_in_provider_view=self.config.get("timestamps_in_provider_view", "tools"),
            stream=bool(self.config.get("stream", DEFAULTS["stream"])),
        )
        thread = QThread()
        worker.moveToThread(thread)

        # Map worker to chat so handlers can find their session via sender()
        self._worker_to_chat[id(worker)] = chat_id

        # Connect directly to self methods — PySide6 auto-detects the
        # thread boundary and uses QueuedConnection because worker lives
        # in the background thread and self lives in the main thread.
        worker.response.connect(self._on_worker_response)
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(self._on_worker_finished)
        worker.sudo_password_requested.connect(self._on_sudo_password_requested)
        worker.question_requested.connect(self._on_worker_question)

        thread.started.connect(worker.run)
        thread.start()

        session.worker = worker
        session.worker_thread = thread

    # ── Worker signal handlers ────────────────────────────────────

    def _sender_chat_id(self) -> str | None:
        """Return the chat_id for the worker that emitted the current signal."""
        worker = self.sender()
        return self._worker_to_chat.get(id(worker)) if worker else None

    def _on_worker_response(self, response: dict):
        chat_id = self._sender_chat_id()
        if not chat_id:
            return
        session = self._tab_for_chat(chat_id)
        if not session:
            return
        if not isinstance(response, dict) or "type" not in response:
            return

        # Tick the token count during the turn: intermediate events carry the
        # running turn usage, and a live total is more useful than one that only
        # appears once control returns to the user. The persisted chat total is
        # the base and is not written here, so this is idempotent across a turn's
        # events and a failed turn leaves the display untouched.
        self._update_live_tokens(session, response)

        if response["type"] in ("delta", "reasoning_delta"):
            self._on_stream_delta(session, response)
        elif response["type"] == "stream_reset":
            self._on_stream_reset(session, response)
        elif response["type"] == "final_response":
            self._handle_final_response(session, response)
        elif response["type"] == "context_compacted":
            # A harness notice, not an assistant turn: render it in its own
            # highlighted card (see ChatView's "notice" role) instead of the
            # Assistant bubble it used to be shown as.
            session.chat_view.append_message(
                "notice", response.get("message", "Context recovery — full history retained."))
        elif response["type"] == "retrying":
            # Backoff on a transient failure (overload, timeout, 5xx, dropped
            # route): surface the wait instead of hanging silently.
            if session is self._tab_for_chat(self.active_chat_id):
                label = {"timeout": "Timeout", "server": "Server error",
                         "unreachable": "Unreachable", "empty": "Empty response"}.get(
                    response.get("reason"), "Overloaded")
                self.chat_history.set_retrying(
                    "{} — retrying in {:.1f}s ({}/{})".format(
                        label,
                        response.get("delay_secs", 0),
                        response.get("attempt", 0),
                        response.get("max_attempts", 0),
                    )
                )
        elif response["type"] == "request_started":
            # The announced backoff is over and the request is in flight again
            # (a retry, or a context-recovery summary call). Show the honest
            # in-flight state. No timer can race a later turn or another tab.
            if (session is self._tab_for_chat(self.active_chat_id)
                    and session.thinking and not session.tool_running):
                self.chat_history.set_thinking(True)
        elif response["type"] == "tool_request":
            session.thinking = True
            session.tool_running = True
            self._update_tab_title(session)
            # Refresh the status dot *before* the singleShot below unblocks the
            # worker — set_tool_running() forces an immediate repaint so the
            # orange state is actually visible for auto-approved tools.
            if session is self._tab_for_chat(self.active_chat_id):
                self._update_quick_settings_for(session)
            session.chat_view.append_message("tool_request", response)
            # Must mirror llm_client.chat()'s skip_confirm logic exactly. When
            # the core auto-approves it ignores the value we send back, so a
            # dialog shown here would be cosmetic — declining would not stop
            # the tool from running.
            tc = self.config.get("tool_confirmation")
            skip_confirm = (
                tc == "all"
                or session.tools_approved_for_session
                or (tc == "safe" and tools.is_readonly_tool(response.get("name", "")))
            )
            if skip_confirm:
                tool_call_id = response["tool_call_id"]
                QTimer.singleShot(0, lambda cid=tool_call_id, s=session: (
                    s.worker.send_confirmation({"confirmed": True, "tool_call_id": cid})
                    if s.worker else None
                ))
            else:
                self._handle_tool_confirm(chat_id, session, response)
        elif response["type"] == "assistant_tool_calls":
            # The narration the model wrote alongside its tool calls is
            # persisted and shows on reload, so it has to render live too —
            # before the tool cards, which is the order it was written in.  A
            # round that wrote no narration still carries the thinking the
            # live card was showing.
            msg = response["message"]
            preamble = (msg.get("content") or "").strip()
            reasoning = msg.get("reasoning_content") or msg.get("reasoning")
            _end_stream(session)
            had_live = session.chat_view.stream_discard(render=False)
            if preamble or reasoning:
                session.chat_view.append_message(
                    "assistant", preamble,
                    reasoning_content=reasoning,
                    source=len(session.chat["messages"]),
                )
            elif had_live:
                session.chat_view.render_now()
            session.chat["messages"].append(response["message"])
            save_chat(session.chat)
        elif response["type"] == "question_result":
            # The generator already has this on its own message list; persist it
            # too, or the assistant tool_calls message above is left dangling.
            # The event carries the creation-time ts; copy it so the persisted
            # stamp is the one the model saw.
            session.chat["messages"].append({
                "role": "tool",
                "tool_call_id": response["tool_call_id"],
                "content": response.get("content", ""),
                "ts": response.get("ts") or now_ts(),
            })
            save_chat(session.chat)
        elif response["type"] == "tool_result":
            session.tool_running = False
            session.thinking = True  # still thinking after tool result
            self._update_tab_title(session)
            if session is self._tab_for_chat(self.active_chat_id):
                self._update_quick_settings_for(session)
            session.chat["messages"].append({
                "role": "tool",
                "tool_call_id": response["tool_call_id"],
                "content": response["content"],
                "ts": response.get("ts") or now_ts(),
            })
            save_chat(session.chat)
            session.chat_view.append_message("tool_result", response)

    def _on_worker_error(self, error_msg: str):
        chat_id = self._sender_chat_id()
        if not chat_id:
            return
        session = self._tab_for_chat(chat_id)
        if not session:
            return
        # A partial streamed reply is salvageable on screen but it is NOT an
        # answer: keep the bubble, label it, and persist nothing (a failed turn
        # never reaches _handle_final_response).
        pending, session.stream_pending = session.stream_pending, ""
        reasoning, session.stream_reasoning_pending = session.stream_reasoning_pending, ""
        session.stream_flush_scheduled = False
        if reasoning:
            session.chat_view.stream_append_reasoning(reasoning, render=False)
        if pending:
            session.chat_view.stream_append(pending, render=False)
        session.chat_view.stream_mark_incomplete(
            "Incomplete — the reply was cut off and was not saved.")
        session.chat_view.append_message("error", f"Error: {error_msg}")
        # The run died mid-turn: the last assistant message may hold tool_calls
        # with no result behind them, which 400s on the next request.
        if session.chat:
            session.chat["messages"] = clean_dangling_tool_calls(session.chat["messages"])
            save_chat(session.chat)
        session.thinking = False
        session.tool_running = False
        self._update_tab_title(session)
        if session is self._tab_for_chat(self.active_chat_id):
            self._stop_btn.hide()
            self._update_quick_settings_for(session)
        # A failed turn does not spend the queue: it stays visible, and Enter sends it.
        self._refresh_queue_ui(session)
        if session.worker_thread and session.worker_thread.isRunning():
            session.worker_thread.quit()

    def _on_worker_finished(self):
        chat_id = self._sender_chat_id()
        worker = self.sender()
        if chat_id:
            self._worker_to_chat.pop(id(worker), None)
        if self._active_question_worker is worker and self._active_question_dialog:
            self._active_question_dialog.reject()
        self._pending_questions = [
            item for item in self._pending_questions if item[1] is not worker
        ]
        if not chat_id:
            return
        session = self._tab_for_chat(chat_id)
        if not session or session.worker is not worker:
            return
        if session.worker_thread and session.worker_thread.isRunning():
            session.worker_thread.quit()
            session.worker_thread.wait(5000)
        if getattr(self, "_sudo_dialog_worker", None) is self.sender():
            self._sudo_dialog.reject()
        session.worker = None
        session.worker_thread = None
        session.thinking = False
        session.tool_running = False
        self._update_tab_title(session)
        if session is self._tab_for_chat(self.active_chat_id):
            self._stop_btn.hide()
            self._update_quick_settings_for(session)

        # The turn ended on its own, so what was typed while it ran goes out now.
        # (A Stop parks the queue instead -- see _stop_worker -- and a failed turn
        # holds it for the user to decide.)
        if not session.queue.is_empty() and not session.queue.held:
            self._release_queued(session)
        else:
            self._refresh_queue_ui(session)

    # ── Worker lifecycle ──────────────────────────────────────────

    def _abandon_worker_for(self, session: _TabSession):
        """Disconnect signals from a tab's worker and let it die silently."""
        if session.worker is not None:
            self._worker_to_chat.pop(id(session.worker), None)
            session.worker.cancel()
            if getattr(self, "_sudo_dialog_worker", None) is session.worker:
                self._sudo_dialog.reject()
            if self._active_question_worker is session.worker and self._active_question_dialog:
                self._active_question_dialog.reject()
            self._pending_questions = [
                item for item in self._pending_questions if item[1] is not session.worker
            ]
            try:
                session.worker.response.disconnect(self._on_worker_response)
                session.worker.error.disconnect(self._on_worker_error)
                session.worker.finished.disconnect(self._on_worker_finished)
                session.worker.sudo_password_requested.disconnect(
                    self._on_sudo_password_requested)
                session.worker.question_requested.disconnect(
                    self._on_worker_question)
            except (TypeError, RuntimeError):
                pass

        if session.worker_thread is not None:
            session.worker_thread.quit()
            self._abandoned_workers.append((session.worker_thread, session.worker))
            session.worker_thread.finished.connect(self._reap_abandoned_workers)

        session.worker = None
        session.worker_thread = None
        # A live streaming bubble belongs to the worker that was filling it.
        # Abandoned mid-stream (Stop, tab closed, worker replaced) it becomes a
        # labelled partial: never extended by a later turn, never persisted.
        pending, session.stream_pending = session.stream_pending, ""
        reasoning, session.stream_reasoning_pending = session.stream_reasoning_pending, ""
        session.stream_flush_scheduled = False
        if reasoning:
            session.chat_view.stream_append_reasoning(reasoning, render=False)
        if pending:
            session.chat_view.stream_append(pending, render=False)
        session.chat_view.stream_mark_incomplete(
            "Interrupted — partial reply, not saved.")

    def _reap_abandoned_workers(self):
        """Drop references to abandoned threads that have finished."""
        self._abandoned_workers = [
            (t, w) for t, w in self._abandoned_workers if t.isRunning()
        ]

    def _stop_worker(self):
        """User pressed Stop — stop the active tab's worker."""
        session = self._tab_for_chat(self.active_chat_id) if self.active_chat_id else None
        if not session:
            return

        self._abandon_worker_for(session)

        self._stop_btn.hide()
        session.thinking = False
        session.tool_running = False
        self._update_tab_title(session)
        self._update_quick_settings_for(session)

        # Stop means stop: the queue is parked, not spent, so the next thing that
        # runs is the user's decision. Enter in an empty composer releases it.
        if not session.queue.is_empty():
            session.queue.held = True
        self._refresh_queue_ui(session)

        if session.chat:
            session.chat["messages"] = clean_dangling_tool_calls(session.chat["messages"])
            session.chat_view.append_message("assistant", "⏹ *Stopped*")
            save_chat(session.chat)

    def _redact_last(self):
        """User pressed Redact Last — drop the last raw message from the
        active tab's chat and rebuild the view from what remains.

        Refused while a turn is in flight: popping messages out from under a
        running generator (which holds its own in-memory snapshot for the
        whole run) would race with the worker's own saves.
        """
        session = self._tab_for_chat(self.active_chat_id) if self.active_chat_id else None
        if not session or not session.chat:
            return
        if session.worker is not None:
            QMessageBox.information(
                self, "Redact Last",
                "Cannot redact while a response is in progress. Press Stop first."
            )
            return
        if not session.chat.get("messages"):
            return

        session.chat["messages"] = redact_last_message(session.chat["messages"])
        save_chat(session.chat)

        session.chat_view.clear()
        for index, msg in enumerate(session.chat["messages"]):
            self._render_message(session.chat_view, msg, index)
        session.chat_view.render_now()

    # ── Tool confirmation ─────────────────────────────────────────

    def _handle_tool_confirm(self, chat_id: str, session: _TabSession, tool_info: dict):
        """Show confirmation dialog for tool execution."""
        if not session.worker:
            return
        dialog = ToolConfirmDialog(tool_info, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.confirmed:
            if dialog.approve_session:
                session.tools_approved_for_session = True
            session.worker.send_confirmation({
                "confirmed": True,
                "yolo_turn": False,  # Session approval is owned by the Qt frontend.
                "tool_call_id": tool_info["tool_call_id"],
            })
        else:
            session.worker.send_confirmation(None)

    # ── Question dialog ────────────────────────────────────────

    def _on_worker_question(self, question_data: dict):
        """Handle a question_request from a worker (queued one-at-a-time)."""
        chat_id = self._sender_chat_id()
        if not chat_id:
            return
        session = self._tab_for_chat(chat_id)
        if not session or not session.worker:
            return

        worker = session.worker
        if self._question_dialog_open:
            # Queue the originating worker too: a replacement must not receive
            # an old worker's answer when this question is eventually shown.
            self._pending_questions.append((chat_id, worker, question_data))
            # Flash the tab title to indicate it's waiting
            session.thinking = True
            self._update_tab_title(session)
            return

        self._show_question_dialog(chat_id, worker, question_data)

    def _show_question_dialog(self, chat_id: str, worker: ChatWorker, question_data: dict):
        """Show a question only while its originating worker is still waiting."""
        session = self._tab_for_chat(chat_id)
        if not session or session.worker is not worker or not worker.is_question_pending():
            return
        self._question_dialog_open = True

        tab_title = session.chat.get("title", "New Chat")[:30]
        questions = question_data.get("questions", [])
        dialog = QuestionDialog(tab_title, questions, self._theme, self)
        self._active_question_dialog = dialog
        self._active_question_worker = worker
        try:
            result = dialog.exec()
            current = self._tab_for_chat(chat_id)
            if current and current.worker is worker and worker.is_question_pending():
                if result == QDialog.DialogCode.Accepted and any(a.strip() for a in dialog.answers):
                    worker.send_question_response({
                        "answered": True,
                        "tool_call_id": question_data["tool_call_id"],
                        "answers": dialog.answers,
                    })
                else:
                    worker.send_question_response(None)
        finally:
            self._active_question_dialog = None
            self._active_question_worker = None
            self._question_dialog_open = False

        current = self._tab_for_chat(chat_id)
        if current:
            current.thinking = bool(current.worker and current.worker_thread
                                    and current.worker_thread.isRunning())
            self._update_tab_title(current)

        # Skip stale queued requests; never deliver an old answer to a new run.
        while self._pending_questions:
            next_chat_id, next_worker, next_data = self._pending_questions.pop(0)
            next_session = self._tab_for_chat(next_chat_id)
            if next_session and next_session.worker is next_worker and next_worker.is_question_pending():
                next_session.thinking = bool(next_session.worker_thread
                                             and next_session.worker_thread.isRunning())
                self._update_tab_title(next_session)
                self._show_question_dialog(next_chat_id, next_worker, next_data)
                break

    def _on_sudo_password_requested(self, host: str = ""):
        """Show a password dialog when a sudo command needs a password.

        *host* names the remote machine the command runs on ("" for local), so
        the user knows which machine's password is being asked for.
        """
        chat_id = self._sender_chat_id()
        if not chat_id:
            return
        session = self._tab_for_chat(chat_id)
        if not session or not session.worker:
            return
        worker = session.worker
        dialog = QInputDialog(self)
        dialog.setWindowTitle(f"sudo Password — {host}" if host else "sudo Password")
        dialog.setLabelText(
            f"Enter sudo password for {host}:" if host else "Enter sudo password:")
        dialog.setTextEchoMode(QLineEdit.EchoMode.Password)
        self._sudo_dialog = dialog
        self._sudo_dialog_worker = worker
        try:
            accepted = dialog.exec()
            password = dialog.textValue()
        finally:
            self._sudo_dialog = None
            self._sudo_dialog_worker = None
        # exec() processes worker completion and tab changes while the prompt
        # is visible. Never reply to a retired worker or a subsequent request.
        current = self._tab_for_chat(chat_id)
        if current and current.worker is worker and worker.is_sudo_pending():
            worker.send_sudo_password(password if accepted and password else None)

    # ── Final response handling ───────────────────────────────────

    def _update_live_tokens(self, session: _TabSession, response: dict):
        """Show cumulative token usage including the in-flight turn.

        ``tool_request`` / ``question_request`` events carry the turn's running
        usage, so the sidebar count can advance after every model round instead
        of only when the turn ends. The persisted ``chat["usage"]`` total is the
        base and is *not* mutated here, so repeated events cannot double-count
        and the authoritative total is still written by ``add_usage`` in
        ``_handle_final_response``.
        """
        usage = response.get("usage")
        if not isinstance(usage, dict) or not usage:
            return
        base = session.chat.get("usage") if isinstance(session.chat, dict) else None
        base = base if isinstance(base, dict) else {}
        prompt = base.get("prompt_tokens", 0) + usage.get("prompt_tokens", 0)
        completion = base.get("completion_tokens", 0) + usage.get("completion_tokens", 0)
        session.prompt_tokens = prompt
        session.completion_tokens = completion
        if session is self._tab_for_chat(self.active_chat_id):
            self.chat_history.update_token_usage(prompt, completion)

    # ── live streaming (transient view state; nothing is persisted) ───
    # Text and reasoning deltas arrive as `delta` / `reasoning_delta` events.
    # They are buffered here and painted on a timer: at local-model speeds
    # repainting the QTextBrowser once per token is the churn that made the
    # last streaming attempt flash. ChatView renders the live bubble
    # incrementally (settled blocks as markdown, tail plain text; live
    # reasoning in its collapsible card); the persisted message is still
    # written by _handle_final_response, exactly as in batch mode.

    def _on_stream_delta(self, session: _TabSession, response: dict):
        text = response.get("text", "")
        if not text:
            return
        if response.get("type") == "reasoning_delta":
            session.stream_reasoning_pending += text
        else:
            session.stream_pending += text
        if session.stream_flush_scheduled:
            return
        session.stream_flush_scheduled = True
        QTimer.singleShot(_STREAM_FLUSH_MS,
                          lambda s=session: self._flush_stream(s))

    def _flush_stream(self, session: _TabSession):
        session.stream_flush_scheduled = False
        reasoning, session.stream_reasoning_pending = session.stream_reasoning_pending, ""
        text, session.stream_pending = session.stream_pending, ""
        if reasoning:
            session.chat_view.stream_append_reasoning(reasoning, render=not text)
        if text:
            session.chat_view.stream_append(text)

    def _on_stream_reset(self, session: _TabSession, response: dict):
        """A mid-reply drop: the partial answer is discarded before the one
        retry. The live bubble goes away and a notice card says why, so the
        rollback reads as a deliberate status change rather than a glitch."""
        _end_stream(session)
        session.chat_view.stream_discard(render=False)
        session.chat_view.append_message(
            "notice", response.get("message")
            or "Connection dropped mid-reply — partial answer discarded, retrying once.")

    def _handle_final_response(self, session: _TabSession, response: dict):
        """Handle the final text response from the LLM."""
        content = response.get("content", "")
        # The live bubble was view-only; the persisted answer below replaces it
        # in ONE markdown render. Pending deltas are superseded by `content`.
        _end_stream(session)
        session.chat_view.stream_discard(render=not content)

        # Accumulate into chat["usage"] rather than overwrite: LLMClient.chat()
        # reports usage per turn, and this label is more useful as "how much
        # context has this whole chat burned through" than "last turn only" —
        # it's the same signal that tells you when it's time to /compact or
        # redact. Stored on the chat dict (not just session state) so it
        # persists across reloads. Done *before* the save below so both land
        # in the same write instead of the usage total lagging a turn behind.
        totals = add_usage(session.chat, response.get("usage"))
        rate = response.get("tokens_per_second")
        if rate is not None:
            session.chat["last_response_tokens_per_second"] = rate
        else:
            session.chat.pop("last_response_tokens_per_second", None)
        session.prompt_tokens = totals["prompt_tokens"]
        session.completion_tokens = totals["completion_tokens"]

        if content:
            assistant_msg = response.get("message") or {"role": "assistant", "content": content}
            session.chat["messages"].append(assistant_msg)
            reasoning = assistant_msg.get("reasoning_content") or assistant_msg.get("reasoning")
            session.chat_view.append_message("assistant", content, reasoning_content=reasoning,
                                             source=len(session.chat["messages"]) - 1)
        save_chat(session.chat)
        if session is self._tab_for_chat(self.active_chat_id):
            self.chat_history.update_token_usage(
                session.prompt_tokens, session.completion_tokens)
            self.chat_history.update_response_rate(rate)

    def _update_quick_settings_for(self, session: _TabSession):
        """Update the sidebar quick-settings panel for a given tab."""
        self.chat_history.update_quick_settings(
            self._model_for_session(session),
            session.chat["reasoning_effort"]
            if isinstance(session.chat.get("reasoning_effort"), str) else "global",
        )
        self.chat_history.update_token_usage(
            session.prompt_tokens, session.completion_tokens)
        self.chat_history.update_response_rate(session.chat.get("last_response_tokens_per_second"))
        # Drive the status dot + label from this tab's state
        if session.tool_running:
            self.chat_history.set_tool_running(True)
        elif session.thinking:
            self.chat_history.set_thinking(True)
        else:
            self.chat_history.set_thinking(False)

    # ── Clean shutdown ────────────────────────────────────────────

    def closeEvent(self, event):
        """Save all open tabs and stop running workers before closing.

        QThreads that are still running when the window is destroyed abort the
        process ("QThread: Destroyed while thread is still running"), so cancel
        every live worker and wait briefly for its thread to exit first.
        """
        self._save_open_tabs()
        for session in self.open_tabs.values():
            if session.chat:
                save_chat(session.chat)

        # Cancel all live workers (open tabs + already-abandoned ones), then
        # wait for their threads to finish so none is destroyed mid-run.
        threads: list[QThread] = []
        for session in self.open_tabs.values():
            if session.worker is not None:
                session.worker.cancel()
            if session.worker_thread is not None:
                threads.append(session.worker_thread)
        for thread, worker in self._abandoned_workers:
            if worker is not None:
                worker.cancel()
            if thread is not None:
                threads.append(thread)

        for thread in threads:
            if thread is not None and thread.isRunning():
                thread.quit()
        for thread in threads:
            if thread is not None and thread.isRunning():
                thread.wait(3000)

        # Cancel any pending queued questions so their workers don't hang.
        # Do not reply to a replacement worker from a retired queued request.
        for chat_id, worker, _ in self._pending_questions:
            session = self._tab_for_chat(chat_id)
            if session and session.worker is worker and worker.is_question_pending():
                worker.send_question_response(None)
        self._pending_questions.clear()
        if self._active_question_dialog:
            self._active_question_dialog.reject()
        if getattr(self, "_sudo_dialog", None):
            self._sudo_dialog.reject()

        super().closeEvent(event)


class QuestionDialog(QDialog):
    """Modal dialog for answering LLM questions — one at a time, tab-aware."""

    def __init__(self, tab_title: str, questions: list[dict], theme: dict, parent=None):
        super().__init__(parent)
        self.answers: list[str] = []
        self._button_groups: list[QButtonGroup] = []
        self._other_buttons: list[QRadioButton] = []
        self._other_inputs: list[QLineEdit] = []
        self.setup_ui(tab_title, questions, theme)

    def setup_ui(self, tab_title: str, questions: list[dict], theme: dict):
        """Build the question dialog with radio buttons for each question."""
        self.setWindowTitle(f"Pengy — Tab: {tab_title}")
        self.setModal(True)
        # No window size constraints here on purpose. A toplevel that advertises
        # a maximum width opens at its minimum *height* on COSMIC (cosmic-comp
        # keeps the requested width but substitutes minimumSizeHint().height()),
        # which collapsed the option list to a ~70px sliver. The width cap is
        # applied to the computed size below instead.

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        header = QLabel(f"<b>Questions from tab:</b> {tab_title}")
        header.setStyleSheet(f"color: {theme['fg']}; padding: 4px;")
        layout.addWidget(header)

        pending_count = 0
        parent_window = self.parent()
        if parent_window and hasattr(parent_window, '_pending_questions'):
            pending_count = len(parent_window._pending_questions)
        if pending_count:
            note = QLabel(f"[{pending_count} pending question(s) in other tabs]")
            note.setStyleSheet(f"color: {theme['muted']}; font-size: 10pt; padding: 0 4px;")
            layout.addWidget(note)

        # Scroll area for multiple questions
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(f"QScrollArea {{ border: none; background: {theme['bg']}; }}")
        scroll_widget = QWidget()
        scroll_layout = QVBoxLayout(scroll_widget)
        scroll_layout.setSpacing(16)

        for qi, q in enumerate(questions):
            group_box = QGroupBox()
            group_box.setStyleSheet(f"""
                QGroupBox {{
                    color: {theme['primary']};
                    font-weight: bold;
                    border: 1px solid {theme['border_soft']};
                    border-radius: 6px;
                    margin-top: 8px;
                    padding: 12px 8px 8px 8px;
                }}
                QGroupBox::title {{
                    subcontrol-origin: margin;
                    left: 10px;
                    padding: 0 4px;
                }}
            """)
            group_box.setTitle(q.get("header", f"Question {qi + 1}"))

            group_layout = QVBoxLayout(group_box)

            question_label = QLabel(q.get("question", ""))
            question_label.setWordWrap(True)
            question_label.setStyleSheet(f"color: {theme['fg']}; font-weight: normal; padding: 4px 0;")
            group_layout.addWidget(question_label)

            btn_group = QButtonGroup(self)
            self._button_groups.append(btn_group)

            options = q.get("options", [])
            for oi, opt in enumerate(options):
                radio = QRadioButton()
                label_text = opt.get("label", "")
                desc = opt.get("description", "")
                radio.setText(f"{label_text}  —  {desc}" if desc else label_text)
                radio.setStyleSheet(f"""
                    QRadioButton {{
                        color: {theme['fg']};
                        padding: 3px 0;
                        spacing: 8px;
                    }}
                    QRadioButton::indicator {{
                        width: 14px;
                        height: 14px;
                    }}
                """)
                btn_group.addButton(radio, oi)
                group_layout.addWidget(radio)

                # Select first option by default
                if oi == 0:
                    radio.setChecked(True)

            # Web parity: every question also has a free-text "Other" choice.
            # Typing in the field selects the radio, and the field text (not
            # the "Other" label) is the answer.
            other_radio = QRadioButton("Other")
            other_radio.setStyleSheet(f"""
                QRadioButton {{
                    color: {theme['fg']};
                    padding: 3px 0;
                    spacing: 8px;
                }}
                QRadioButton::indicator {{
                    width: 14px;
                    height: 14px;
                }}
            """)
            other_input = QLineEdit()
            other_input.setPlaceholderText("Your own answer…")
            other_input.setStyleSheet(f"""
                QLineEdit {{
                    color: {theme['fg']};
                    background: {theme['bg']};
                    border: 1px solid {theme['border_soft']};
                    border-radius: 4px;
                    padding: 4px 6px;
                }}
            """)
            btn_group.addButton(other_radio, len(options))
            group_layout.addWidget(other_radio)
            group_layout.addWidget(other_input)
            if not options:
                other_radio.setChecked(True)
            other_input.textChanged.connect(
                lambda _text, radio=other_radio: radio.setChecked(True)
            )
            self._other_buttons.append(other_radio)
            self._other_inputs.append(other_input)

            scroll_layout.addWidget(group_box)

        scroll_layout.addStretch()
        scroll.setWidget(scroll_widget)
        layout.addWidget(scroll, stretch=1)

        # Buttons
        btn_layout = QHBoxLayout()

        submit_btn = QPushButton("Submit Answers")
        submit_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme['primary']};
                color: {theme['primary_fg']};
                border: none;
                border-radius: 6px;
                padding: 8px 24px;
                font-weight: bold;
            }}
            QPushButton:hover {{ background-color: {theme['primary_hover']}; }}
        """)
        submit_btn.clicked.connect(self._on_submit)
        btn_layout.addWidget(submit_btn)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme['danger']};
                color: white;
                border: none;
                border-radius: 6px;
                padding: 8px 24px;
                font-weight: bold;
            }}
            QPushButton:hover {{ background-color: {theme['danger_hover']}; }}
        """)
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)

        layout.addLayout(btn_layout)

        # Size to fit content, with reasonable limits.
        #
        # resize() alone is only a suggestion on Wayland: COSMIC opens a new
        # toplevel at the minimum size it was told about, so the height we want
        # has to be published as the dialog's minimum. Without that the
        # compositor honours only the bare layout minimum (header + buttons, no
        # choices) and the question list is unreadable.
        scroll_widget.adjustSize()
        hint = scroll_widget.sizeHint()
        avail = self.screen().availableGeometry()
        max_w = min(680, avail.width() - 60)
        max_h = min(650, avail.height() - 60)
        ideal_w = max(min(480, max_w), min(hint.width() + 40, max_w))
        ideal_h = max(min(280, max_h), min(hint.height() + 140, max_h))
        # Keep whole options visible even if the dialog is resized down later.
        scroll.setMinimumHeight(max(120, ideal_h - 140))
        self.setMinimumSize(min(ideal_w, 560), ideal_h)
        self.resize(ideal_w, ideal_h)

    def _on_submit(self):
        """Collect answers from all button groups."""
        self.answers = []
        for qi, bg in enumerate(self._button_groups):
            checked = bg.checkedButton()
            if checked is None:
                self.answers.append("")
            elif qi < len(self._other_buttons) and checked is self._other_buttons[qi]:
                self.answers.append(self._other_inputs[qi].text().strip())
            else:
                # Extract just the label from the button text ("label  —  description")
                full_text = checked.text()
                label = full_text.split("  —  ")[0] if "  —  " in full_text else full_text
                self.answers.append(label)
        self.accept()


class ToolConfirmDialog(QDialog):
    """Confirm one tool or approve tools for this tab until it is closed."""

    def __init__(self, tool_info: dict, parent=None):
        super().__init__(parent)
        self.confirmed = False
        self.approve_session = False
        self.setup_ui(tool_info)

    def setup_ui(self, tool_info: dict):
        """Build the confirmation dialog."""
        self.setWindowTitle(f"Confirm Tool: {tool_info['name']}")
        self.setModal(True)
        self.resize(840, 480)

        theme = self.parent()._theme if self.parent() is not None and hasattr(self.parent(), "_theme") else get_theme()

        layout = QVBoxLayout(self)

        header_label = QLabel(f"Execute tool: <b>{tool_info['name']}</b>")
        header_label.setStyleSheet(f"color: {theme['fg']}; padding: 8px;")
        layout.addWidget(header_label)

        args_label = QLabel("Arguments:")
        args_label.setStyleSheet(f"color: {theme['fg']}; padding: 0 8px;")
        layout.addWidget(args_label)

        args_text = json.dumps(tool_info.get("args", {}), indent=2)
        max_len = 4000
        if len(args_text) > max_len:
            args_text = args_text[:max_len] + f"\n... [truncated, {len(args_text)} chars total]"
        args_edit = QPlainTextEdit(args_text)
        args_edit.setReadOnly(True)
        args_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        args_edit.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        args_edit.setStyleSheet(f"color: {theme['fg']}; padding: 4px;")
        layout.addWidget(args_edit, stretch=1)

        btn_layout = QHBoxLayout()

        execute_btn = QPushButton("Execute")
        execute_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme['primary']}; color: {theme['primary_fg']}; border: none;
                border-radius: 6px; padding: 8px 18px; font-weight: bold;
            }}
            QPushButton:hover {{ background-color: {theme['primary_hover']}; }}
        """)
        execute_btn.clicked.connect(self._on_execute)
        btn_layout.addWidget(execute_btn)

        approve_session_btn = QPushButton("Execute & Don't Ask Again\nThis Session")
        approve_session_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme['warning']}; color: white; border: none;
                border-radius: 6px; padding: 8px 14px; font-weight: bold;
            }}
            QPushButton:hover {{ background-color: {theme['warning_hover']}; }}
        """)
        approve_session_btn.setToolTip("Approve all future tools in this chat tab until it is closed or the app exits. "
                               "Other tabs, questions, and sudo passwords still ask.")
        approve_session_btn.clicked.connect(self._on_approve_session)
        btn_layout.addWidget(approve_session_btn)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme['danger']}; color: white; border: none;
                border-radius: 6px; padding: 8px 18px; font-weight: bold;
            }}
            QPushButton:hover {{ background-color: {theme['danger_hover']}; }}
        """)
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)

        layout.addLayout(btn_layout)

    def _on_execute(self):
        self.confirmed = True
        self.approve_session = False
        self.accept()

    def _on_approve_session(self):
        self.confirmed = True
        self.approve_session = True
        self.accept()
