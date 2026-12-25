"""GUI-side streaming tests (offscreen Qt).

Pins the three properties the QT flashback was about:
- live deltas collect into ONE bubble rendered as plain text, never markdown
  re-parsed per delta (half-written ``**bold`` stays literal until the final
  message replaces the bubble in a single markdown render);
- deltas are buffered and painted on the flush timer, not once per event;
- a mid-reply reset discards the live bubble and leaves a notice card, while a
  failed/stopped turn keeps a partial bubble marked as not-an-answer and
  persists nothing.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6", reason="GUI streaming tests need the GUI extra")


@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


class TestChatViewStreaming:
    def test_live_bubble_is_plain_text_until_final(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.stream_append("**not bold yet")
        assert len(view._messages) == 1
        assert view._messages[0]["streaming"] is True
        html = view._build_html()
        assert "<strong>" not in html
        assert "**not bold yet" in html

        # The finished message replaces the bubble and IS markdown.
        view.stream_discard(render=False)
        view.append_message("assistant", "**bold now**")
        assert not any(m.get("streaming") for m in view._messages)
        assert len(view._messages) == 1
        assert "<strong>bold now</strong>" in view._build_html()
        view.deleteLater()

    def test_deltas_extend_one_bubble(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.stream_append("Hel")
        view.stream_append("lo ")
        view.stream_append("world")
        assert len(view._messages) == 1
        assert view._messages[0]["content"] == "Hello world"
        view.deleteLater()

    def test_cached_history_not_re_rendered_per_delta(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.append_message("assistant", "earlier **markdown**")
        view._build_html()                      # fills the cache
        cached_before = view._html_cache[0]
        view.stream_append("live")
        view._build_html()
        assert view._html_cache[0] is cached_before   # untouched message stayed cached
        view.deleteLater()

    def test_mark_incomplete_keeps_partial_labelled(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.stream_append("partial answer")
        assert view.stream_mark_incomplete("Incomplete — not saved.") is True
        html = view._build_html()
        assert "partial answer" in html
        assert "Incomplete — not saved." in html
        # Finished history for the view: a new stream starts a fresh bubble.
        view.stream_append("next turn")
        assert len(view._messages) == 2
        assert view._messages[1]["content"] == "next turn"
        assert not view._messages[1].get("incomplete")
        view.deleteLater()

    def test_settled_blocks_are_formatted_while_tail_stays_plain(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.stream_append("Intro with **bold** done.\n\nNext **half")
        html = view._build_html()
        assert "<strong>bold</strong>" in html
        assert "<strong>half" not in html          # open emphasis stays literal
        assert "**half" in html
        # Once the block settles it is promoted to markdown.
        view.stream_append(" bold** settled.\n\n")
        assert "<strong>half bold</strong>" in view._build_html()
        view.deleteLater()

    def test_open_code_fence_is_plain_until_it_closes(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.stream_append("```python\nprint(1)\n")
        assert "<pre>" not in view._build_html()    # still inside the fence
        view.stream_append("```\n")
        html = view._build_html()
        assert "codehilite" in html
        view.deleteLater()

    def test_blank_line_inside_fence_does_not_settle(self, qapp):
        from pengy.ui.chat_view import ChatView, _stream_markdown_prefix

        text = "para\n\n```\na\n\nb"
        assert _stream_markdown_prefix(text) == len("para\n\n")
        view = ChatView()
        view.stream_append(text)
        html = view._build_html()
        assert "<p>para</p>" in html
        assert "<pre>" not in html
        view.deleteLater()

    def test_heading_settles_on_its_own_line(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.stream_append("# Title\nstill typing **half")
        html = view._build_html()
        assert "<h1>Title</h1>" in html
        assert "still typing" in html
        assert "<strong>" not in html
        view.deleteLater()

    def test_live_reasoning_expands_while_thinking_and_collapses_with_the_answer(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.stream_append_reasoning("Let me think: 2+2")
        html = view._build_html()
        assert "Let me think: 2+2" in html
        assert "&#9660;" in html                     # expanded while thinking
        view.stream_append("The answer is 4.")
        html = view._build_html()
        assert "&#9654;" in html                     # auto-collapsed, answer started
        assert "The answer is 4." in html
        view.deleteLater()

    def test_manual_reasoning_toggle_overrides_the_auto_collapse(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.stream_append_reasoning("thinking...")
        view.stream_append("answer text")
        assert "&#9654;" in view._build_html()       # auto-collapsed
        view._toggle_reasoning(0)                    # user opens it again
        assert "&#9660;" in view._build_html()
        view.stream_append(" more.")
        assert "&#9660;" in view._build_html()       # stays open for the turn
        view.deleteLater()

    def test_discard_without_bubble_is_a_noop(self, qapp):
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        assert view.stream_discard() is False
        assert view.stream_mark_incomplete("x") is False
        view.deleteLater()

    def test_reasoning_only_message_keeps_its_card(self, qapp):
        """A tool-call round writes no narration: its reasoning card is the
        whole of the message and must not vanish when the live bubble is
        replaced by the persisted message."""
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.append_message("assistant", "", reasoning_content="THOUGHT-ONLY-HEAD\nsecond line")
        html = view._build_html()
        assert "Reasoning" in html
        assert "THOUGHT-ONLY-HEAD" in html
        # Neither content nor reasoning is still a blank message.
        blank = ChatView()
        blank.append_message("assistant", "")
        assert "role-assistant" not in blank._build_html().split("<body>", 1)[1]
        view.deleteLater()
        blank.deleteLater()

    def test_stream_flush_lands_on_the_true_end(self, qapp):
        """setHtml leaves the scrollbar on a guessed range; a flush must settle
        on the laid-out end of the document, not on the guessed maximum."""
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.resize(500, 400)
        view.show()
        for i in range(60):
            view.append_message("assistant", f"line {i} " * 20, render=False)
        view.render_now()
        qapp.processEvents()
        bar = view.verticalScrollBar()

        def true_end():
            height = int(view.document().documentLayout().documentSize().height())
            return max(0, height - view.viewport().height())

        assert bar.value() == true_end()
        for i in range(8):
            view.stream_append_reasoning(f"thinking chunk {i} with some words\n")
            assert bar.value() == true_end()
            for _ in range(3):
                qapp.processEvents()
            assert bar.value() == true_end()
        view.deleteLater()

    def test_previous_turn_committed_html_does_not_leak_into_next_stream(self, qapp):
        """A settled markdown block from turn 1 must never bleed under turn 2's
        thinking card or initial streaming paragraph."""
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.append_message("user", "first prompt", render=False)
        view.stream_append("PREVIOUS-TURN-PARAGRAPH\n\nstill typing", render=False)
        assert "PREVIOUS-TURN-PARAGRAPH" in view._build_html()
        view.stream_discard(render=False)
        view.append_message("assistant", "FINAL-TURN-1-REPLY", render=False)

        view.append_message("user", "second prompt", render=False)
        view.stream_append_reasoning("thinking about turn 2", render=False)
        html_thinking = view._build_html()
        assert "thinking about turn 2" in html_thinking
        assert "PREVIOUS-TURN-PARAGRAPH" not in html_thinking

        view.stream_append("fresh turn 2 tail", render=False)
        html_tail = view._build_html()
        assert "fresh turn 2 tail" in html_tail
        assert "PREVIOUS-TURN-PARAGRAPH" not in html_tail
        view.deleteLater()

    def test_slider_move_during_thumb_drag_keeps_deferring_renders(self, qapp):
        from PySide6.QtWidgets import QAbstractSlider
        from pengy.ui.chat_view import ChatView

        view = ChatView()
        view.resize(400, 600)
        view.show()
        for i in range(60):
            view.append_message("assistant", f"line {i} " * 20, render=False)
        view.render_now()
        for _ in range(4):
            qapp.processEvents()

        bar = view.verticalScrollBar()
        bar.sliderPressed.emit()
        bar.triggerAction(QAbstractSlider.SliderAction.SliderMove)
        bar.sliderMoved.emit(bar.maximum() // 2)
        view.stream_append("streaming while dragging")
        assert view._render_pending is True
        bar.sliderReleased.emit()
        for _ in range(4):
            qapp.processEvents()
        assert view._render_pending is False
        view.deleteLater()


class TestStreamSetting:
    def test_stream_setting_defaults_on_and_round_trips_through_the_dialog(self, qapp):
        from pengy.core.config import DEFAULTS
        from pengy.ui.settings_dialog import SettingsDialog

        assert DEFAULTS["stream"] is True
        dialog = SettingsDialog({**DEFAULTS})
        assert dialog.stream_checkbox.isChecked()
        assert dialog.get_config()["stream"] is True

        # A display preference: it lives on the UI tab, not under LLM.
        from PySide6.QtWidgets import QTabWidget
        tabs = dialog.findChild(QTabWidget)
        assert tabs.widget(0).isAncestorOf(dialog.stream_checkbox)
        assert not tabs.widget(1).isAncestorOf(dialog.stream_checkbox)

        dialog.stream_checkbox.setChecked(False)
        assert dialog.get_config()["stream"] is False
        reopened = SettingsDialog({**DEFAULTS, "stream": False})
        assert not reopened.stream_checkbox.isChecked()


class TestMainWindowStreamEvents:
    def _session(self):
        from pengy.core.chat_manager import create_chat, save_chat
        from pengy.ui.chat_view import ChatView

        chat = create_chat()
        save_chat(chat)
        return SimpleNamespace(
            chat=chat, chat_view=ChatView(),
            prompt_tokens=0, completion_tokens=0,
            stream_pending="", stream_reasoning_pending="", stream_flush_scheduled=False,
        )

    def _harness(self, session):
        from pengy.ui.main_window import MainWindow

        class _History:
            def update_token_usage(self, prompt, completion):
                pass

            def update_response_rate(self, rate):
                pass

        class _Harness:
            active_chat_id = "c1"
            _on_stream_delta = MainWindow._on_stream_delta
            _flush_stream = MainWindow._flush_stream
            _on_stream_reset = MainWindow._on_stream_reset
            _handle_final_response = MainWindow._handle_final_response
            _update_live_tokens = MainWindow._update_live_tokens

            def _sender_chat_id(self):
                return "c1"

            def _tab_for_chat(self, cid):
                return self.open_tabs.get(cid)

        h = _Harness()
        h.open_tabs = {"c1": session}
        h.chat_history = _History()
        return h

    def test_deltas_buffered_then_painted_on_timer(self, qapp):
        from PySide6.QtTest import QTest

        session = self._session()
        h = self._harness(session)
        h._on_stream_delta(session, {"type": "delta", "text": "Hello "})
        h._on_stream_delta(session, {"type": "delta", "text": "world"})
        # Buffered: the timer has not fired, nothing painted yet.
        assert session.stream_pending == "Hello world"
        assert session.chat_view._messages == []
        QTest.qWait(250)
        assert [m["content"] for m in session.chat_view._messages] == ["Hello world"]
        assert session.stream_pending == ""
        session.chat_view.deleteLater()

    def test_final_response_replaces_live_bubble_once(self, qapp):
        from PySide6.QtTest import QTest

        session = self._session()
        h = self._harness(session)
        h._on_stream_delta(session, {"type": "delta", "text": "Hello **wo"})
        QTest.qWait(200)
        h._handle_final_response(session, {
            "content": "Hello **world**",
            "message": {"role": "assistant", "content": "Hello **world**"},
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        })
        msgs = session.chat_view._messages
        assert len(msgs) == 1
        assert not msgs[0].get("streaming")
        assert "<strong>world</strong>" in session.chat_view._build_html()
        # Persisted exactly once, as the final content.
        assert session.chat["messages"][-1]["content"] == "Hello **world**"
        session.chat_view.deleteLater()

    def test_reasoning_delta_flushes_into_the_same_bubble(self, qapp):
        from PySide6.QtTest import QTest

        session = self._session()
        h = self._harness(session)
        h._on_stream_delta(session, {"type": "reasoning_delta", "text": "think "})
        h._on_stream_delta(session, {"type": "delta", "text": "hi"})
        QTest.qWait(250)
        msgs = session.chat_view._messages
        assert len(msgs) == 1
        assert msgs[0]["reasoning_content"] == "think "
        assert msgs[0]["content"] == "hi"
        session.chat_view.deleteLater()

    def test_stream_reset_discards_bubble_and_shows_notice(self, qapp):
        from PySide6.QtTest import QTest

        session = self._session()
        h = self._harness(session)
        h._on_stream_delta(session, {"type": "delta", "text": "partial text " * 10})
        QTest.qWait(200)
        assert session.chat_view._messages[0]["streaming"] is True

        h._on_stream_reset(session, {"type": "stream_reset", "reason": "interrupted",
                                     "message": "Connection dropped mid-reply — retrying once."})
        roles = [m["role"] for m in session.chat_view._messages]
        assert roles == ["notice"]
        assert "retrying once" in session.chat_view._messages[0]["content"]
        assert session.stream_pending == ""
        # Nothing partial reached the chat record.
        assert session.chat["messages"] == []
        session.chat_view.deleteLater()
