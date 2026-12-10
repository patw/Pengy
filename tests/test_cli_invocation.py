"""The pengy-cli invocation contract: where the prompt comes from, and which
conversation the run is allowed to touch.

P1 and P2 of ``~/Personal/Research/pengy/reference/2026-12-08-pengy-cli-fixes.md`` (both decided by the
operator 2026-12-08): a **piped prompt is one ephemeral single-shot turn**, and
``--no-save`` finally means "load nothing, save nothing", with ``-n/--new`` and
``-c/--continue`` naming a state explicitly.

These drive ``main()`` the way a shell does -- argv, a real stdin, real files --
because the defect they pin down lived in the dispatch, not in a function.  The
model is stubbed out, so no inference runs and no credentials are needed.

Run with:  python -m pytest tests/test_cli_invocation.py -v
"""
from __future__ import annotations

import os
import sys

import pytest

from pengy.cli import main as cli_main
from pengy.core import chat_manager
from pengy.core.llm_client import LLMClient


# ────────────────────────────────────────────────────────────────────
# Fixtures and helpers
# ────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def isolated_cfg(tmp_path, monkeypatch):
    """A private config dir per test, and no process-wide signal handlers."""
    monkeypatch.setenv("PENGY_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cli_main, "_install_signal_handlers", lambda: None)
    return tmp_path


@pytest.fixture
def model(monkeypatch):
    """Stand in for LLMClient.chat; records one entry per API round-trip."""
    calls: list[list[dict]] = []

    def fake_chat(self, messages, **kwargs):
        calls.append([dict(m) for m in messages])
        text = "ok"
        yield {
            "type": "final_response",
            "content": text,
            "message": {"role": "assistant", "content": text},
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    monkeypatch.setattr(LLMClient, "chat", fake_chat)
    return calls


@pytest.fixture
def pipe(tmp_path):
    """A prompt on stdin, as a redirected file (the shell's ``< prompt.txt``).

    A regular file is what a heredoc and ``< file`` produce, and it must behave
    exactly like a pipe.
    """
    opened = []

    def make(text: str):
        path = tmp_path / f"stdin-{len(opened)}.txt"
        path.write_text(text, encoding="utf-8")
        handle = open(path, encoding="utf-8")
        opened.append(handle)
        return handle

    yield make
    for handle in opened:
        handle.close()


@pytest.fixture
def devnull():
    """stdin at /dev/null: what cron and systemd hand a program."""
    handle = open(os.devnull, encoding="utf-8")
    yield handle
    handle.close()


@pytest.fixture
def terminal():
    """A real terminal on stdin -- the only way to reach the REPL branch."""
    master, slave = os.openpty()
    stream = os.fdopen(slave, "r")
    try:
        yield stream
    finally:
        stream.close()
        os.close(master)


@pytest.fixture
def repl(monkeypatch):
    """Stop run_interactive() before the loop and record the chat it opened."""
    seen: dict = {}

    def fake_repl(self):
        seen["chat"] = self.current_chat

    monkeypatch.setattr(cli_main.PengyCLI, "_repl", fake_repl)
    return seen


def run_cli(monkeypatch, argv, stdin) -> int:
    """Run main() as a shell would, and return the exit status."""
    monkeypatch.setattr(sys, "argv", ["pengy-cli", *argv])
    monkeypatch.setattr(sys, "stdin", stdin)
    try:
        cli_main.main()
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 0
    return 0


def seeded(title: str, *messages: str) -> str:
    """Put one saved chat in the store, as a previous run would have left it."""
    chat = chat_manager.create_chat()
    chat["title"] = title
    chat["messages"] = [{"role": "user", "content": m} for m in messages]
    chat_manager.save_chat(chat)
    return chat["id"]


def store() -> dict[str, bytes]:
    """Every chat file as it stands, keyed by name (bytes, for comparison)."""
    folder = chat_manager._chats_dir()
    if not folder.is_dir():
        return {}
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir())}


def sent_text(calls) -> str:
    """The user-role text the model was handed in the first request."""
    return "\n".join(
        m["content"] for m in calls[0]
        if m.get("role") == "user" and isinstance(m.get("content"), str)
    )


# ────────────────────────────────────────────────────────────────────
# stdin classification
# ────────────────────────────────────────────────────────────────────

class TestWhatStdinIs:
    def test_a_terminal_is_a_terminal(self, monkeypatch, terminal):
        monkeypatch.setattr(sys, "stdin", terminal)
        assert cli_main._stdin_kind() == "terminal"

    def test_a_redirected_file_carries_a_prompt(self, monkeypatch, pipe):
        monkeypatch.setattr(sys, "stdin", pipe("hello"))
        assert cli_main._stdin_kind() == "prompt"

    def test_devnull_carries_nothing(self, monkeypatch, devnull):
        """A character device never carries a prompt -- that is the cron case."""
        monkeypatch.setattr(sys, "stdin", devnull)
        assert cli_main._stdin_kind() == "none"

    def test_no_stdin_at_all_carries_nothing(self, monkeypatch):
        monkeypatch.setattr(sys, "stdin", None)
        assert cli_main._stdin_kind() == "none"


