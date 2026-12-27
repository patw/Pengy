"""Tests for the tabbed-chat MainWindow.

Run with:  python -m pytest tests/test_tabs.py -v
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6", reason="PySide6 not installed")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QTabBar

from pengy.ui.main_window import MainWindow, _TabSession


# ── fixtures ───────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    app.processEvents()


@pytest.fixture
def tmp_cfg():
    from pengy.core.config import set_config_dir

    with tempfile.TemporaryDirectory(prefix="pengy-tabtest-") as cfg_dir:
        set_config_dir(cfg_dir)
        yield Path(cfg_dir)
    set_config_dir(None)


@pytest.fixture
def window(qapp, tmp_cfg, monkeypatch):
    """A fresh MainWindow pointed at a temp config directory, no real LLM."""
    from pengy.ui import main_window as mw_mod
    monkeypatch.setattr(mw_mod.LLMClient, "chat", lambda *a, **kw: (_ for _ in ()))
    monkeypatch.setattr(mw_mod.LLMClient, "__init__", lambda self, *a, **kw: None)

    w = MainWindow()
    qapp.processEvents()
    yield w
    # Clean teardown
    for cid, session in list(w.open_tabs.items()):
        if session.chat:
            from pengy.core.chat_manager import save_chat
            save_chat(session.chat)
    w.open_tabs.clear()
    while w.tab_widget.count() > 0:
        w.tab_widget.removeTab(0)
    w.close()
    qapp.processEvents()
    # The fixture removes tab pages by hand above; keep the window alive until
    # Qt can process deferred widget destruction before another modal exec().
    w.deleteLater()
    qapp.processEvents()


# ── helpers ─────────────────────────────────────────────────────────

def _tab_count(window: MainWindow) -> int:
    return window.tab_widget.count()


def _active_session(window: MainWindow) -> _TabSession | None:
    return window._tab_for_chat(window.active_chat_id) if window.active_chat_id else None


def _dirty_chat(session: _TabSession):
    """Make a chat non-empty so create_new_chat creates a real new tab."""
    session.chat["messages"] = [{"role": "user", "content": "hi"}]
    session.chat["title"] = "Dirty Chat"
    from pengy.core.chat_manager import save_chat
    save_chat(session.chat)


# ── tests ───────────────────────────────────────────────────────────


def test_each_tab_has_an_independent_status_dot(window):
    from PySide6.QtGui import QIcon

    first = _active_session(window)
    first.chat["title"] = "First"
    first.chat["messages"] = [{"role": "user", "content": "keep this tab"}]
    window._update_tab_title(first)
    window.create_new_chat()
    second = _active_session(window)
    second.chat["title"] = "Second"
    window._update_tab_title(second)

    def index_for(session):
        return next(i for i in range(window.tab_widget.count())
                    if window.tab_widget.widget(i) is session.chat_view)

    first_i, second_i = index_for(first), index_for(second)
    assert not window.tab_widget.tabIcon(first_i).isNull()
    assert not window.tab_widget.tabIcon(second_i).isNull()
    assert window.tab_widget.tabText(first_i) == "First"
    from PySide6.QtGui import QColor

    def center_color(index, mode=QIcon.Mode.Normal):
        pm = window.tab_widget.tabIcon(index).pixmap(13, 13, mode, QIcon.State.Off)
        image = pm.toImage()
        return image.pixelColor(image.width() // 2, image.height() // 2)

    assert center_color(first_i) == QColor(window._theme["success_soft"])
    assert "Idle" in window.tab_widget.tabToolTip(first_i)

    first.thinking = True
    window._update_tab_title(first)
    assert "Thinking" in window.tab_widget.tabToolTip(first_i)
    assert center_color(first_i) == QColor(window._theme["danger"])
    assert "●" not in window.tab_widget.tabText(first_i)
    assert "Idle" in window.tab_widget.tabToolTip(second_i)

    second.thinking = True
    second.tool_running = True
    window._update_tab_title(second)
    assert "Running Tool" in window.tab_widget.tabToolTip(second_i)
    assert center_color(second_i) == QColor(window._theme["running"])
    window.tab_widget.setCurrentIndex(first_i)
    assert "Running Tool" in window.tab_widget.tabToolTip(second_i)
    selected = window.tab_widget.tabIcon(first_i).pixmap(
        13, 13, QIcon.Mode.Selected, QIcon.State.Off)
    assert not selected.isNull()
    image = selected.toImage()
    assert image.pixelColor(image.width() // 2, image.height() // 2) == QColor(window._theme["danger"])

def test_sudo_dialog_closes_when_worker_finishes(window, monkeypatch):
    """A finished worker must not leave a clickable prompt with a stale target."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QInputDialog
    from pengy.ui.chat_worker import ChatWorker

    session = _active_session(window)
    worker = ChatWorker(object(), messages=[])
    worker._sudo_pending = True
    session.worker = worker
    window._worker_to_chat[id(worker)] = window.active_chat_id
    monkeypatch.setattr(window, "_sender_chat_id", lambda: window.active_chat_id)
    monkeypatch.setattr(window, "sender", lambda: worker)

    def finish_during_prompt():
        dialog = window.findChild(QInputDialog)
        assert dialog is not None and dialog.isVisible()
        worker._sudo_event.set()  # provider is no longer waiting
        window._on_worker_finished()
        assert not dialog.isVisible()

    QTimer.singleShot(0, finish_during_prompt)
    window._on_sudo_password_requested("")
    assert session.worker is None
    assert window._sudo_dialog is None


