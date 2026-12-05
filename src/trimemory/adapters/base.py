from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from trimemory.config import AppConfig, resolve_memory_home
from trimemory.models import CanonicalSession, CanonicalTurn


_SECRET_PATTERNS = (
    (re.compile(r"(?i)\bBearer\s+[^\s\"'<>]+"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\bsk-[A-Za-z0-9_-]+"), "[REDACTED]"),
    (re.compile(r"(?i)\b((?:[a-z0-9]+[_-])*(?:api[_-]?key|token|secret|password))([\"']?\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s\"'&,;}]+)"), r"\1\2[REDACTED]"),
    (re.compile(r"(?i)data:image/[a-z0-9.+-]+;base64,[a-z0-9+/=_-]+"), "[REDACTED IMAGE]"),
)
_NOMEM = re.compile(r"(?i)(?<![a-z0-9_#-])#no-?mem(?:ory)?(?![a-z0-9_-])")
_INLINE_CODE = re.compile(r"(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)")
_URL = re.compile(r"(?i)\bhttps?://[^\s<>()]+")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_OMISSION = "[中段因预算省略；保留首尾]"


def sanitize_secrets(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def has_nomem_in_text(text: str) -> bool:
    lines = []
    fence_char = ""
    fence_length = 0
    for line in text.splitlines(keepends=True):
        match = _FENCE.match(line.rstrip("\r\n"))
        if not fence_char and match:
            opener, info = match.group(1), match.group(2)
            # CommonMark: backtick fence info strings cannot contain backticks (else inline code).
            if opener[0] == "~" or "`" not in info:
                fence_char, fence_length = opener[0], len(opener)
                lines.append("\n")
                continue
            lines.append(line)
        elif fence_char:
            if match and match.group(1)[0] == fence_char and len(match.group(1)) >= fence_length and not match.group(2).strip():
                fence_char = ""
            lines.append("\n")
        else:
            lines.append(line)
    without_code = _INLINE_CODE.sub(" ", "".join(lines))
    return bool(_NOMEM.search(_URL.sub(" ", without_code)))


def _shorten(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    if budget <= len(_OMISSION):
        return text[-budget:]
    remaining = budget - len(_OMISSION)
    head = (remaining + 1) // 2
    tail = remaining - head
    return text[:head] + _OMISSION + (text[-tail:] if tail else "")


def _render_single_turn(turn: CanonicalTurn) -> str:
    return sanitize_secrets("用户：" + turn.user_text + "\n助手：" + turn.assistant_text)


def iter_turn_windows(turns: list[CanonicalTurn], budget: int = 50000) -> list[list[CanonicalTurn]]:
    """Slice turns chronologically into sequential windows each within budget."""
    if not turns or budget <= 0:
        return []
    lengths = [len(_render_single_turn(turn)) for turn in turns]
    separator_len = 2
    total = sum(lengths) + separator_len * (len(turns) - 1)
    if total <= budget:
        return [list(turns)]
    windows: list[list[CanonicalTurn]] = []
    current: list[CanonicalTurn] = []
    current_len = 0
    for turn, turn_len in zip(turns, lengths):
        added = turn_len if not current else separator_len + turn_len
        if current and current_len + added > budget:
            windows.append(current)
            current = [turn]
            current_len = turn_len
        else:
            current.append(turn)
            current_len += added
    if current:
        windows.append(current)
    return windows


def render_turns_with_budget(turns: list[CanonicalTurn], budget: int = 50000) -> str:
    if not turns or budget <= 0:
        return ""
    rendered = [_render_single_turn(turn) for turn in turns]
    if len(rendered) == 1:
        return _shorten(rendered[0], budget)
    separator = "\n\n"
    # If the first turn fills the entire budget, reserve space for the last one.
    first_budget = budget if len(rendered[0]) + len(separator) >= budget and budget <= 2 * len(separator) else (
        max(1, (budget - len(separator)) // 2) if len(rendered[0]) + len(separator) >= budget else len(rendered[0])
    )
    first = _shorten(rendered[0], first_budget)
    remaining = budget - len(first)
    recent = []
    for item in reversed(rendered[1:]):
        available = remaining - len(separator)
        if available <= 0:
            break
        if len(item) <= available:
            recent.append(item)
            remaining -= len(separator) + len(item)
        else:
            if not recent:
                recent.append(_shorten(item, available))
            break
    return separator.join([first] + list(reversed(recent)))


def window_content_sha256(turns: list[CanonicalTurn], budget: int = 50000) -> str:
    """Compute a stable SHA-256 fingerprint for a rendered Stage-1 turn window."""
    return hashlib.sha256(render_turns_with_budget(turns, budget).encode("utf-8")).hexdigest()


_L2_REL_PATH_RE = re.compile(r"^(runbooks|notes|rollouts|skills|rollout_summaries)/[A-Za-z0-9_./-]+\.md$")
_LINE_SUFFIX_RE = re.compile(r"(?:#L\d+(?:-L\d+)?|:\d+(?:-\d+)?)$")
_TRIMEMORY_CLI_RE = re.compile(r"(?<![.\w-])trimemory(?:\s|$|[\"'])")
_NON_READ_CMD_RE = re.compile(r"^\s*(?:sudo\s+|env\s+)?(?:rm|mv|cp|ls|stat|touch|chmod|ln|mkdir|rmdir)\b")
_READ_VERB_RE = re.compile(
    r"\b(?:cat|sed|head|tail|awk|bat|less|more|nl|open|python3?|node|rg|grep|read_text|readFileSync|read_file|view_file)\b"
)
_SHELL_MD_PATH_RE = re.compile(
    r"""(?:~|/)[^\s"'`()<>;&|,\\]+?\.md(?:#L\d+(?:-L\d+)?|:\d+(?:-\d+)?)?"""
)
_REL_MD_TOKEN_RE = re.compile(
    r"""(?<![A-Za-z0-9_./~:-])(?:\./|\.\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.md(?:#L\d+(?:-L\d+)?|:\d+(?:-\d+)?)?"""
)
_PY_HOME_JOIN_RE = re.compile(
    r"""Path\.home\(\)\s*(?:/\s*["']([^"']+)["']\s*)+"""
)
_PY_HOME_PART_RE = re.compile(r"""/\s*["']([^"']+)["']""")
_HEREDOC_OPEN_RE = re.compile(r"""<<(-?)\s*(?:'([^']+)'|"([^"]+)"|([A-Za-z0-9_]+))""")
_CD_ONLY_RE = re.compile(r"""^\s*cd\s+(.+?)\s*$""")
_JS_CMD_KEY_RE = re.compile(r"""(?:["']?(?:cmd|command|CommandLine)["']?)\s*:\s*([`"'])""")
_JS_WORKDIR_RE = re.compile(r"""(?:["']?(?:workdir|cwd|working_directory)["']?)\s*:\s*([`"'])([^`"']+)\1""")
_GIT_LOCAL_URL_RE = re.compile(r"""^\s*url\s*=\s*(.+?)\s*$""", re.MULTILINE)


def resolve_git_worktree_root(raw_path: str | Path) -> str:
    """Resolve a `.gemini/.../worktrees/...` or `.codex/worktrees/...` path back to its main git repo root."""
    raw = str(raw_path or "").strip()
    if not raw:
        return ""
    expanded = os.path.expanduser(raw)
    if not expanded.startswith("/"):
        return ""
    cur = Path(os.path.normpath(expanded))
    home_norm = os.path.normpath(str(Path.home()))
    for _ in range(12):
        cur_str = str(cur)
        if cur_str in ("/", home_norm) or cur.name == "worktrees":
            break
        dot_git = cur / ".git"
        try:
            is_git_file = dot_git.is_file()
            is_git_dir = (not is_git_file) and dot_git.is_dir()
        except OSError:
            is_git_file = is_git_dir = False
        if is_git_file:
            try:
                lines = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            gitdir_raw = ""
            for ln in lines:
                stripped = ln.strip()
                if stripped.lower().startswith("gitdir:"):
                    gitdir_raw = stripped.split(":", 1)[1].strip()
                    break
            if gitdir_raw:
                gitdir_path = Path(
                    os.path.normpath(
                        gitdir_raw if os.path.isabs(gitdir_raw) else str(cur / gitdir_raw)
                    )
                )
                commondir_file = gitdir_path / "commondir"
                try:
                    if commondir_file.is_file():
                        common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                        if common_raw:
                            common_git = Path(
                                os.path.normpath(
                                    common_raw
                                    if os.path.isabs(common_raw)
                                    else str(gitdir_path / common_raw)
                                )
                            )
                            if common_git.name == ".git" and common_git.parent != cur:
                                return str(common_git.parent)
                except OSError:
                    pass
                parts = gitdir_path.parts
                for idx in range(len(parts) - 2):
                    if parts[idx] == ".git" and parts[idx + 1] == "worktrees" and idx > 0:
                        main_repo = Path(*parts[:idx])
                        if main_repo != cur:
                            return str(main_repo)
        elif is_git_dir and "worktrees" in cur.parts:
            cfg_file = dot_git / "config"
            try:
                cfg_text = cfg_file.read_text(encoding="utf-8", errors="replace") if cfg_file.is_file() else ""
            except OSError:
                cfg_text = ""
            for match in _GIT_LOCAL_URL_RE.finditer(cfg_text):
                url_val = match.group(1).strip().strip("\"'")
                if url_val.startswith("file://"):
                    url_val = url_val[len("file://"):]
                url_exp = os.path.expanduser(url_val)
                if url_exp.startswith("/"):
                    cand = Path(os.path.normpath(url_exp))
                    if cand.name == ".git":
                        cand = cand.parent
                    try:
                        if (cand / ".git").exists() and cand != cur:
                            return str(cand)
                    except OSError:
                        continue
        if cur.parent == cur:
            break
        cur = cur.parent
    return ""


def memory_root_prefixes(memory_home: str | Path | None = None) -> tuple[str, ...]:
    """Return deduplicated normalized root paths (raw & resolved) for L2 path matching."""
    candidates: list[Path] = []
    if memory_home is not None and str(memory_home).strip():
        candidates.append(resolve_memory_home(memory_home))
    candidates.append(resolve_memory_home(None))
    candidates.append(Path.home() / ".trimemory")
    prefixes: list[str] = []
    seen: set[str] = set()
    for base in candidates:
        expanded = base.expanduser()
        raw_norm = os.path.normpath(str(expanded))
        if raw_norm not in seen:
            seen.add(raw_norm)
            prefixes.append(raw_norm)
        try:
            res_norm = os.path.normpath(str(expanded.resolve()))
        except OSError:
            res_norm = raw_norm
        if res_norm not in seen:
            seen.add(res_norm)
            prefixes.append(res_norm)
    return tuple(prefixes)


def normalize_recalled_l2_path(
    candidate: str,
    roots: tuple[str, ...],
    *,
    base_dir: str | Path | None = None,
) -> str | None:
    """Normalize an L2 Markdown file path under `roots` to its canonical relative path."""
    raw = (candidate or "").strip().strip("\"'`")
    if not raw:
        return None
    raw = _LINE_SUFFIX_RE.sub("", raw)
    expanded = os.path.expanduser(raw)
    if not expanded.startswith("/"):
        if base_dir is None or not str(base_dir).strip():
            return None
        base_exp = os.path.expanduser(str(base_dir).strip())
        if not base_exp.startswith("/"):
            return None
        expanded = os.path.join(base_exp, expanded)
    norm_cand = os.path.normpath(expanded)
    candidates = [norm_cand]
    try:
        p_obj = Path(norm_cand)
        parent_res = os.path.normpath(str(p_obj.parent.resolve() / p_obj.name))
        if parent_res not in candidates:
            candidates.append(parent_res)
    except OSError:
        pass
    rel = ""
    for cand in candidates:
        for root in roots:
            prefix = root.rstrip("/") + "/"
            if cand.startswith(prefix):
                rel = cand[len(prefix):]
                break
        if rel:
            break
    if not rel or not _L2_REL_PATH_RE.fullmatch(rel):
        return None
    if ".." in Path(rel).parts:
        return None
    if rel.startswith("skills/"):
        return "runbooks/" + rel[len("skills/"):]
    if rel.startswith("rollout_summaries/"):
        return "rollouts/" + rel[len("rollout_summaries/"):]
    return rel


def _read_js_quoted_literal(text: str, start_idx: int, quote: str) -> tuple[str, int]:
    """Read a JS string or template literal starting right after `quote`."""
    buf: list[str] = []
    i = start_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 < n:
                nxt = text[i + 1]
                escape_map = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "'": "'", "`": "`", "\\": "\\"}
                buf.append(escape_map.get(nxt, "\\" + nxt))
                i += 2
                continue
            buf.append(ch)
            i += 1
            continue
        if ch == quote:
            return "".join(buf), i + 1
        buf.append(ch)
        i += 1
    return "".join(buf), n


def _iter_shell_snippets(cmd_text: str, default_cwd: str) -> list[tuple[str, str]]:
    """Unwrap JSON tool dicts or Codex JS `exec_command({cmd: ...})` calls into shell scripts."""
    stripped = cmd_text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            wd = str(obj.get("workdir") or obj.get("cwd") or obj.get("working_directory") or default_cwd or "")
            raw_cmd = obj.get("cmd") if "cmd" in obj else (obj.get("command") if "command" in obj else obj.get("CommandLine"))
            if isinstance(raw_cmd, list):
                str_items = [str(x) for x in raw_cmd if isinstance(x, (str, int, float))]
                if len(str_items) >= 3 and Path(str_items[0]).name in ("sh", "bash", "zsh") and str_items[1] in ("-c", "-lc"):
                    return [(str_items[2], wd)]
                joined = " ".join(shlex.quote(x) for x in str_items)
                if joined:
                    return [(joined, wd)]
            elif isinstance(raw_cmd, str) and raw_cmd.strip():
                return [(raw_cmd, wd)]
    snippets: list[tuple[str, str]] = []
    pos = 0
    while True:
        match = _JS_CMD_KEY_RE.search(cmd_text, pos)
        if not match:
            break
        quote = match.group(1)
        literal, end_pos = _read_js_quoted_literal(cmd_text, match.end(), quote)
        window = cmd_text[max(0, match.start() - 160):min(len(cmd_text), end_pos + 240)]
        wd_match = _JS_WORKDIR_RE.search(window)
        wd = wd_match.group(2).strip() if wd_match else default_cwd
        if literal.strip():
            snippets.append((literal, wd))
        pos = max(end_pos, match.end() + 1)
    if snippets:
        # Keep raw outer text only when direct JS/Python readers exist outside exec_command literals.
        if "readFileSync" in cmd_text or "read_text" in cmd_text:
            snippets.append((cmd_text, default_cwd))
        return snippets
    return [(cmd_text, default_cwd)]


def _split_shell_commands(script: str) -> list[str]:
    """Split a shell script on unquoted `;`, `|`, `&&`, `||`, or newline while keeping quotes and heredocs intact."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    in_backtick = False
    heredoc_delim = ""
    heredoc_strip_tabs = False
    i = 0
    n = len(script)

    def flush() -> None:
        seg = "".join(buf).strip()
        buf.clear()
        if seg:
            segments.append(seg)

    while i < n:
        ch = script[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(script[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(script[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == "`":
                in_backtick = False
            i += 1
            continue

        if ch == "\\":
            if i + 1 < n:
                if script[i + 1] == "\n":
                    buf.append(" ")
                else:
                    buf.append(ch)
                    buf.append(script[i + 1])
                i += 2
                continue
            buf.append(ch)
            i += 1
            continue

        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            buf.append(ch)
            i += 1
            continue

        if ch == "<" and i + 1 < n and script[i + 1] == "<" and (i + 2 >= n or script[i + 2] != "<"):
            hd_match = _HEREDOC_OPEN_RE.match(script, i)
            if hd_match:
                heredoc_strip_tabs = hd_match.group(1) == "-"
                heredoc_delim = hd_match.group(2) or hd_match.group(3) or hd_match.group(4) or ""
                buf.append(hd_match.group(0))
                i = hd_match.end()
                continue

        if ch == "\n":
            if heredoc_delim:
                buf.append("\n")
                i += 1
                while i < n:
                    line_end = script.find("\n", i)
                    if line_end < 0:
                        line = script[i:]
                        next_i = n
                    else:
                        line = script[i:line_end]
                        next_i = line_end + 1
                    buf.append(line)
                    if line_end >= 0:
                        buf.append("\n")
                    check_line = line.rstrip("\r")
                    if heredoc_strip_tabs:
                        check_line = check_line.lstrip("\t")
                    i = next_i
                    if check_line == heredoc_delim:
                        heredoc_delim = ""
                        heredoc_strip_tabs = False
                        break
                flush()
                continue
            flush()
            i += 1
            continue

        if ch == ";" and not heredoc_delim:
            flush()
            i += 1
            continue
        if ch == "&" and i + 1 < n and script[i + 1] == "&" and not heredoc_delim:
            flush()
            i += 2
            continue
        if ch == "|" and not heredoc_delim:
            flush()
            i += 2 if (i + 1 < n and script[i + 1] == "|") else 1
            continue

        buf.append(ch)
        i += 1

    flush()
    return segments


def _update_cwd_from_cd_segment(seg: str, current_cwd: str) -> str | None:
    match = _CD_ONLY_RE.match(seg)
    if not match:
        return None
    try:
        tokens = shlex.split(match.group(1))
    except ValueError:
        tokens = [match.group(1).strip().strip("\"'")]
    target = ""
    for tok in tokens:
        if tok == "--":
            continue
        if tok.startswith("-"):
            continue
        target = tok
        break
    if not target or target == "-":
        return None
    expanded = os.path.expanduser(target)
    if os.path.isabs(expanded):
        return os.path.normpath(expanded)
    if current_cwd:
        base_exp = os.path.expanduser(current_cwd)
        if os.path.isabs(base_exp):
            return os.path.normpath(os.path.join(base_exp, expanded))
    return None


def extract_shell_recalled_l2_files(
    cmd_text: str,
    roots: tuple[str, ...],
    *,
    default_cwd: str = "",
) -> list[str]:
    """Extract canonical L2 Markdown paths read via shell or JS exec commands."""
    if not cmd_text or ".md" not in cmd_text or not roots:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for script, snippet_cwd in _iter_shell_snippets(cmd_text, default_cwd):
        current_cwd = snippet_cwd
        for seg in _split_shell_commands(script):
            next_cwd = _update_cwd_from_cd_segment(seg, current_cwd)
            if next_cwd is not None:
                current_cwd = next_cwd
                continue
            if ".md" not in seg:
                continue
            if _TRIMEMORY_CLI_RE.search(seg):
                continue
            if _NON_READ_CMD_RE.search(seg):
                continue
            if not _READ_VERB_RE.search(seg):
                continue
            unquoted_seg = seg.replace('\\"', '"').replace("\\'", "'")
            candidates: list[str] = list(_SHELL_MD_PATH_RE.findall(unquoted_seg))
            for py_match in _PY_HOME_JOIN_RE.finditer(unquoted_seg):
                parts = _PY_HOME_PART_RE.findall(py_match.group(0))
                if parts:
                    candidates.append(str(Path.home().joinpath(*parts)))
            if current_cwd:
                candidates.extend(_REL_MD_TOKEN_RE.findall(unquoted_seg))
            for cand in candidates:
                rel = normalize_recalled_l2_path(cand, roots, base_dir=current_cwd)
                if rel and rel not in seen:
                    seen.add(rel)
                    found.append(rel)
    return found


def parse_timestamp(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 100_000_000_000 else float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc).timestamp() if parsed.tzinfo is None else parsed.timestamp()
        except ValueError:
            pass
    return 0.0


def is_after_unignore(timestamp: float, unignored_at: float) -> bool:
    # Missing timestamps must not allow an explicit privacy opt-out to be missed.
    return not timestamp or timestamp > unignored_at


def iter_jsonl(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                obj = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(obj, dict):
                yield obj


class SessionAdapter(ABC):
    name: str

    def __init__(self, config: AppConfig):
        self.config = config

    @abstractmethod
    def discover_files(self) -> list[tuple[str, Path, float]]:
        raise NotImplementedError

    @abstractmethod
    def parse_session(self, path: Path, *, unignored_at: float = 0.0) -> CanonicalSession:
        raise NotImplementedError

    def find_session_file(self, session_key: str) -> Path | None:
        return None


_ADAPTERS: dict[str, type[SessionAdapter]] = {}


def register_adapter(adapter: type[SessionAdapter]) -> type[SessionAdapter]:
    _ADAPTERS[adapter.name] = adapter
    return adapter


def get_adapter(name: str, config: AppConfig) -> SessionAdapter:
    try:
        cls = _ADAPTERS[name]
    except KeyError as exc:
        raise ValueError("Unknown session adapter: " + name) from exc
    return cls(config)


def list_adapters() -> list[str]:
    return sorted(_ADAPTERS)
