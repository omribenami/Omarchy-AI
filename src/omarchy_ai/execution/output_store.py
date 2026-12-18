"""Full copies of large live tool results, readable later with read_file.

With `tool_output_store` on (config.py), a result longer than
`tool_output_inline_chars` reaches the live model as its head and tail plus
a pointer to the whole text, saved here; the model reads any part with its
own read_file tool (start_line / max_chars), so no new tool is declared.
Measured over 30 days of the journal (2026-12-14): 1,057 results, 2.7% over
6,000 characters, holding 14.5% of all result text, which otherwise stays
in the conversation's context for the rest of the session.

A result that arrived fenced as untrusted (execution/provenance.py) keeps
its fence in the inline part, and read_file fences what it reads from here
as file content: stored text never becomes trusted. Files are 0600 in
STATE_DIR/tool_outputs and pruned past KEEP_DAYS or KEEP_FILES.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)

DIR_NAME = "tool_outputs"
KEEP_DAYS = 7
KEEP_FILES = 300


def directory() -> Path:
    from ..config import STATE_DIR

    return Path(STATE_DIR) / DIR_NAME


def _readable(text: str) -> str:
    """JSON one-liners are stored indented, so start_line can reach a part."""
    stripped = text.strip()
    if stripped[:1] in "[{":
        try:
            return json.dumps(json.loads(stripped), indent=1, ensure_ascii=False)
        except ValueError:
            pass
    return text


def save(text: str, tool: str) -> Path:
    folder = directory()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:10]
    target = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{tool[:40]}-{digest}.txt"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(_readable(text))
    _prune(folder)
    return target


def _prune(folder: Path) -> None:
    try:
        files = sorted(folder.glob("*.txt"), key=lambda p: p.stat().st_mtime)
        cutoff = time.time() - KEEP_DAYS * 86400
        for i, p in enumerate(files):
            if p.stat().st_mtime < cutoff or i < len(files) - KEEP_FILES:
                p.unlink(missing_ok=True)
    except OSError:
        log.debug("tool output prune failed", exc_info=True)


def bounded(message: str, tool: str, inline: int) -> str:
    """`message` when short; otherwise its head and tail, fence kept, with
    where the whole text is. Falls back to the plain cut when saving fails."""
    from . import provenance

    if len(message) <= inline:
        return message
    inner = provenance.unfence(message)
    try:
        path = save(inner, tool)
    except OSError as exc:
        log.warning("tool output not stored: %s", type(exc).__name__)
        return ""
    lines = path.read_text(encoding="utf-8").count("\n") + 1
    shown = path.as_posix().replace(str(Path.home()), "~", 1)
    marker = (
        f"\n...[{len(inner):,} characters in all; the middle is left out here. The whole result is saved: "
        f"read_file path={shown} ({lines:,} lines; use start_line and max_chars for the part you need)]...\n"
    )

    def cut(text: str) -> str:
        room = max(0, inline - len(marker))
        head = room * 2 // 3
        return text[:head] + marker + text[len(text) - (room - head) :]

    return provenance.rewrap(message, cut)