def test_sudo_dialog_closes_when_worker_abandoned(window):
    """Stop/replacement must dismiss the old prompt before it can be answered."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QInputDialog
    from pengy.ui.chat_worker import ChatWorker

    session = _active_session(window)
    worker = ChatWorker(object(), messages=[])
    worker._sudo_pending = True
    session.worker = worker
    window._worker_to_chat[id(worker)] = window.active_chat_id
    window._sender_chat_id = lambda: window.active_chat_id
    worker.response.connect(window._on_worker_response)
    worker.error.connect(window._on_worker_error)
    worker.finished.connect(window._on_worker_finished)
    worker.sudo_password_requested.connect(window._on_sudo_password_requested)
    worker.question_requested.connect(window._on_worker_question)
    from PySide6.QtCore import QThread
    session.worker_thread = QThread()

    def abandon_during_prompt():
        dialog = window.findChild(QInputDialog)
        assert dialog is not None and dialog.isVisible()
        window._abandon_worker_for(session)
        assert not dialog.isVisible()

    QTimer.singleShot(0, abandon_during_prompt)
    window._on_sudo_password_requested("")
    assert session.worker is None
    assert worker._cancelled.is_set()


class TestPerTabComposer:
    def test_each_tab_keeps_its_own_draft(self, window):
        first = _active_session(window)
        first.chat_input.set_composer_text("draft for first")
        _dirty_chat(first)
        window.create_new_chat()
        second = _active_session(window)
        second.chat_input.set_composer_text("draft for second")

        first_index = next(i for i in range(window.tab_widget.count())
                           if window.tab_widget.widget(i) is first.chat_view)
        second_index = next(i for i in range(window.tab_widget.count())
                            if window.tab_widget.widget(i) is second.chat_view)
        window.tab_widget.setCurrentIndex(first_index)
        assert window._composer_stack.currentWidget() is first.chat_input
        assert first.chat_input._edit.toPlainText() == "draft for first"
        window.tab_widget.setCurrentIndex(second_index)
        assert window._composer_stack.currentWidget() is second.chat_input
        assert second.chat_input._edit.toPlainText() == "draft for second"
        assert first.chat_input._edit.toPlainText() == "draft for first"

    def test_unsent_draft_is_not_persisted_when_tab_closes(self, window, tmp_cfg):
        session = _active_session(window)
        session.chat_input.set_composer_text("unsent private draft")
        index = next(i for i in range(window.tab_widget.count())
                     if window.tab_widget.widget(i) is session.chat_view)
        window._close_tab(index)
        stored = "".join(path.read_text(errors="replace")
                         for path in tmp_cfg.rglob("*.json") if path.is_file())
        assert "unsent private draft" not in stored

    def test_composer_send_is_bound_to_its_own_active_tab(self, window, monkeypatch):
        first = _active_session(window)
        _dirty_chat(first)
        window.create_new_chat()
        second = _active_session(window)
        sent = []
        monkeypatch.setattr(window, "send_message", lambda text, images: sent.append(text))

        first.chat_input.message_sent.emit("background draft", [])
        assert sent == []
        second.chat_input.message_sent.emit("second tab", [])
        assert sent == ["second tab"]

    def test_new_tab_composer_is_empty_and_queue_refresh_is_tab_local(self, window):
        first = _active_session(window)
        first.chat_input.set_composer_text("first draft")
        _dirty_chat(first)
        window.create_new_chat()
        second = _active_session(window)
        assert second.chat_input is not first.chat_input
        assert second.chat_input._edit.toPlainText() == ""
        first.queue.enqueue("queued for first", [])
        window._refresh_queue_ui(first)
        assert "queued for first" in first.chat_input._queue_label.text()
        assert "queued for first" not in second.chat_input._queue_label.text()


class TestTabLifecycle:
    def test_starts_with_one_tab(self, window):
        assert _tab_count(window) == 1
        assert window.active_chat_id is not None

    def test_new_chat_adds_tab(self, window):
        """create_new_chat reuses an empty 'New Chat', so dirty it first."""
        _dirty_chat(_active_session(window))
        before = _tab_count(window)
        window.create_new_chat()
        assert _tab_count(window) == before + 1

    def test_close_tab_removes_it(self, window):
        _dirty_chat(_active_session(window))
        window.create_new_chat()
        second_id = window.active_chat_id
        before = _tab_count(window)

        for i in range(window.tab_widget.count()):
            if window.tab_widget.widget(i) is window.open_tabs[second_id].chat_view:
                window._close_tab(i)
                break

        assert _tab_count(window) == before - 1
        assert second_id not in window.open_tabs

    def test_empty_new_chat_tab_is_reused(self, window):
        """Loading a sidebar chat should replace an empty 'New Chat' tab."""
        assert _tab_count(window) == 1
        only_id = next(iter(window.open_tabs))
        assert window.open_tabs[only_id].chat["title"] == "New Chat"
        assert not window.open_tabs[only_id].chat.get("messages")

        from pengy.core.chat_manager import create_chat, save_chat
        chat = create_chat()
        chat["title"] = "Real Chat"
        chat["messages"] = [{"role": "user", "content": "hello"}]
        save_chat(chat)

        window._load_into_new_tab(chat["id"])
        assert _tab_count(window) == 1
        assert window.active_chat_id == chat["id"]
        assert only_id not in window.open_tabs

    def test_close_last_tab_creates_new(self, window):
        _dirty_chat(_active_session(window))
        window.create_new_chat()
        while _tab_count(window) > 1:
            window._close_tab(0)

        window._close_tab(0)
        assert _tab_count(window) >= 1
        assert window.active_chat_id is not None


class TestTabAppearance:
    def test_tabs_use_natural_width(self, window):
        assert not window.tab_widget.tabBar().expanding()

    def test_close_button_is_custom_and_right_aligned(self, window):
        bar = window.tab_widget.tabBar()
        right = bar.tabButton(0, QTabBar.ButtonPosition.RightSide)
        left = bar.tabButton(0, QTabBar.ButtonPosition.LeftSide)
        assert right is not None
        assert right.property("pengyIcon") == "close"
        assert left is None

    def test_close_button_tracks_tab_after_reordering(self, window):
        _dirty_chat(_active_session(window))
        first_widget = window.tab_widget.widget(0)
        window.create_new_chat()
        bar = window.tab_widget.tabBar()
        bar.moveTab(0, 1)
        moved_index = window.tab_widget.indexOf(first_widget)
        close_button = bar.tabButton(moved_index, QTabBar.ButtonPosition.RightSide)
        before = window.tab_widget.count()
        close_button.click()
        assert window.tab_widget.count() == before - 1
        assert window.tab_widget.indexOf(first_widget) == -1


class TestTabIndependence:
    def test_tabs_have_separate_chat_views(self, window):
        _dirty_chat(_active_session(window))
        window.create_new_chat()
        assert _tab_count(window) == 2
        views = {s.chat_view for s in window.open_tabs.values()}
        assert len(views) == 2

    def test_tabs_have_separate_chat_data(self, window):
        _dirty_chat(_active_session(window))
        window.create_new_chat()
        chats = {s.chat["id"] for s in window.open_tabs.values()}
        assert len(chats) == 2

    def test_switching_tabs_updates_active_id(self, window):
        first_id = window.active_chat_id
        _dirty_chat(_active_session(window))
        window.create_new_chat()
        second_id = window.active_chat_id
        assert second_id != first_id

        # Switch back to first tab
        for i in range(window.tab_widget.count()):
            if window.tab_widget.widget(i) is window.open_tabs[first_id].chat_view:
                window.tab_widget.setCurrentIndex(i)
                break
        assert window.active_chat_id == first_id


class TestSidebarInteraction:
    def test_clicking_open_chat_switches_tab(self, window):
        first_id = window.active_chat_id
        _dirty_chat(_active_session(window))
        window.create_new_chat()
        second_id = window.active_chat_id

        window._on_chat_selected(first_id)
        assert window.active_chat_id == first_id
        assert _tab_count(window) == 2

    def test_clicking_closed_chat_opens_tab(self, window):
        from pengy.core.chat_manager import create_chat, save_chat
        chat = create_chat()
        chat["title"] = "External Chat"
        chat["messages"] = [{"role": "user", "content": "hi"}]
        save_chat(chat)
        window.load_chat_list()

        # Dirty the empty New Chat so it doesn't get replaced
        _dirty_chat(_active_session(window))
        before = _tab_count(window)

        window._on_chat_selected(chat["id"])
        assert _tab_count(window) == before + 1
        assert window.active_chat_id == chat["id"]


class TestTabRestore:
    def test_open_tabs_persisted_to_config(self, window):
        _dirty_chat(_active_session(window))
        window.create_new_chat()
        saved = window.config.get("open_tabs", [])
        assert len(saved) == 2
        assert all(cid in window.open_tabs for cid in saved)

    def test_open_tabs_restored_on_startup(self, qapp, tmp_cfg, monkeypatch):
        from pengy.ui import main_window as mw_mod
        monkeypatch.setattr(mw_mod.LLMClient, "chat", lambda *a, **kw: (_ for _ in ()))
        monkeypatch.setattr(mw_mod.LLMClient, "__init__", lambda self, *a, **kw: None)

        w1 = MainWindow()
        qapp.processEvents()
        _dirty_chat(_active_session(w1))
        w1.create_new_chat()
        ids_before = list(w1.open_tabs.keys())
        w1.close()
        qapp.processEvents()

        w2 = MainWindow()
        qapp.processEvents()
        assert _tab_count(w2) == 2
        assert set(w2.open_tabs.keys()) == set(ids_before)

        # cleanup w2
        for cid in list(w2.open_tabs):
            from pengy.core.chat_manager import save_chat, delete_chat
            save_chat(w2.open_tabs[cid].chat)
        w2.open_tabs.clear()
        while w2.tab_widget.count() > 0:
            w2.tab_widget.removeTab(0)
        w2.close()
        qapp.processEvents()
        # Modal dialogs later in this suite must not run against Qt widgets
        # left behind by the two temporary windows in this restore test.
        w1.deleteLater()
        w2.deleteLater()
        qapp.processEvents()


class TestRuntimeScale:
    def test_saved_scale_waits_for_restart_but_theme_changes_live(self, window):
        startup_scale = window._runtime_ui_scale
        window.config["ui_scale"] = 200 if startup_scale != 200 else 75
        window.config["theme_mode"] = "dark"
        window.apply_theme()
        assert float(window._theme["ui_scale"]) == float(startup_scale)
        assert window._theme["mode"] == "dark"


class TestStopButton:
    def test_stop_clears_thinking_flag(self, window):
        session = _active_session(window)
        assert session is not None
        session.thinking = True

        window._stop_worker()

        assert not session.thinking

    def test_stop_button_hidden_initially(self, window):
        """Stop button is hidden when no worker is running."""
        assert not window._stop_btn.isVisible()


class TestQuickSettings:
    def test_updates_on_tab_switch(self, window):
        first_id = window.active_chat_id
        _dirty_chat(_active_session(window))
        window.create_new_chat()
        second_id = window.active_chat_id

        window.open_tabs[first_id].prompt_tokens = 100
        window.open_tabs[first_id].completion_tokens = 50
        window.open_tabs[second_id].prompt_tokens = 200
        window.open_tabs[second_id].completion_tokens = 100

        # Find the index of the first tab and switch to it
        for i in range(window.tab_widget.count()):
            if window.tab_widget.widget(i) is window.open_tabs[first_id].chat_view:
                window.tab_widget.setCurrentIndex(i)
                break

        assert "100" in window.chat_history.tokens_label.text()
        assert "50" in window.chat_history.tokens_label.text()


class TestModelDropdown:
    def test_model_field_is_editable_combo(self, window):
        from PySide6.QtWidgets import QComboBox

        combo = window.chat_history.model_combo
        assert isinstance(combo, QComboBox)
        assert combo.isEditable()
        assert combo.insertPolicy() == QComboBox.InsertPolicy.NoInsert

    def test_dropdown_populated_from_cache(self, window):
        """The cached model list pre-populates the dropdown (endpoint-scoped)."""
        from pengy.core.config import DEFAULTS
        from pengy.core.model_cache import save_model_cache

        save_model_cache(DEFAULTS["base_url"], ["llama3.2", "qwen3:8b"])
        window._refresh_model_combo()

        combo = window.chat_history.model_combo
        items = [combo.itemText(i) for i in range(combo.count())]
        assert items == ["llama3.2", "qwen3:8b"]
        # The configured model is empty by default (a local endpoint ships no
        # model of its own), so the first model this endpoint last offered is
        # pre-selected -- the sidebar must not show a blank while a send would
        # otherwise resolve to nothing.
        assert combo.currentText() == "llama3.2"

    def test_dropdown_ignores_cache_from_other_endpoint(self, window):
        """A cached list from a different base URL is not offered."""
        from pengy.core.model_cache import save_model_cache

        save_model_cache("http://127.0.0.1:8080/v1", ["llama-3"])
        window._refresh_model_combo()

        combo = window.chat_history.model_combo
        items = [combo.itemText(i) for i in range(combo.count())]
        # Nothing survives: that list belongs to another endpoint, and no model
        # is configured yet, so the Fetch hint is the honest state.
        assert items == []
        assert "Fetch" in window.chat_history.model_hint_label.text()

    def test_combo_commit_emits_model_changed(self, window):
        emitted = []
        window.chat_history.model_changed.connect(emitted.append)
        combo = window.chat_history.model_combo

        combo.setCurrentText("gpt-4o-mini")
        window.chat_history._on_model_commit()
        assert emitted == ["gpt-4o-mini"]

        # Committing the same value again must not re-emit
        window.chat_history._on_model_commit()
        assert emitted == ["gpt-4o-mini"]

    def test_hint_shown_when_no_cached_list(self, window):
        """Without a cache the dropdown shows a nudge toward Settings → Fetch."""
        hint = window.chat_history.model_hint_label
        assert "Fetch" in hint.text()
        assert not hint.isHidden()

    def test_hint_hidden_when_cache_populated(self, window):
        """An empty QLabel still claims a line of layout height, so once a
        model list exists the hint must be hidden outright -- not just
        text-cleared -- or it leaves a permanent gap above Tool Confirm."""
        from pengy.core.config import DEFAULTS
        from pengy.core.model_cache import save_model_cache

        save_model_cache(DEFAULTS["base_url"], ["llama3.2"])
        window._refresh_model_combo()
        hint = window.chat_history.model_hint_label
        assert hint.text() == ""
        assert hint.isHidden()

    def test_model_change_sets_active_tab_model_and_persists(self, window):
        from pengy.core.chat_manager import get_chat
        from pengy.core.config import DEFAULTS

        session = _active_session(window)
        assert session.chat.get("model") is None
        # No model is configured by default: a local endpoint ships none.
        assert window.config["model"] == DEFAULTS["model"] == ""

        window._on_model_changed("llama3.2")

        assert session.chat["model"] == "llama3.2"
        assert window.chat_history.model_combo.currentText() == "llama3.2"
        # Persisted to the chat file, not the global default
        assert get_chat(session.chat["id"])["model"] == "llama3.2"
        assert window.config["model"] == ""

    def test_model_change_is_per_tab(self, window):
        first = _active_session(window)
        _dirty_chat(first)
        window._on_model_changed("llama3.2")  # first tab's own model
        window.create_new_chat()
        second = _active_session(window)
        assert second is not first

        window._on_model_changed("deepseek-chat")
        assert first.chat["model"] == "llama3.2"
        assert second.chat["model"] == "deepseek-chat"

        # Switching tabs swaps the dropdown to that tab's model
        for i in range(window.tab_widget.count()):
            if window.tab_widget.widget(i) is first.chat_view:
                window.tab_widget.setCurrentIndex(i)
                break
        assert window.chat_history.model_combo.currentText() == "llama3.2"

        for i in range(window.tab_widget.count()):
            if window.tab_widget.widget(i) is second.chat_view:
                window.tab_widget.setCurrentIndex(i)
                break
        assert window.chat_history.model_combo.currentText() == "deepseek-chat"

    def test_model_change_ignores_blank_and_same(self, window):
        session = _active_session(window)
        window._on_model_changed("gpt-4o-mini")
        assert session.chat["model"] == "gpt-4o-mini"

        window._on_model_changed("   ")
        assert session.chat["model"] == "gpt-4o-mini"

        window._on_model_changed("gpt-4o-mini")
        assert session.chat["model"] == "gpt-4o-mini"


class TestCloseEvent:
    def test_close_cancels_running_workers(self, window, qapp):
        """closeEvent must cancel live workers so no QThread is destroyed mid-run."""
        from PySide6.QtGui import QCloseEvent

        class _FakeWorker:
            def __init__(self):
                self.cancelled = False

            def cancel(self):
                self.cancelled = True

        class _FakeThread:
            def isRunning(self):
                return False  # nothing to actually wait on

            def quit(self):
                pass

            def wait(self, ms):
                return True

        session = _active_session(window)
        worker = _FakeWorker()
        session.worker = worker
        session.worker_thread = _FakeThread()

        # Also stage an abandoned worker to prove it is cancelled too.
        abandoned = _FakeWorker()
        window._abandoned_workers.append((_FakeThread(), abandoned))

        window.closeEvent(QCloseEvent())

        assert worker.cancelled
        assert abandoned.cancelled
        session.worker = None
        session.worker_thread = None
        window._abandoned_workers.clear()

class TestQuestionDialog:
    @staticmethod
    def _waiting_worker(window):
        from pengy.ui.chat_worker import ChatWorker
        worker = ChatWorker(object(), messages=[])
        worker._question_pending = True
        worker.generator = object()
        session = _active_session(window)
        session.worker = worker
        window._worker_to_chat[id(worker)] = window.active_chat_id
        return session, worker

    @staticmethod
    def _question():
        return {"tool_call_id": "question-1", "questions": [{
            "header": "Pick", "question": "Which?",
            "options": [{"label": "A", "description": "first"}],
        }]}

    def test_finish_dismisses_question_without_reply(self, window, monkeypatch):
        from PySide6.QtCore import QTimer
        from pengy.ui.main_window import QuestionDialog
        session, worker = self._waiting_worker(window)
        monkeypatch.setattr(window, "sender", lambda: worker)

        def finish_while_open():
            dialog = window.findChild(QuestionDialog)
            assert dialog and dialog.isVisible()
            window._on_worker_finished()
            assert not dialog.isVisible()

        QTimer.singleShot(0, finish_while_open)
        window._show_question_dialog(window.active_chat_id, worker, self._question())
        assert session.worker is None
        assert not worker._question_event.is_set()
        assert window._active_question_dialog is None
        assert not window._question_dialog_open

    def test_abandon_dismisses_question_without_reply(self, window):
        from PySide6.QtCore import QThread, QTimer
        from pengy.ui.main_window import QuestionDialog
        session, worker = self._waiting_worker(window)
        session.worker_thread = QThread()
        worker.response.connect(window._on_worker_response)
        worker.error.connect(window._on_worker_error)
        worker.finished.connect(window._on_worker_finished)
        worker.sudo_password_requested.connect(window._on_sudo_password_requested)
        worker.question_requested.connect(window._on_worker_question)

        def abandon_while_open():
            dialog = window.findChild(QuestionDialog)
            assert dialog and dialog.isVisible()
            window._abandon_worker_for(session)
            assert not dialog.isVisible()

        QTimer.singleShot(0, abandon_while_open)
        window._show_question_dialog(window.active_chat_id, worker, self._question())
        assert session.worker is None
        assert worker._cancelled.is_set()
        assert window._active_question_dialog is None
        assert not window._question_dialog_open

    def test_queued_question_is_not_given_to_replacement_worker(self, window):
        session, old_worker = self._waiting_worker(window)
        window._question_dialog_open = True
        window._sender_chat_id = lambda: window.active_chat_id
        window._on_worker_question(self._question())
        assert window._pending_questions[0][1] is old_worker
        from pengy.ui.chat_worker import ChatWorker
        replacement = ChatWorker(object(), messages=[])
        replacement._question_pending = True
        replacement.generator = object()
        session.worker = replacement
        window._question_dialog_open = False
        window._show_question_dialog(window.active_chat_id, old_worker, self._question())
        assert not replacement._question_event.is_set()
        assert window._active_question_dialog is None

    def test_dialog_creation(self, window, qapp):
        """QuestionDialog can be created and shows questions."""
        from pengy.ui.main_window import QuestionDialog
        questions = [
            {
                "header": "Auth",
                "question": "Which auth method?",
                "options": [
                    {"label": "JWT", "description": "Stateless tokens"},
                    {"label": "Session", "description": "Cookie-based"},
                ],
            },
        ]
        dlg = QuestionDialog("Test Tab", questions, window._theme, window)
        assert dlg.answers == []
        assert dlg._button_groups
        assert len(dlg._button_groups) == 1

    def test_dialog_multi_question(self, window, qapp):
        """QuestionDialog with multiple questions creates multiple button groups."""
        from pengy.ui.main_window import QuestionDialog
        questions = [
            {"header": "Q1", "question": "First?", "options": [{"label": "A", "description": "a"}]},
            {"header": "Q2", "question": "Second?", "options": [{"label": "B", "description": "b"}]},
        ]
        dlg = QuestionDialog("Test", questions, window._theme, window)
        assert len(dlg._button_groups) == 2

    def test_dialog_first_option_checked_by_default(self, window, qapp):
        """First radio button in each group should be checked by default."""
        from pengy.ui.main_window import QuestionDialog
        questions = [
            {"header": "Q", "question": "?", "options": [
                {"label": "First", "description": "f"},
                {"label": "Second", "description": "s"},
            ]},
        ]
        dlg = QuestionDialog("Test", questions, window._theme, window)
        # First option auto-checked
        assert dlg._button_groups[0].checkedButton() is not None
        assert "First" in dlg._button_groups[0].checkedButton().text()

    def test_dialog_has_other_free_text_option(self, window, qapp):
        """Web parity: every question has an Other radio + typed-answer field."""
        from pengy.ui.main_window import QuestionDialog
        questions = [
            {"header": "Q", "question": "?", "options": [
                {"label": "First", "description": "f"},
            ]},
        ]
        dlg = QuestionDialog("Test", questions, window._theme, window)
        other = dlg._other_buttons[0]
        other_input = dlg._other_inputs[0]
        assert other.text() == "Other"
        assert not other.isChecked()
        assert other_input.placeholderText()

        other_input.setText("  custom answer  ")
        assert other.isChecked()
        dlg._on_submit()
        assert dlg.answers == ["custom answer"]

    def test_dialog_other_checked_when_no_options(self, window, qapp):
        from pengy.ui.main_window import QuestionDialog
        questions = [{"header": "Q", "question": "?", "options": []}]
        dlg = QuestionDialog("Test", questions, window._theme, window)
        assert dlg._other_buttons[0].isChecked()
        dlg._on_submit()
        assert dlg.answers == [""]

    def test_dialog_option_answer_still_label_only(self, window, qapp):
        from pengy.ui.main_window import QuestionDialog
        questions = [
            {"header": "Q", "question": "?", "options": [
                {"label": "First", "description": "f"},
            ]},
        ]
        dlg = QuestionDialog("Test", questions, window._theme, window)
        dlg._on_submit()
        assert dlg.answers == ["First"]

    def test_blank_other_submits_cancel(self, window, qapp):
        """An empty Other with nothing typed is not an answer (web parity)."""
        from PySide6.QtCore import QTimer
        from pengy.ui.main_window import QuestionDialog
        session, worker = self._waiting_worker(window)
        question = {"tool_call_id": "question-1", "questions": [
            {"header": "Q", "question": "?", "options": []},
        ]}

        def submit_blank():
            dialog = window.findChild(QuestionDialog)
            assert dialog and dialog.isVisible()
            dialog._on_submit()

        QTimer.singleShot(0, submit_blank)
        window._show_question_dialog(window.active_chat_id, worker, question)
        assert worker._pending_question_response is None
        assert worker._question_event.is_set()

    def test_question_queuing_state(self, window):
        """MainWindow has question queuing state initialized."""
        assert hasattr(window, '_pending_questions')
        assert hasattr(window, '_question_dialog_open')
        assert window._pending_questions == []
        assert window._question_dialog_open is False



class TestEffortAndResponseRate:
    def test_null_effort_follows_global(self, window):
        session = _active_session(window)
        session.chat["reasoning_effort"] = None
        window._update_quick_settings_for(session)
        assert window.chat_history.effort_combo.currentData() == "global"

    def test_effort_and_rate_are_per_tab_and_persist(self, window):
        from pengy.core.chat_manager import get_chat
        first = _active_session(window)
        window._on_effort_changed("high")
        assert get_chat(first.chat["id"])["reasoning_effort"] == "high"
        window._handle_final_response(first, {
            "content": "done", "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "tokens_per_second": 42.5,
        })
        assert get_chat(first.chat["id"])["last_response_tokens_per_second"] == 42.5
        window.create_new_chat()
        second = _active_session(window)
        assert window.chat_history.effort_combo.currentData() == "global"
        assert window.chat_history.tokens_label.text() == "Tokens: —"
        assert window.chat_history.rate_label.text() == "Last: — tok/s"
        window._on_effort_changed("")
        assert get_chat(second.chat["id"])["reasoning_effort"] == ""
        assert first.chat["reasoning_effort"] == "high"
        for i in range(window.tab_widget.count()):
            if window.tab_widget.widget(i) is first.chat_view:
                window.tab_widget.setCurrentIndex(i)
                break
        assert window.chat_history.effort_combo.currentData() == "high"
        assert "42.5" in window.chat_history.rate_label.text()
        window._on_effort_changed("global")
        assert "reasoning_effort" not in get_chat(first.chat["id"])
        window._handle_final_response(first, {"content": "", "usage": {}})
        assert "last_response_tokens_per_second" not in get_chat(first.chat["id"])
        assert window.chat_history.rate_label.text() == "Last: — tok/s"


def test_retry_launch_restores_status_without_touching_other_tabs(window, monkeypatch):
    session = _active_session(window)
    session.thinking = True
    session.tool_running = False
    cid = window.active_chat_id
    monkeypatch.setattr(window, "_sender_chat_id", lambda: cid)
    window._on_worker_response({"type": "retrying", "reason": "timeout",
                               "delay_secs": 0.9, "attempt": 1, "max_attempts": 3})
    assert "retrying in 0.9s" in window.chat_history.status_text.text()
    window._on_worker_response({"type": "request_started", "stage": "turn", "attempt": 1})
    assert window.chat_history.status_text.text() == "Thinking…"
    window.create_new_chat()
    text = window.chat_history.status_text.text()
    window._on_worker_response({"type": "request_started", "stage": "summary", "attempt": 1})
    assert window.chat_history.status_text.text() == text


def test_gui_worker_forwards_synchronous_summary_launches(qapp):
    from pengy.ui.chat_worker import ChatWorker
    class Fake:
        def chat(self, messages, *args, **kwargs):
            kwargs["event_sink"]({"type": "request_started", "stage": "summary", "attempt": 1})
            yield {"type": "request_started", "stage": "turn", "attempt": 1}
            yield {"type": "final_response", "content": "done", "usage": {}}
    worker = ChatWorker(Fake(), messages=[])
    events, errors = [], []
    worker.response.connect(events.append)
    worker.error.connect(errors.append)
    worker.run()
    assert not errors
    assert [e["type"] for e in events] == ["request_started", "request_started", "final_response"]