# ────────────────────────────────────────────────────────────────────
# P1 — a piped prompt is a filter
# ────────────────────────────────────────────────────────────────────

class TestPipedInput:
    def test_three_lines_are_one_turn(self, model, monkeypatch, pipe, capsys):
        """The incident: one API call per line, each re-sending the last."""
        run_cli(monkeypatch, ["--model", "nope"], pipe("a\nb\nc\n"))
        assert len(model) == 1
        assert "a\nb\nc" in sent_text(model)

    def test_a_piped_run_writes_no_chat(self, model, monkeypatch, pipe, capsys):
        run_cli(monkeypatch, ["--model", "nope"], pipe("hello\n"))
        # Not even the empty "New Chat" record a resumed session would find.
        assert store() == {}
        assert not (chat_manager._chats_dir()).exists()

    def test_a_piped_run_does_not_resume_the_last_chat(
        self, model, monkeypatch, pipe, capsys
    ):
        seeded("Audit conversation", "409k tokens of someone else's work")
        before = store()
        run_cli(monkeypatch, ["--model", "nope"], pipe("unrelated digest\n"))
        assert store() == before
        assert "someone else's work" not in sent_text(model)

    def test_an_empty_pipe_is_an_error(self, model, monkeypatch, pipe, capsys):
        assert run_cli(monkeypatch, ["--model", "nope"], pipe("")) == 2
        assert model == []
        assert "no prompt given on argv or stdin" in capsys.readouterr().err

    def test_devnull_never_opens_the_repl(self, model, monkeypatch, devnull, capsys):
        """A cron entry that forgot its prompt used to inherit a 409k chat."""
        monkeypatch.setattr(
            cli_main.PengyCLI, "run_interactive",
            lambda self, first_line=None: pytest.fail("started the REPL"),
        )
        seeded("Audit conversation", "someone else's work")
        before = store()
        assert run_cli(monkeypatch, ["--model", "nope"], devnull) == 2
        assert store() == before
        assert "no prompt given on argv or stdin" in capsys.readouterr().err


# ────────────────────────────────────────────────────────────────────
# P2 — state is explicit in both directions
# ────────────────────────────────────────────────────────────────────

class TestNoSave:
    def test_no_save_does_not_load_history(self, model, monkeypatch, terminal, repl, capsys):
        seeded("Audit conversation", "someone else's work")
        before = store()
        run_cli(monkeypatch, ["--no-save"], terminal)
        assert repl["chat"]["messages"] == []
        assert store() == before

    def test_no_save_does_not_create_an_empty_record(
        self, model, monkeypatch, terminal, repl, capsys
    ):
        """The old flag stopped the turn being saved, not the session existing."""
        run_cli(monkeypatch, ["--no-save"], terminal)
        assert store() == {}

    def test_no_save_turns_still_run(self, model, monkeypatch, pipe, capsys):
        run_cli(monkeypatch, ["--no-save", "--model", "nope"], pipe("hello\n"))
        assert len(model) == 1
        assert store() == {}

    def test_slash_command_edits_are_not_written_either(self, capsys):
        """--no-save is a promise about the store, not only about turns."""
        chat_id = seeded("Yesterday", "what we were doing")
        before = store()
        cli = cli_main.PengyCLI(no_save=True)
        cli.current_chat = chat_manager.get_chat(chat_id)
        cli._handle_slash("/rename Renamed By Hand")
        assert cli.current_chat["title"] == "Renamed By Hand"
        assert store() == before

    def test_new_slash_command_creates_no_record(self, capsys):
        cli = cli_main.PengyCLI(no_save=True)
        cli.current_chat = chat_manager.create_chat()
        before = store()
        cli._handle_slash("/new")
        assert cli.current_chat["messages"] == []
        assert store() == before


