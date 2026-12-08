"""A UTF-8 BOM in settings.json must not cost a user their configuration.

Found on the Windows VM (2026-12-08): PowerShell 5.1's `Set-Content -Encoding utf8`
always writes a BOM, and `_safe_json_load` opened with `encoding="utf-8"`, so
`json.load` raised `Unexpected UTF-8 BOM`, the file was renamed to
`settings.json.corrupt-<ts>`, and the app came up on defaults (no model, default
endpoint) with no explanation. PengyCPP's Qt parser accepted the same file; PengyR
had the identical bug and is fixed alongside this one, so all three editions now
read the same settings file. The surface is small (nobody hand-edits config often)
but the failure is silent and looks like a different bug entirely.
"""
from __future__ import annotations

from pengy.core import config as cfgmod


def _write_settings(tmp_path, text: str):
    path = tmp_path / "settings.json"
    path.write_text(text, encoding="utf-8")
    return path


def test_bom_prefixed_settings_are_read_not_quarantined(tmp_path, monkeypatch):
    monkeypatch.setattr("pengy.core.config._config_dir_override", str(tmp_path))
    path = _write_settings(
        tmp_path,
        '\ufeff{"model": "from-bom", "timestamps_in_provider_view": "tools+user"}',
    )

    cfg = cfgmod.load_config()

    assert cfg["model"] == "from-bom"
    assert cfg["timestamps_in_provider_view"] == "tools+user"
    assert path.exists(), "the settings file must not be moved aside"
    assert not list(tmp_path.glob("settings.json.corrupt-*"))


def test_bom_does_not_disable_the_corruption_path(tmp_path, monkeypatch):
    """Negative control: genuinely broken JSON is still quarantined and replaced."""
    monkeypatch.setattr("pengy.core.config._config_dir_override", str(tmp_path))
    path = _write_settings(tmp_path, '\ufeff{"model": "half-a-file"')

    cfg = cfgmod.load_config()

    backups = list(tmp_path.glob("settings.json.corrupt-*"))
    assert backups, "a corrupt file must still be preserved for recovery"
    assert cfg["model"] == cfgmod.DEFAULTS["model"], "load_config falls back to defaults"
    assert path.exists(), "defaults are written back so the file stays editable"
