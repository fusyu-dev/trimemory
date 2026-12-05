"""Standalone, fail-open Antigravity Stop hook for local Markdown link checks.

Deploy this file unchanged as ~/.gemini/config/scripts/verify_final_output.py.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit


_LINK_RE = re.compile(r"(?<!!)\[([^\]\n]*)\]\((file:///[^)\s\n]+)(?:[ \t]+(?:\"[^\n\"]*\"|'[^\n']*'))?\)")
_LINK_PREFIX_RE = re.compile(r"(?<!!)\[([^\]\n]*)\]\((file:///)")
_LINES_RE = re.compile(r"L(\d+)(?:-L(\d+))?")
_SYMBOL_RE = re.compile(r"`((?:[A-Za-z_][A-Za-z0-9_]*\.)*([A-Za-z_][A-Za-z0-9_]*)(\(\))?)`")
_INLINE_CODE_SPAN_RE = re.compile(r"(`+)(?!`)([\s\S]*?)(?<!`)\1(?!`)")
_NON_SYMBOL_FILE_EXTS = frozenset({
    "py", "pyi", "pyc", "md", "txt", "rst", "json", "jsonl", "js", "mjs", "cjs",
    "ts", "tsx", "jsx", "html", "htm", "css", "scss", "less", "sh", "zsh", "bash",
    "toml", "yaml", "yml", "xml", "sql", "db", "sqlite", "sqlite3", "rs", "go",
    "swift", "c", "h", "cc", "cpp", "hpp", "m", "mm", "java", "kt", "rb", "php",
    "plist", "pbtxt", "proto", "conf", "ini", "cfg", "env", "lock", "log", "bak",
    "app", "svg", "png", "jpg", "jpeg", "gif", "webp", "pdf", "zip", "tar", "gz",
})


def _check_budget(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError("output link audit time budget exceeded")


def _reverse_steps(path: Path, deadline: float):
    """Read recent JSONL backwards, avoiding a scan through the whole transcript."""
    if not path.is_file():
        return
    with path.open("rb") as handle:
        pos = handle.seek(0, os.SEEK_END)
        remainder = b""
        while pos:
            _check_budget(deadline)
            size = min(pos, 32768)
            pos -= size
            handle.seek(pos)
            pieces = (handle.read(size) + remainder).split(b"\n")
            remainder = pieces.pop(0) if pos else b""
            for line in reversed(pieces):
                _check_budget(deadline)
                if not line.strip():
                    continue
                try:
                    step = json.loads(line)
                except ValueError:
                    continue
                if isinstance(step, dict):
                    yield step


def _final_step(path: Path, deadline: float) -> dict | None:
    step = next((s for s in _reverse_steps(path, deadline) if s.get("type") == "PLANNER_RESPONSE"), None)
    if step is not None and "content" in (step.get("truncated_fields") or []):
        step = next((s for s in _reverse_steps(path.with_name("transcript_full.jsonl"), deadline)
                     if s.get("type") == "PLANNER_RESPONSE" and s.get("step_index") == step.get("step_index")), None)
    return step


def _strip_inline_code_links(prose: str) -> str:
    """Strip inline backtick code spans except backticked link labels in `[`sym`](file:///...)`."""
    def _replace(match: re.Match[str]) -> str:
        start, end = match.span()
        inner = match.group(2)
        if (
            len(match.group(1)) == 1
            and "\n" not in inner
            and "file:///" not in inner
            and start > 0
            and prose[start - 1] == "["
            and prose[end:].startswith("](file:///")
        ):
            return match.group(0)
        newlines = match.group(0).count("\n")
        return ("\n" * newlines) if newlines else (" " * len(match.group(0)))

    return _INLINE_CODE_SPAN_RE.sub(_replace, prose)


def _without_fences(content: str) -> str:
    out_chunks: list[str] = []
    prose_lines: list[str] = []
    fence_char = ""
    fence_len = 0

    def flush_prose() -> None:
        if prose_lines:
            out_chunks.append(_strip_inline_code_links("\n".join(prose_lines)))
            prose_lines.clear()

    for line in content.splitlines():
        stripped = line.lstrip()
        if not fence_char:
            open_match = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
            if open_match:
                opener, info = open_match.group(1), open_match.group(2)
                # CommonMark backtick fences cannot contain backticks in the info string.
                if opener[0] == "~" or "`" not in info:
                    flush_prose()
                    fence_char = opener[0]
                    fence_len = len(opener)
                    out_chunks.append("")
                    continue
            prose_lines.append(line)
        else:
            close_match = re.match(r"^(`+|~+)\s*$", stripped)
            if close_match and close_match.group(1)[0] == fence_char and len(close_match.group(1)) >= fence_len:
                fence_char = ""
                fence_len = 0
            out_chunks.append("")
    flush_prose()
    return "\n".join(out_chunks)


def _iter_file_links(text: str):
    """Yield `(label, url)` for local `file:///` Markdown links, handling balanced parentheses and optional titles."""
    pos = 0
    length = len(text)
    while pos < length:
        match = _LINK_PREFIX_RE.search(text, pos)
        if not match:
            break
        label = match.group(1)
        url_start = match.start(2)
        idx = url_start
        paren_depth = 0
        url_end = -1
        title_quote = ""
        while idx < length:
            ch = text[idx]
            if ch == "\n":
                break
            if title_quote:
                if ch == title_quote:
                    bs = 0
                    k = idx - 1
                    while k >= 0 and text[k] == "\\":
                        bs += 1
                        k -= 1
                    if bs % 2 == 0:
                        title_quote = ""
                idx += 1
                continue
            if ch in (" ", "\t") and paren_depth == 0:
                rest = text[idx:].lstrip(" \t")
                if rest.startswith(('"', "'")):
                    if url_end < 0:
                        url_end = idx
                    title_quote = rest[0]
                    idx = idx + (len(text[idx:]) - len(rest)) + 1
                    continue
                if rest.startswith(")") and url_end < 0:
                    url_end = idx
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth == 0:
                    if url_end < 0:
                        url_end = idx
                    url = text[url_start:url_end].strip()
                    if url.startswith("file:///"):
                        yield label, url
                    pos = idx + 1
                    break
                paren_depth -= 1
            idx += 1
        else:
            pos = match.end()
            continue
        if pos <= match.start():
            pos = match.end()


def _extract_symbol_name(label: str, path: Path) -> str | None:
    match = _SYMBOL_RE.fullmatch(label.strip())
    if not match:
        return None
    full_expr, tail_ident, parens = match.group(1), match.group(2), match.group(3)
    if not parens and full_expr.lower() == path.name.lower():
        return None
    if not parens and "." in full_expr and tail_ident.lower() in _NON_SYMBOL_FILE_EXTS:
        return None
    return tail_ident


def _link_error(label: str, url: str, deadline: float,
                file_lines: dict[Path, list[str] | None] | None = None) -> str | None:
    parsed = urlsplit(url)
    path = Path(unquote(parsed.path))
    anchor = _LINES_RE.fullmatch(parsed.fragment)
    # Only allow existing directories (never dangling symlinks) when no #L line anchor is attached.
    if path.is_dir():
        if anchor:
            return f"directory cannot have line range {anchor.group(0)}: {url}"
        return None
    if not path.is_file():
        return "missing file: " + url
    symbol_name = _extract_symbol_name(label, path)
    if not anchor and not symbol_name:
        return None
    cache = file_lines if file_lines is not None else {}
    if path not in cache:
        lines: list[str] = []
        try:
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    _check_budget(deadline)
                    lines.append(line)
            cache[path] = lines
        except UnicodeDecodeError:
            cache[path] = None
    cached_lines = cache[path]
    if cached_lines is None:
        if anchor:
            return f"binary file cannot have line range {anchor.group(0)}: {url}"
        return None
    total = len(cached_lines)
    start, end = (int(anchor[1]), int(anchor[2] or anchor[1])) if anchor else (1, total)
    if anchor and not 1 <= start <= end <= total:
        return f"line range {start}-{end} outside 1-{total}: {url}"
    if symbol_name:
        nearby = "".join(cached_lines[max(0, start - 6):min(total, end + 5)])
        if not re.search(r"\b" + re.escape(symbol_name) + r"\b", nearby):
            return f"symbol {symbol_name} absent near cited lines: {url}"
    return None


def verify_output(payload: dict, *, deadline: float | None = None) -> dict:
    """Return the Stop decision; malformed/unavailable input always permits stopping."""
    try:
        # Antigravity Stop hook passes 1-based executionNum=1 on the first stop of a turn,
        # and sets continuationActive=True / executionNum>=2 on subsequent stops in the same turn.
        if (
            payload.get("terminationReason") != "NO_TOOL_CALL"
            or payload.get("fullyIdle") is not True
            or payload.get("continuationActive") is True
            or int(payload.get("executionNum") or 0) >= 2
        ):
            return {}
        deadline = deadline if deadline is not None else time.monotonic() + 0.35
        step = _final_step(Path(payload["transcriptPath"]), deadline)
        if step is None or step.get("step_index") is None or not payload.get("conversationId"):
            return {}
        key = json.dumps([payload["conversationId"], step["step_index"]], separators=(",", ":"))
        state_dir = Path(tempfile.gettempdir()) / ("agy-output-link-audit-" + str(os.getuid()))
        marker = state_dir / hashlib.sha256(key.encode()).hexdigest()
        if marker.exists():
            return {}
        file_lines: dict[Path, list[str] | None] = {}
        errors: list[str] = []
        seen_errors: set[str] = set()
        for label, url in _iter_file_links(_without_fences(step.get("content") or "")):
            _check_budget(deadline)
            error = _link_error(label, url, deadline, file_lines)
            if error and error not in seen_errors:
                seen_errors.add(error)
                errors.append(error)
        if errors:
            state_dir.mkdir(mode=0o700, exist_ok=True)
            # Exclusive creation also ensures concurrent Stop hooks can block at most once.
            fd = os.open(str(marker), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            return {
                "decision": "continue",
                "reason": (
                    "Final response link check failed: 检测到以下本地链接锚点有误："
                    + "；".join(errors)
                    + "。请仅输出 1~2 行简短勘误补丁修正上述链接，严禁重复输出前文内容。"
                ),
            }
    except Exception:
        pass
    return {}


def main() -> None:
    try:
        result = verify_output(json.load(sys.stdin))
    except Exception:
        result = {}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