class TestNewAndContinue:
    def test_a_plain_terminal_run_still_resumes(
        self, model, monkeypatch, terminal, repl, capsys
    ):
        """The default human UX is unchanged: a terminal resumes the newest."""
        seeded("Yesterday", "what we were doing")
        run_cli(monkeypatch, [], terminal)
        assert repl["chat"]["title"] == "Yesterday"
        assert repl["chat"]["messages"][0]["content"] == "what we were doing"

    def test_new_does_not_resume_but_does_save(
        self, model, monkeypatch, terminal, repl, capsys
    ):
        seeded("Yesterday", "what we were doing")
        before = store()
        run_cli(monkeypatch, ["--new"], terminal)
        assert repl["chat"]["messages"] == []
        added = set(store()) - set(before)
        assert len(added) == 1  # the new chat; the index is rewritten in place
        assert chat_manager.load_index()[0]["id"] == repl["chat"]["id"]

    def test_continue_is_the_only_way_a_pipe_resumes(
        self, model, monkeypatch, pipe, capsys
    ):
        chat_id = seeded("Yesterday", "what we were doing")
        run_cli(monkeypatch, ["--continue", "--model", "nope"], pipe("and then?\n"))
        assert len(model) == 1
        assert "what we were doing" in sent_text(model)
        assert "and then?" in sent_text(model)
        saved = chat_manager.get_chat(chat_id)
        users = [m["content"] for m in saved["messages"] if m["role"] == "user"]
        assert users == ["what we were doing", "and then?"]

    def test_continue_with_no_save_reads_without_writing(
        self, model, monkeypatch, pipe, capsys
    ):
        seeded("Yesterday", "what we were doing")
        before = store()
        run_cli(monkeypatch, ["-c", "--no-save", "--model", "nope"], pipe("and then?\n"))
        assert "what we were doing" in sent_text(model)
        assert store() == before

    def test_continue_with_nothing_to_continue_says_so(
        self, model, monkeypatch, pipe, capsys
    ):
        run_cli(monkeypatch, ["-c", "--model", "nope"], pipe("hello\n"))
        assert "Nothing to continue" in capsys.readouterr().err
        assert len(model) == 1

    def test_new_wins_over_the_piped_default_by_being_explicit(
        self, model, monkeypatch, pipe, capsys
    ):
        run_cli(monkeypatch, ["--new", "--model", "nope"], pipe("hello\n"))
        assert len(model) == 1
        assert len(store()) == 2  # the new chat + its index entry

    def test_new_and_continue_together_are_a_usage_error(
        self, model, monkeypatch, devnull, capsys
    ):
        assert run_cli(monkeypatch, ["--new", "-c"], devnull) == 2
        assert "--new and --continue" in capsys.readouterr().err
        assert model == []


class TestArgvKeepsItsHistory:
    """An argv prompt is not a pipe: the prompt's *source* decides, so cron and
    systemd callers -- which run with stdin at /dev/null -- are untouched."""

    def test_argv_prompt_with_devnull_persists(
        self, model, monkeypatch, devnull, capsys
    ):
        run_cli(monkeypatch, ["--model", "nope", "--", "hello"], devnull)
        assert len(model) == 1
        assert len(store()) == 2  # the chat + its index entry

    def test_argv_prompt_with_a_pipe_still_persists(
        self, model, monkeypatch, pipe, capsys
    ):
        """The prompt came from argv, so the pipe is not the prompt and does
        not make the run ephemeral.  (The P1 table in the research doc can be
        read either way; the note below it is explicit: ephemeral keys on
        "the prompt came from stdin", not on "stdin is not a TTY".)"""
        run_cli(monkeypatch, ["--model", "nope", "--", "hello"], pipe("ignored\n"))
        assert "hello" in sent_text(model)
        assert "ignored" not in sent_text(model)
        assert len(store()) == 2


# ────────────────────────────────────────────────────────────────────
# The escape hatch, and the contract the help text states
# ────────────────────────────────────────────────────────────────────

class TestInteractiveFlag:
    def test_interactive_forces_the_repl_on_a_pipe(
        self, model, monkeypatch, pipe, repl, capsys
    ):
        run_cli(monkeypatch, ["--interactive"], pipe("/models\n"))
        assert repl["chat"] is not None
        assert model == []

    def test_interactive_runs_an_argv_prompt_as_the_first_line(
        self, model, monkeypatch, devnull, repl, capsys
    ):
        lines = []
        monkeypatch.setattr(cli_main.PengyCLI, "_dispatch", lambda self, t: lines.append(t))
        run_cli(monkeypatch, ["-i", "--", "hello"], devnull)
        assert lines == ["hello"]
        assert model == []


class TestDocumentedContract:
    def test_help_names_stdin_and_the_new_exit_code(self, monkeypatch, devnull, capsys):
        assert run_cli(monkeypatch, ["--help"], devnull) == 0
        text = capsys.readouterr().out
        assert "stdin" in text
        assert "no prompt given" in text
        for flag in ("--no-save", "--new", "--continue", "--interactive"):
            assert flag in text

    def test_help_does_not_need_a_prompt(self, monkeypatch, devnull, capsys):
        """--help must not wait on stdin: it is answered before the dispatch."""
        assert run_cli(monkeypatch, ["--help"], devnull) == 0
