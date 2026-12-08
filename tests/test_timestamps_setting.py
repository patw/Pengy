"""Settings → LLM exposes the provider-view timestamps setting.

The setting shipped in v1.17.0 with three values but no control anywhere in the
UI, so `tools+user` and `off` were only reachable by hand-editing settings.json
— reported by the operator after testing the macOS build. These tests pin the
control, its round-trip, and that the default resolves to "tools" rather than
silently to "off".
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 not installed")

from PySide6.QtWidgets import QApplication

from pengy.core.config import DEFAULTS
from pengy.ui.settings_dialog import SettingsDialog


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    app.processEvents()


def _values(combo):
    return [combo.itemData(i) for i in range(combo.count())]


def test_the_control_offers_all_three_documented_values(qapp):
    dialog = SettingsDialog({**DEFAULTS})
    combo = dialog.timestamps_combo
    assert _values(combo) == ["off", "tools", "tools+user"]


def test_the_default_resolves_to_tools_not_off(qapp):
    # An unset key must select "tools" — the shipped default — not fall through
    # to whatever item happens to be first ("off").
    dialog = SettingsDialog({**DEFAULTS})
    assert dialog.timestamps_combo.currentData() == "tools"


def test_a_saved_value_preselects_and_round_trips(qapp):
    dialog = SettingsDialog({**DEFAULTS, "timestamps_in_provider_view": "tools+user"})
    assert dialog.timestamps_combo.currentData() == "tools+user"
    saved = dialog.get_config()
    assert saved["timestamps_in_provider_view"] == "tools+user"

    reopened = SettingsDialog(saved)
    assert reopened.timestamps_combo.currentData() == "tools+user"

    # And the off state, so the control is not one-way.
    reopened.timestamps_combo.setCurrentIndex(_values(reopened.timestamps_combo).index("off"))
    assert reopened.get_config()["timestamps_in_provider_view"] == "off"


def test_an_unknown_saved_value_does_not_crash_or_store_junk(qapp):
    # A settings file from a future version (or a typo) must not leave the combo
    # on a value it cannot represent; it falls back to the default item.
    dialog = SettingsDialog({**DEFAULTS, "timestamps_in_provider_view": "sometimes"})
    assert dialog.timestamps_combo.currentData() == "tools"
