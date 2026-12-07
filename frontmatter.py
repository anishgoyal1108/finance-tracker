"""Front matter upsert for existing Markdown notes.

    read_frontmatter(path) -> (keys, body)
    merge(text, updates) -> (new_text, changed)
    upsert_frontmatter(path, updates, dry_run=False) -> changed

render.update_daily_notes() uses it to put the money_* numbers into daily notes. It is a line
editor, not a YAML parser: it finds the block between the two `---` fences, replaces the lines of
the keys it is given and appends the ones that are missing. Every other line of the block and the
whole body keep their bytes (line endings included), a note without front matter gets a block in
front of its text, and a note is never created. Values are numbers only.

A block it cannot read safely raises FrontmatterError and the note is left alone: no closing
fence, a byte-order mark before the first fence, a top level that is not `key: value` lines (a
list, stray text), a flow collection that never closes, a key that appears twice, or a key to
update whose value spans several lines.

Stdlib only.
"""
from __future__ import annotations

import math
import os
import re
import stat
import tempfile
from pathlib import Path

FENCE = "---"
_LINES = re.compile(r"(?<=\n)")
_KEY = re.compile(r"""(?P<key>"[^"]*"|'[^']*'|[^\s"'#\-?:,\[\]{}&*!|>%@`][^:#]*?)\s*:(?:[ \t]+(?P<value>.*))?""")
_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_COMMENT = re.compile(r"(?:^|\s+)#.*$")


class FrontmatterError(ValueError):
    """The note starts with a `---` fence but its block cannot be edited safely. Messages are
    fixed strings: they never quote the note."""


def _split(text: str) -> tuple[list[str] | None, list[str]]:
    """(block lines between the fences, the lines from the closing fence on), each with its line
    ending; (None, all lines) for a note without front matter."""
    lines = [x for x in _LINES.split(text) if x]
    if text.startswith("\ufeff") and text.lstrip("\ufeff").startswith(FENCE):
        raise FrontmatterError("byte-order mark before the front matter")
    if not lines or lines[0].rstrip() != FENCE:
        return None, lines
    for i in range(1, len(lines)):
        if lines[i].rstrip() == FENCE:
            return lines[1:i], lines[i:]
    raise FrontmatterError("no closing fence")


def _balanced(s: str) -> bool:
    """Do the [] and {} of a flow collection close (quoted text ignored)?"""
    depth, quote = 0, ""
    for ch in s:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not quote


def _entries(block: list[str]) -> list[dict]:
    """The top-level keys of the block, in order: {'key', 'line' (index in block), 'value' (text
    after the colon on that line), 'more' (the content lines that continue the value)}."""
    out: list[dict] = []
    for i, raw in enumerate(block):
        ln = raw.rstrip("\r\n")
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if ln[0] in " \t" or ln == "-" or ln.startswith("- ") or ln[0] in "]}":
            if not out:
                raise FrontmatterError("the front matter is not a mapping")
            out[-1]["more"].append(ln)
            continue
        m = _KEY.fullmatch(ln)
        if not m:
            raise FrontmatterError("the front matter is not a mapping")
        key = m.group("key")
        if key[0] in "\"'":
            key = key[1:-1]
        out.append({"key": key, "line": i, "value": (m.group("value") or "").strip(), "more": []})
    for e in out:
        if e["value"][:1] in ("[", "{") and not _balanced(" ".join([e["value"]] + e["more"])):
            raise FrontmatterError("a flow collection does not close")
    keys = [e["key"] for e in out]
    if len(set(keys)) != len(keys):
        raise FrontmatterError("a key appears twice")
    return out


def _scalar(e: dict):
    """A one-line value as int, float, bool, None or text; a value that continues on other lines
    comes back as its raw text."""
    if e["more"]:
        return "\n".join([e["value"]] + e["more"])
    v = e["value"]
    if v[:1] not in ("\"", "'"):
        v = _COMMENT.sub("", v).strip()
    if _NUMBER.fullmatch(v):
        try:
            return int(v)
        except ValueError:
            return float(v)
    if v in ("", "~", "null", "Null", "NULL"):
        return None
    if v in ("true", "True", "TRUE", "false", "False", "FALSE"):
        return v.lower() == "true"
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _number(v) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise TypeError("front matter values written here are numbers")
    if isinstance(v, int):
        return str(v)
    if not math.isfinite(v):
        raise TypeError("front matter values written here are finite numbers")
    s = repr(v)
    return f"{v:.2f}" if "e" in s or "E" in s else s


def _same(old, new) -> bool:
    return isinstance(old, (int, float)) and not isinstance(old, bool) and old == new


def read_frontmatter(path: Path) -> tuple[dict, str]:
    """(top-level keys, body). Scalars are parsed (numbers, booleans, null, text); lists and nested
    values come back as their raw text, which is enough to see that they did not change. A note
    without front matter gives ({}, the whole text)."""
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    block, rest = _split(text)
    if block is None:
        return {}, text
    return {e["key"]: _scalar(e) for e in _entries(block)}, "".join(rest[1:])


def merge(text: str, updates: dict) -> tuple[str, dict]:
    """`text` with `updates` ({key: number}; None values are skipped) set in its front matter, and
    {key: (old, new)} for the keys whose value changed. Equal numbers (7969 and 7969.0) are not a
    change, and an unchanged note comes back as the same text."""
    updates = {str(k): v for k, v in (updates or {}).items() if v is not None}
    for v in updates.values():
        _number(v)
    block, rest = _split(text)
    nl = "\r\n" if text.split("\n", 1)[0].endswith("\r") else "\n"
    if block is None:
        if not updates:
            return text, {}
        head = [FENCE + nl] + [f"{k}: {_number(v)}{nl}" for k, v in updates.items()] + [FENCE + nl]
        return "".join(head) + text, {k: (None, v) for k, v in updates.items()}
    have = {e["key"]: e for e in _entries(block)}
    changed, added = {}, []
    for k, v in updates.items():
        e = have.get(k)
        if e is None:
            changed[k] = (None, v)
            added.append(f"{k}: {_number(v)}{nl}")
            continue
        if e["more"]:
            raise FrontmatterError("a key to update has a value that spans several lines")
        old = _scalar(e)
        if _same(old, v):
            continue
        changed[k] = (old, v)
        raw = block[e["line"]]
        line = raw.rstrip("\r\n")
        comment = "" if e["value"][:1] in ("\"", "'") else (_COMMENT.search(e["value"]) or [""])[0]
        block[e["line"]] = f"{line[:line.index(':')]}: {_number(v)}{comment}{raw[len(line):]}"
    if not changed:
        return text, {}
    return "".join([FENCE + nl] + block + added + rest), changed


def _write(path: Path, text: str) -> None:
    """Replace the note through a hidden temp file next to it, keeping its mode."""
    path = Path(os.path.realpath(path))
    mode = stat.S_IMODE(path.stat().st_mode)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".finance-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def upsert_frontmatter(path: Path, updates: dict, dry_run: bool = False) -> dict:
    """Merge `updates` into the front matter of the existing note at `path`, writing only when a
    value changed. Returns {key: (old, new)} for the changed keys. Raises FileNotFoundError for a
    missing note (it is never created) and FrontmatterError for a block it cannot edit."""
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    new, changed = merge(text, updates)
    if changed and not dry_run:
        _write(Path(path), new)
    return changed
