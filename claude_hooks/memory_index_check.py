"""One line at SessionStart when the project's auto-memory index is
longer than Claude Code loads (backup_models #2584, ch-36).

Claude Code reads ``~/.claude/projects/<slug>/memory/MEMORY.md`` into
every session but stops at a size limit, so the entries past it are
invisible with only a one-line notice. The line here says how many
index lines are lost and what to do; it is deliberately short (owner,
2026-12-05: it is paid for on every session start).
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

#: What Claude Code loads of MEMORY.md ("limit: 24.4KB", counted in
#: characters: its "24.7KB" matched a file of 25.0 KB in UTF-8 bytes) and
#: its line cap.
LOAD_CHARS = 25_000
LOAD_LINES = 200


def index_path(cwd: str, home: Optional[str] = None) -> Path:
    slug = re.sub(r"[^A-Za-z0-9-]", "-", str(cwd or ""))
    base = Path(home or os.path.expanduser("~")) / ".claude" / "projects"
    return base / slug / "memory" / "MEMORY.md"


def lines_cut(text: str) -> tuple[int, int]:
    """(lines unseen, total lines) for an index of ``text``."""
    lines = text.splitlines(keepends=True)
    used = seen = 0
    for ln in lines:
        if seen >= LOAD_LINES or used + len(ln) > LOAD_CHARS:
            break
        used += len(ln)
        seen += 1
    return len(lines) - seen, len(lines)


def warning(cwd: str, *, config: Optional[dict] = None,
            home: Optional[str] = None) -> str:
    hook_cfg = ((config or {}).get("hooks") or {}).get("session_start") or {}
    if not hook_cfg.get("memory_index_warning", True) or not cwd:
        return ""
    try:
        data = index_path(cwd, home).read_text(encoding="utf-8",
                                               errors="replace")
    except OSError:
        return ""
    cut, total = lines_cut(data)
    if cut <= 0:
        return ""
    return (f"⚠ MEMORY.md is {len(data) / 1024:.1f} KB; Claude Code loads "
            f"{LOAD_CHARS / 1024:.1f} KB, so its last {cut} of {total} index "
            "lines are unseen. Shorten entries to one line and move detail "
            "into the topic files.")
