"""CLI live streaming: deltas paint into a rich Live region, pretty TTY only.

The Live class is replaced with a recorder, so these pin the renderable the
CLI builds (settled markdown blocks + plain tail + live thinking) and the
round-boundary transitions without needing a real terminal.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest


@pytest.fixture
def tmp_cfg():
    """Isolated config dir, mirroring test_cli.py."""
    from pengy.core.config import set_config_dir, get_config_dir

    with tempfile.TemporaryDirectory(prefix="pengy-streamtest-") as cfg_dir:
        set_config_dir(cfg_dir)
        assert get_config_dir() != Path.home() / ".config" / "pengy"
        yield Path(cfg_dir)
    set_config_dir(None)


class _FakeLive:
    created = []

    def __init__(self, renderable, console=None, **kwargs):
        self.initial = renderable
        self.renderable = renderable
        self.updates = []
        self.started = False
        self.stopped = False
        _FakeLive.created.append(self)

    def start(self):
        self.started = True

    def update(self, renderable=None):
        self.updates.append(renderable)
        self.renderable = renderable

    def stop(self):
        self.stopped = True


@pytest.fixture
def cli(tmp_cfg, monkeypatch):
    from pengy.cli import main as cli_main
    from pengy.cli.main import PengyCLI

    _FakeLive.created = []
    monkeypatch.setattr(cli_main, "Live", _FakeLive)
    c = PengyCLI(no_save=True)
    c._progress_allowed = lambda: True
    return c


def _drive(cli, events):
    def fake_chat(messages, **kwargs):
        assert kwargs.get("stream") is True
        for event in events:
            yield event

    cli.llm_client.chat = fake_chat
    cli._drive_generator([{"role": "user", "content": "hi"}], {"id": "d", "messages": []})


def test_stream_only_in_pretty_tty(cli):
    assert cli._stream_enabled() is True
    for mode in ("json", "raw", "silent"):
        cli._output_mode = mode
        assert cli._stream_enabled() is False
    cli._output_mode = "pretty"
    cli._progress_allowed = lambda: False
    assert cli._stream_enabled() is False
    cli._progress_allowed = lambda: True
    cli.config["stream"] = False
    assert cli._stream_enabled() is False


def test_renderable_formats_settled_blocks_and_keeps_tail_plain(cli):
    from rich.console import Group
    from rich.markdown import Markdown
    from rich.text import Text

    cli._stream_add("let me think", reasoning=True)
    r = cli._stream_renderable()
    assert isinstance(r, Group)
    assert any(isinstance(p, Text) and "let me think" in p.plain for p in r.renderables)

    cli._stream_add("First **para**.\n\nNext **half")
    r = cli._stream_renderable()
    md = [p for p in r.renderables if isinstance(p, Markdown)]
    tail = [p for p in r.renderables if isinstance(p, Text)]
    assert len(md) == 1 and md[0].markup == "First **para**.\n\n"
    assert tail[-1].plain == "Next **half"
    # Reasoning is hidden once answer text exists.
    assert all("let me think" not in p.plain for p in r.renderables if isinstance(p, Text))


def test_streamed_turn_paints_then_stops_with_final_panel(cli):
    from rich.markdown import Markdown
    from rich.panel import Panel

    _drive(cli, [
        {"type": "reasoning_delta", "text": "hmm "},
        {"type": "delta", "text": "Hello **world"},
        {"type": "delta", "text": "**.\n\n"},
        {"type": "final_response", "content": "Hello **world**.\n\n",
         "message": {"role": "assistant", "content": "Hello **world**.\n\n"},
         "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}},
    ])
    assert len(_FakeLive.created) == 1
    live = _FakeLive.created[0]
    assert live.started and live.stopped
    assert live.updates, "deltas should have painted"
    final = live.updates[-1]
    assert isinstance(final, Panel)
    assert isinstance(final.renderable, Markdown)
    assert final.renderable.markup == "Hello **world**.\n\n"
    # The skip flag was consumed by _render_final; the next turn prints normally.
    assert cli._stream_rendered_final is False


def test_stream_reset_discards_the_partial_and_a_new_region_starts(cli):
    from rich.text import Text

    _drive(cli, [
        {"type": "delta", "text": "partial words"},
        {"type": "stream_reset", "reason": "interrupted",
         "message": "dropped — retrying once."},
        {"type": "delta", "text": "fresh start"},
        {"type": "final_response", "content": "fresh start",
         "message": {"role": "assistant", "content": "fresh start"}, "usage": {}},
    ])
    assert len(_FakeLive.created) == 2
    first, second = _FakeLive.created
    assert first.stopped
    notice = first.updates[-1]
    assert isinstance(notice, Text) and "dropped" in notice.plain
    assert second.started and second.stopped
    assert second.initial is not None


def test_tool_preamble_is_not_printed_twice(cli):
    from rich.markdown import Markdown
    from rich.panel import Panel

    printed = []
    cli._render_assistant_preamble = lambda message: printed.append(message)
    _drive(cli, [
        {"type": "delta", "text": "Let me check that file."},
        {"type": "assistant_tool_calls", "message": {
            "role": "assistant", "content": "Let me check that file.",
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path": "/x"}'}}]}},
    ])
    assert printed == []                     # the live region already showed it
    live = _FakeLive.created[0]
    final = live.updates[-1]
    assert isinstance(final, Panel)
    assert isinstance(final.renderable, Markdown)
    assert final.renderable.markup == "Let me check that file."
