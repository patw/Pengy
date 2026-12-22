"""Where a streaming reply's text becomes settled markdown.

Shared by the Python frontends so one rule decides when a block is safe to
parse as markdown: the Qt view, the CLI's live region, and the web SSE worker.

A block is settled once it can no longer change: a blank line outside a fenced
code block ends one, a closed fence ends its block on the closing line, and an
ATX heading ends at its own newline. Everything after the last settled block is
still growing and renders as plain text -- a half-typed construct (an open
fence, ``**half a bold span``, a table header without its separator) is never
shown formatted. That is the property that keeps a live reply from flashing.
"""

from __future__ import annotations


def stream_markdown_prefix(text: str) -> int:
    """Length of the longest prefix of *text* that is settled markdown."""
    pos = 0
    committed = 0
    fence_char = ""
    fence_len = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        body = stripped.rstrip("\r\n")
        complete = line.endswith(("\n", "\r"))
        if fence_char:
            run = len(body) - len(body.lstrip(fence_char))
            if indent <= 3 and complete and body and run >= fence_len and not body[run:].strip():
                committed = pos + len(line)
                fence_char, fence_len = "", 0
        elif indent <= 3 and (stripped.startswith("```") or stripped.startswith("~~~")):
            ch = stripped[0]
            fence_char, fence_len = ch, len(stripped) - len(stripped.lstrip(ch))
        elif complete and not body.strip():
            committed = pos + len(line)
        elif complete and stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            if 1 <= hashes <= 6 and stripped[hashes:hashes + 1] in (" ", "\t", ""):
                committed = pos + len(line)
        pos += len(line)
    return committed
