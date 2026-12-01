"""Tests for the drawn sidebar status dot (flat circle / gel bead).

Mirrors PengyR/PengyCPP's pengy_chathistory_test status-dot assertions: ink at
the expected logical size per style, empty for the blink-off state, and unknown
style values normalize to the flat circle rather than crashing.
"""
from __future__ import annotations

import os

import pytest

# Must be set before PySide6 creates a QApplication.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 not installed")

from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _widget():
    from pengy.ui.chat_history import ChatHistoryWidget
    return ChatHistoryWidget()


def _ink_pixels(pixmap):
    img = pixmap.toImage()
    return sum(
        1
        for y in range(img.height())
        for x in range(img.width())
        if img.pixelColor(x, y).alpha() > 8
    )


class TestStatusDot:
    def test_flat_circle_renders_at_expected_size(self, qapp):
        w = _widget()
        w.set_status_dot_style("circle")
        w.set_tool_running(True)
        pm = w.status_dot.pixmap()
        assert not pm.isNull()
        size = pm.deviceIndependentSize()
        assert int(size.width()) == 13 and int(size.height()) == 13
        assert _ink_pixels(pm) > 90
        assert w._status_dot_style == "circle"

    def test_gel_bead_renders_at_expected_size(self, qapp):
        w = _widget()
        w.set_status_dot_style("gel")
        w.set_tool_running(True)
        pm = w.status_dot.pixmap()
        assert not pm.isNull()
        size = pm.deviceIndependentSize()
        assert int(size.width()) == 13 and int(size.height()) == 13
        assert _ink_pixels(pm) > 90
        assert w._status_dot_style == "gel"

    def test_unknown_style_normalizes_to_circle(self, qapp):
        w = _widget()
        w.set_status_dot_style("whatever")
        assert w._status_dot_style == "circle"

    def test_blink_off_paints_nothing_and_back(self, qapp):
        w = _widget()
        w.set_status_dot_style("circle")
        w.set_thinking(True)
        w._blink_timer.stop()
        w._blink_dot()  # off
        assert _ink_pixels(w.status_dot.pixmap()) == 0
        w._blink_dot()  # on
        assert _ink_pixels(w.status_dot.pixmap()) > 0
