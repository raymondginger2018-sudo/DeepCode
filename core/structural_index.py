"""Deterministic structural code index: source tree -> catalog.sqlite (hint only).

Adapted from Mantis ``reference/core/structural_index.py`` (Apache-2.0) design
contract, trimmed for DEEPCODE: no tree-sitter dependency, Python via ``ast``
and other languages via a conservative regex extractor (degraded, flagged in
coverage as ``parsed_regex``).

Design rules (same order as Mantis):

1. Fail safe. Build never raises: unparseable source, unreadable files, bad
   state dir all degrade to an empty or partial index with the reason
   recorded.
2. The index is a HINT. It ranks and narrows reading; it never decides
   membership. "No callers" means "no indexed callers".
3. Read-only on the target: symlinks are skipped, files are size-capped, all
   writes land in the state directory (default
   ``~/.deepcode/structural_index/<root-hash>/``; override with
   ``DEEPCODE_STRUCTURAL_INDEX_DIR`` or ``state_dir=``).
4. Reuse on snapshot match: rebuilding the same root with the same snapshot id
   (``deepcode_security.audit_ranking.compute_snapshot_id``) reuses the published index;
   changed files are re-extracted per content-addressed unit cache.

On-disk contract: ``catalog.sqlite`` (tables: schema_meta, symbols, call_edges,
function_boundaries, coverage) + ``units/<tag>-<lang>-<sha>.json`` cache +
``manifest.json`` written LAST as the atomic commit point.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from core.snapshot_id import compute_snapshot_id

SCHEMA_VERSION = 1
STATE_FORMAT = 1
EXTRACTOR_TAG = "pyast1-regex1"
EXTRACTOR_NAME = "python-ast+regex"

MAX_INDEX_FILES = 10_000
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_SYMBOLS_PER_UNIT = 2_000
MAX_CALLS_PER_UNIT = 5_000
MAX_SIGNATURE_CHARS = 200
MAX_WARNINGS = 50

_PRUNE_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".deepcode",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".idea",
        ".vscode",
        "site-packages",
    }
)

_LANG_BY_EXT = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".cs": "csharp",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".rs": "rust",
    ".rb": "ruby",
    ".php": "php",
    ".swift": "swift",
    ".scala": "scala",
}

_KEYWORDS = frozenset(
    {
        "if", "else", "elif", "for", "while", "do", "switch", "case", "catch",
        "return", "sizeof", "typeof", "new", "delete", "throw", "with", "when",
        "function", "def", "class", "struct", "enum", "interface", "trait",
        "import", "from", "package", "using", "include", "define", "typedef",
        "public", "private", "protected", "static", "final", "abstract",
        "async", "await", "yield", "lambda", "fn", "func", "fun", "match",
        "try", "except", "finally", "raise", "assert", "print", "super",
        "and", "or", "not", "in", "is", "as", "const", "let", "var",
    }
)

_CATALOG_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS symbols (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    qualified_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    language TEXT NOT NULL,
    file_path TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    signature TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS call_edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller_id TEXT NOT NULL,
    callee_id TEXT,
    callee_name TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS function_boundaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    parent_symbol TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coverage (
    file_path TEXT PRIMARY KEY,
    language TEXT NOT NULL,
    status TEXT NOT NULL,
    symbol_count INTEGER NOT NULL,
    content_sha TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_qualified ON symbols(qualified_name);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_path, start_line);
CREATE INDEX IF NOT EXISTS idx_edges_caller ON call_edges(caller_id);
CREATE INDEX IF NOT EXISTS idx_edges_callee ON call_edges(callee_id);
CREATE INDEX IF NOT EXISTS idx_edges_callee_name ON call_edges(callee_name);
CREATE INDEX IF NOT EXISTS idx_boundaries_file ON function_boundaries(file_path, start_line, end_line);
"""


# ---------------------------------------------------------------------------
# unit extraction (path-agnostic; rel path is applied at catalog build time)
# ---------------------------------------------------------------------------

_CALL_RE = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)\s*\(")
_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*")


def _signature_line(lines: list[str], lineno: int, fallback: str) -> str:
    if 1 <= lineno <= len(lines):
        text = lines[lineno - 1].strip()
        if text:
            return text[:MAX_SIGNATURE_CHARS]
    return fallback[:MAX_SIGNATURE_CHARS]


def _collect_py_calls(node: ast.AST, sym_index: int, calls: list[dict[str, Any]], limit: int) -> None:
    """Collect calls inside ``node`` without descending into nested scopes."""

    stack = [node]
    while stack and len(calls) < limit:
        cur = stack.pop()
        for child in ast.iter_child_nodes(cur):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(child, ast.Call):
                fn = child.func
                if isinstance(fn, ast.Name):
                    cname = fn.id
                elif isinstance(fn, ast.Attribute):
                    cname = fn.attr
                else:
                    cname = ""
                if cname and cname not in _KEYWORDS:
                    calls.append(
                        {
                            "symbol_index": sym_index,
                            "callee_name": cname,
                            "line": int(getattr(child, "lineno", 0) or 0),
                        }
                    )
            stack.append(child)


def _extract_python(rel: str, text: str) -> dict[str, Any]:
    lines = text.splitlines()
    symbols: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    tree = ast.parse(text, filename=rel)

    def add_symbol(node: ast.AST, name: str, qual: str, kind: str, parent: str) -> int:
        start = int(getattr(node, "lineno", 0) or 0)
        end = int(getattr(node, "end_lineno", 0) or start)
        symbols.append(
            {
                "name": name,
                "qualified_name": qual,
                "kind": kind,
                "start_line": start,
                "end_line": end,
                "signature": _signature_line(lines, start, name),
                "parent": parent,
            }
        )
        return len(symbols) - 1

    def visit_body(body: list[ast.stmt], prefix: str, parent_kind: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                if len(symbols) >= MAX_SYMBOLS_PER_UNIT:
                    return
                qual = f"{prefix}.{node.name}" if prefix else node.name
                add_symbol(node, node.name, qual, "class", prefix)
                visit_body(node.body, qual, "class")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if len(symbols) >= MAX_SYMBOLS_PER_UNIT:
                    return
                qual = f"{prefix}.{node.name}" if prefix else node.name
                kind = "method" if parent_kind == "class" else "function"
                idx = add_symbol(node, node.name, qual, kind, prefix)
                _collect_py_calls(node, idx, calls, MAX_CALLS_PER_UNIT)
                visit_body(node.body, qual, "function")

    visit_body(tree.body, "", "module")
    return {"language": "python", "status": "parsed", "reason": "", "symbols": symbols, "calls": calls}


# --- regex extractor for non-Python languages (degraded hint quality) ------

# (regex, kind) — group 1 must be the symbol name.
_REGEX_SYMBOL_PATTERNS: dict[str, list[tuple[re.Pattern[str], str]]] = {
    "javascript": [
        (re.compile(r"(?:^|\n)[ \t]*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(", re.MULTILINE), "function"),
        (re.compile(r"(?:^|\n)[ \t]*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)", re.MULTILINE), "class"),
        (re.compile(r"(?:^|\n)[ \t]*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function\b|\()", re.MULTILINE), "function"),
    ],
    "go": [
        (re.compile(r"(?:^|\n)[ \t]*func\s+(?:\([^)\n]*\)\s*)?([A-Za-z_]\w*)\s*[\[(]", re.MULTILINE), "function"),
        (re.compile(r"(?:^|\n)[ \t]*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b", re.MULTILINE), "class"),
    ],
    "java": [
        (
            re.compile(
                r"(?:^|\n)[ \t]*(?:(?:public|private|protected|static|final|abstract|synchronized|native|default|strictfp)\s+)*"
                r"(?:<[^>\n]+>\s+)?[A-Za-z_][\w<>\[\],.\s]*?\s+([A-Za-z_]\w*)\s*\([^;{}\n]*\)\s*"
                r"(?:throws\s+[\w.,\s]+)?\{",
                re.MULTILINE,
            ),
            "method",
        ),
        (
            re.compile(
                r"(?:^|\n)[ \t]*(?:public|private|protected)\s+([A-Z]\w*)\s*\([^;{}\n]*\)\s*"
                r"(?:throws\s+[\w.,\s]+)?\{",
                re.MULTILINE,
            ),
            "method",
        ),
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:public|private|protected|static|final|abstract)\s+)*(?:class|interface|enum|record)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
    "kotlin": [
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:public|private|protected|internal|override|open|suspend|inline|tailrec)\s+)*fun\s+(?:<[^>]+>\s+)?(?:[A-Za-z_][\w.]*\.)?([A-Za-z_]\w*)\s*\(", re.MULTILINE), "function"),
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:public|private|protected|internal|open|abstract|data|sealed)\s+)*(?:class|object|interface)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
    "csharp": [
        (
            re.compile(
                r"(?:^|\n)[ \t]*(?:(?:public|private|protected|internal|static|virtual|override|abstract|async|sealed|extern|unsafe|partial)\s+)*"
                r"[\w<>\[\],.?]+\s+([A-Za-z_]\w*)\s*(?:<[^>\n]*>)?\s*\([^;{}\n]*\)\s*(?:where\s+[^{]+)?\{",
                re.MULTILINE,
            ),
            "method",
        ),
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:public|private|protected|internal|static|abstract|sealed|partial)\s+)*(?:class|struct|interface|enum|record)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
    "c": [
        (
            re.compile(
                r"(?:^|\n)[ \t]*(?:(?:static|inline|extern|const|unsigned|signed|struct\s+)\s+)*"
                r"[\w*]+(?:\s+[\w*]+)*\s+\*?\s*([A-Za-z_]\w*)\s*\([^;{}\n]*\)\s*\{",
                re.MULTILINE,
            ),
            "function",
        ),
        (re.compile(r"(?:^|\n)[ \t]*(?:typedef\s+)?(?:struct|enum|union)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
    "cpp": [
        (
            re.compile(
                r"(?:^|\n)[ \t]*(?:(?:static|inline|extern|virtual|constexpr|explicit|override|final|const|unsigned|signed|template\s*<[^>\n]*>)\s+)*"
                r"[\w:<>*&~]+(?:\s+[\w:<>*&~]+)*\s+([A-Za-z_~]\w*(?:::\w+)*)\s*\([^;{}\n]*\)\s*(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?\{",
                re.MULTILINE,
            ),
            "function",
        ),
        (re.compile(r"(?:^|\n)[ \t]*(?:class|struct|enum(?:\s+class)?|union)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
    "rust": [
        (re.compile(r"(?:^|\n)[ \t]*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?fn\s+([A-Za-z_]\w*)", re.MULTILINE), "function"),
        (re.compile(r"(?:^|\n)[ \t]*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
    "ruby": [
        (re.compile(r"(?:^|\n)[ \t]*def\s+(?:self\.)?([A-Za-z_]\w*[?!]?)", re.MULTILINE), "function"),
        (re.compile(r"(?:^|\n)[ \t]*(?:class|module)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
    "php": [
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:public|private|protected|static|abstract|final)\s+)*function\s+&?\s*([A-Za-z_]\w*)\s*\(", re.MULTILINE), "function"),
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:abstract|final)\s+)?(?:class|interface|trait|enum)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
    "swift": [
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:public|private|internal|fileprivate|open|static|class|override|mutating|async)\s+)*func\s+([A-Za-z_]\w*)\s*[<(]", re.MULTILINE), "function"),
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:public|private|internal|fileprivate|open|final)\s+)*(?:class|struct|enum|protocol|extension)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
    "scala": [
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:override|private|protected|final|implicit)\s+)*def\s+([A-Za-z_]\w*)", re.MULTILINE), "function"),
        (re.compile(r"(?:^|\n)[ \t]*(?:(?:abstract|sealed|case|final|private|protected)\s+)*(?:class|object|trait)\s+([A-Za-z_]\w*)", re.MULTILINE), "class"),
    ],
}
_REGEX_SYMBOL_PATTERNS["typescript"] = _REGEX_SYMBOL_PATTERNS["javascript"]


def _brace_end_line(text: str, open_idx: int) -> int | None:
    """Line number of the ``}`` matching the ``{`` at ``open_idx`` (or None)."""

    depth = 0
    i = open_idx
    n = len(text)
    line = text.count("\n", 0, open_idx) + 1
    in_line_comment = False
    in_block_comment = False
    quote = ""
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "\n":
            line += 1
            in_line_comment = False
            i += 1
            continue
        if in_line_comment:
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return line
        i += 1
    return None


def _extract_regex(rel: str, text: str, language: str) -> dict[str, Any]:
    lines = text.splitlines()
    patterns = _REGEX_SYMBOL_PATTERNS.get(language, [])
    symbols: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for pattern, kind in patterns:
        for m in pattern.finditer(text):
            if len(symbols) >= MAX_SYMBOLS_PER_UNIT:
                break
            name = m.group(1)
            if not name or name in _KEYWORDS:
                continue
            start_char = m.start(1)
            start_line = text.count("\n", 0, start_char) + 1
            key = (name, start_line)
            if key in seen:
                continue
            seen.add(key)
            end_line = start_line
            if kind != "class":
                brace = text.find("{", m.end() - 1, min(len(text), m.end() + 400))
                if brace != -1:
                    found = _brace_end_line(text, brace)
                    if found is not None and found >= start_line:
                        end_line = found
            symbols.append(
                {
                    "name": name,
                    "qualified_name": name,
                    "kind": kind,
                    "start_line": start_line,
                    "end_line": end_line,
                    "signature": _signature_line(lines, start_line, name),
                    "parent": "",
                }
            )
    # attribute calls to the innermost symbol whose range contains the call
    ranges: list[tuple[int, int, int]] = []
    ordered = sorted(range(len(symbols)), key=lambda i: symbols[i]["start_line"])
    for pos, idx in enumerate(ordered):
        sym = symbols[idx]
        end = sym["end_line"]
        if end <= sym["start_line"]:
            nxt = symbols[ordered[pos + 1]]["start_line"] if pos + 1 < len(ordered) else len(lines) + 1
            end = max(sym["start_line"], nxt - 1)
        ranges.append((sym["start_line"], end, idx))
    calls: list[dict[str, Any]] = []
    for cm in _CALL_RE.finditer(text):
        if len(calls) >= MAX_CALLS_PER_UNIT:
            break
        cname = cm.group(1)
        if cname in _KEYWORDS:
            continue
        cline = text.count("\n", 0, cm.start(1)) + 1
        if (cname, cline) in seen:
            continue  # declaration line, not a call
        if 1 <= cline <= len(lines):
            stripped = lines[cline - 1].lstrip()
            if stripped.startswith(("//", "/*", "*", "#")) and not stripped.startswith(("#include", "#define")):
                continue
        best: tuple[int, int] | None = None
        for start, end, idx in ranges:
            if start <= cline <= end:
                span = end - start
                if best is None or span < best[0]:
                    best = (span, idx)
        if best is not None:
            calls.append({"symbol_index": best[1], "callee_name": cname, "line": cline})
    return {"language": language, "status": "parsed_regex", "reason": "", "symbols": symbols, "calls": calls}


def extract_unit(rel: str, text: str, language: str) -> dict[str, Any]:
    """Extract symbols + calls for one source file. Never raises."""

    try:
        if language == "python":
            return _extract_python(rel, text)
        return _extract_regex(rel, text, language)
    except SyntaxError as exc:
        return {"language": language, "status": "failed_parse", "reason": f"syntax error: {exc}", "symbols": [], "calls": []}
    except Exception as exc:  # noqa: BLE001 - fail safe: degrade, never block the build
        return {"language": language, "status": "failed_parse", "reason": f"{type(exc).__name__}: {exc}", "symbols": [], "calls": []}


# ---------------------------------------------------------------------------
# state directory / filesystem enumeration
# ---------------------------------------------------------------------------


def default_state_dir(root: str | os.PathLike[str]) -> Path:
    base_env = os.environ.get("DEEPCODE_STRUCTURAL_INDEX_DIR", "").strip()
    base = Path(base_env) if base_env else Path.home() / ".deepcode" / "structural_index"
    key = hashlib.sha1(os.path.normcase(str(Path(root).resolve())).encode("utf-8", "replace")).hexdigest()[:12]
    return base / key


def _resolve_state_dir(root: Path, state_dir: str | os.PathLike[str] | None) -> Path:
    return Path(state_dir) if state_dir else default_state_dir(root)


def _language_for(rel: str) -> str | None:
    return _LANG_BY_EXT.get(Path(rel).suffix.lower())


def _enumerate_files(root: Path, max_files: int) -> tuple[list[str], list[dict[str, str]], bool]:
    """Return (source rel paths, skipped entries, truncated)."""

    found: list[str] = []
    skipped: list[dict[str, str]] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _PRUNE_DIRS and not os.path.islink(os.path.join(dirpath, d)))
        for fname in sorted(filenames):
            full = os.path.join(dirpath, fname)
            rel = Path(full).relative_to(root).as_posix()
            if os.path.islink(full):
                skipped.append({"file": rel, "status": "skipped_symlink", "reason": "symlink not followed"})
                continue
            if _language_for(rel) is None:
                continue
            if len(found) >= max_files:
                truncated = True
                continue
            found.append(rel)
    return found, skipped, truncated


def _read_source(root: Path, rel: str, max_bytes: int) -> tuple[bytes | None, dict[str, str]]:
    full = root / rel
    try:
        st = os.lstat(full)
    except OSError as exc:
        return None, {"status": "skipped_unreadable", "reason": f"stat failed: {exc}"}
    if os.path.islink(full):
        return None, {"status": "skipped_symlink", "reason": "symlink not followed"}
    if not os.path.isfile(full):
        return None, {"status": "skipped_unreadable", "reason": "not a regular file"}
    if st.st_size > max_bytes:
        return None, {"status": "skipped_large", "reason": f"file exceeds {max_bytes} bytes"}
    try:
        with open(full, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError as exc:
        return None, {"status": "skipped_unreadable", "reason": f"read failed: {exc}"}
    if len(data) > max_bytes:
        return None, {"status": "skipped_large", "reason": f"file exceeds {max_bytes} bytes"}
    if b"\x00" in data[:4096]:
        return None, {"status": "skipped_binary", "reason": "embedded NUL byte"}
    return data, {"status": "ok", "reason": ""}


def _symbol_id(language: str, rel: str, qualified: str, start_line: int, signature: str) -> str:
    raw = f"{language}\x00{rel}\x00{qualified}\x00{start_line}\x00{signature}".encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()[:16]


def _unit_cache_path(state: Path, language: str, sha: str) -> Path:
    return state / "units" / f"{EXTRACTOR_TAG}-{language}-{sha[:24]}.json"


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.parent / f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_manifest(state: Path) -> dict[str, Any] | None:
    try:
        with open(state / "manifest.json", "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _commit_manifest(state: Path, manifest: dict[str, Any]) -> None:
    """The manifest is the atomic commit point: unique tmp, renamed last."""

    _atomic_write_text(state / "manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


def _write_catalog(
    state: Path,
    units_by_file: dict[str, dict[str, Any]],
    coverage_rows: list[tuple[str, str, str, int, str, str]],
    snapshot_id: str,
) -> tuple[int, int, int, int]:
    """Rebuild catalog.sqlite in full from the per-file units, atomically."""

    # relocate path-agnostic units onto rel paths and assign stable ids
    symbols_by_id: dict[str, dict[str, Any]] = {}
    file_symbol_ids: dict[str, list[str]] = {}
    name_to_ids: dict[str, list[str]] = {}
    boundaries: list[tuple[str, str, int, int, str]] = []
    raw_edges: list[tuple[str, str, str, int]] = []  # caller_id, callee_name, file, line

    for rel in sorted(units_by_file):
        unit = units_by_file[rel]
        language = unit["language"]
        ids: list[str] = []
        for sym in unit.get("symbols", []):
            sid = _symbol_id(language, rel, sym["qualified_name"], int(sym["start_line"]), sym["signature"])
            if sid in symbols_by_id:
                ids.append(sid)
                continue
            record = {
                "id": sid,
                "name": sym["name"],
                "qualified_name": sym["qualified_name"],
                "kind": sym["kind"],
                "language": language,
                "file_path": rel,
                "start_line": int(sym["start_line"]),
                "end_line": int(sym["end_line"]),
                "signature": sym["signature"],
            }
            symbols_by_id[sid] = record
            ids.append(sid)
            name_to_ids.setdefault(record["name"], []).append(sid)
            if record["kind"] in ("function", "method"):
                boundaries.append((sid, rel, record["start_line"], record["end_line"], sym.get("parent", "")))
        file_symbol_ids[rel] = ids
        for call in unit.get("calls", []):
            idx = int(call.get("symbol_index", -1))
            if 0 <= idx < len(ids):
                raw_edges.append((ids[idx], call["callee_name"], rel, int(call.get("line", 0))))

    resolved_count = 0
    tmp_catalog = state / f"catalog.{os.getpid()}.{uuid.uuid4().hex}.sqlite.tmp"
    conn = sqlite3.connect(str(tmp_catalog))
    try:
        conn.executescript(_CATALOG_DDL)
        conn.executemany(
            "INSERT INTO schema_meta(key, value) VALUES (?, ?)",
            [
                ("schema_version", str(SCHEMA_VERSION)),
                ("extractor", f"{EXTRACTOR_NAME}/{EXTRACTOR_TAG}"),
                ("snapshot_id", snapshot_id),
                ("hint_only", "true"),
            ],
        )
        conn.executemany(
            "INSERT INTO symbols(id, name, qualified_name, kind, language, file_path, start_line, end_line, signature)"
            " VALUES (:id, :name, :qualified_name, :kind, :language, :file_path, :start_line, :end_line, :signature)",
            list(symbols_by_id.values()),
        )
        edge_rows = []
        for caller_id, callee_name, rel, line in raw_edges:
            candidates = name_to_ids.get(callee_name, [])
            callee_id: str | None = None
            if len(candidates) == 1:
                callee_id = candidates[0]
            elif candidates:
                same_file = [c for c in candidates if symbols_by_id[c]["file_path"] == rel]
                if len(same_file) == 1:
                    callee_id = same_file[0]
            if callee_id is not None:
                resolved_count += 1
            edge_rows.append((caller_id, callee_id, callee_name, rel, line))
        conn.executemany(
            "INSERT INTO call_edges(caller_id, callee_id, callee_name, file_path, line) VALUES (?, ?, ?, ?, ?)",
            edge_rows,
        )
        conn.executemany(
            "INSERT INTO function_boundaries(symbol_id, file_path, start_line, end_line, parent_symbol) VALUES (?, ?, ?, ?, ?)",
            boundaries,
        )
        conn.executemany(
            "INSERT INTO coverage(file_path, language, status, symbol_count, content_sha, reason) VALUES (?, ?, ?, ?, ?, ?)",
            coverage_rows,
        )
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp_catalog, state / "catalog.sqlite")
    return len(symbols_by_id), len(edge_rows), resolved_count, len(boundaries)


def build_index(
    root: str | os.PathLike[str],
    state_dir: str | os.PathLike[str] | None = None,
    *,
    snapshot_id: str | None = None,
    max_files: int = MAX_INDEX_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
) -> dict[str, Any]:
    """Build or reuse ``catalog.sqlite`` for ``root``. Never raises.

    Returns the manifest dict. ``status`` is ``complete`` (everything parsed),
    ``partial`` (some files skipped/failed/truncated) or ``empty`` (nothing
    indexed). Only the last case is an error for consumers, and even then
    consumers must fall back to direct file reads.
    """

    root_path = Path(root).resolve()
    state = _resolve_state_dir(root_path, state_dir)
    try:
        state.mkdir(parents=True, exist_ok=True)
        snap = snapshot_id or compute_snapshot_id(root_path)
        existing = _read_manifest(state)
        if (
            existing
            and existing.get("state_format") == STATE_FORMAT
            and existing.get("extractor") == f"{EXTRACTOR_NAME}/{EXTRACTOR_TAG}"
            and existing.get("snapshot_id") == snap
            and existing.get("status") in ("complete", "partial")
            and (state / "catalog.sqlite").is_file()
        ):
            reused = dict(existing)
            reused["reused"] = True
            reused["state_dir"] = str(state)
            return reused

        files, skipped, truncated = _enumerate_files(root_path, max_files)
        prev_files = (existing or {}).get("files", {}) if isinstance((existing or {}).get("files"), dict) else {}
        warnings: list[str] = []
        units_by_file: dict[str, dict[str, Any]] = {}
        coverage_rows: list[tuple[str, str, str, int, str, str]] = []
        file_meta: dict[str, dict[str, Any]] = {}
        coverage_counts: dict[str, int] = {}

        def add_coverage(rel: str, language: str, status: str, count: int, sha: str, reason: str) -> None:
            coverage_rows.append((rel, language, status, count, sha, reason))
            coverage_counts[status] = coverage_counts.get(status, 0) + 1
            if status not in ("parsed", "parsed_regex") and len(warnings) < MAX_WARNINGS:
                warnings.append(f"{rel}: {status}: {reason}")

        for rel in files:
            language = _language_for(rel) or ""
            data, read_info = _read_source(root_path, rel, max_file_bytes)
            if data is None:
                add_coverage(rel, language, read_info["status"], 0, "", read_info["reason"])
                file_meta[rel] = {"language": language, "status": read_info["status"], "sha": "", "reason": read_info["reason"]}
                continue
            sha = hashlib.sha256(data).hexdigest()
            unit: dict[str, Any] | None = None
            prev = prev_files.get(rel) if isinstance(prev_files.get(rel), dict) else None
            cache_path = _unit_cache_path(state, language, sha)
            if cache_path.is_file():
                try:
                    unit = json.loads(cache_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    unit = None
            elif prev is not None and prev.get("sha") == sha and prev.get("status") in ("parsed", "parsed_regex"):
                # same content as previous build but cache file vanished: re-extract
                unit = None
            if unit is None or not isinstance(unit, dict) or unit.get("language") != language:
                text = data.decode("utf-8", errors="replace")
                unit = extract_unit(rel, text, language)
                (state / "units").mkdir(parents=True, exist_ok=True)
                _atomic_write_text(cache_path, json.dumps(unit, ensure_ascii=False))
            status = str(unit.get("status") or "failed_parse")
            if status in ("parsed", "parsed_regex"):
                units_by_file[rel] = unit
            count = len(unit.get("symbols", []))
            reason = str(unit.get("reason") or "")
            add_coverage(rel, language, status, count, sha, reason)
            file_meta[rel] = {"language": language, "status": status, "sha": sha, "reason": reason}

        for entry in skipped:
            lang = _language_for(entry["file"]) or ""
            add_coverage(entry["file"], lang, entry["status"], 0, "", entry["reason"])
            file_meta[entry["file"]] = {"language": lang, "status": entry["status"], "sha": "", "reason": entry["reason"]}

        if truncated and len(warnings) < MAX_WARNINGS:
            warnings.append(f"file budget reached: indexed the first {max_files} source files only")
        # drop files that no longer exist from the coverage rows? covered by rebuild.
        n_symbols, n_edges, n_resolved, n_boundaries = _write_catalog(state, units_by_file, coverage_rows, snap)

        indexed = len(units_by_file)
        ok_files = coverage_counts.get("parsed", 0) + coverage_counts.get("parsed_regex", 0)
        if indexed == 0:
            status = "empty"
        elif ok_files == len(file_meta) and not truncated:
            status = "complete"
        else:
            status = "partial"
        manifest: dict[str, Any] = {
            "state_format": STATE_FORMAT,
            "schema_version": SCHEMA_VERSION,
            "extractor": f"{EXTRACTOR_NAME}/{EXTRACTOR_TAG}",
            "snapshot_id": snap,
            "status": status,
            "hint_only": True,
            "files_indexed": indexed,
            "files_total": len(file_meta),
            "truncated": bool(truncated),
            "counts": {
                "files": len(file_meta),
                "symbols": n_symbols,
                "call_edges": n_edges,
                "resolved_call_edges": n_resolved,
                "boundaries": n_boundaries,
            },
            "coverage": coverage_counts,
            "files": file_meta,
            "warnings": warnings,
            "built_at": time.time(),
        }
        _commit_manifest(state, manifest)
        out = dict(manifest)
        out["reused"] = False
        out["state_dir"] = str(state)
        return out
    except Exception as exc:  # noqa: BLE001 - fail safe: an index is a hint, never a blocker
        manifest = {
            "state_format": STATE_FORMAT,
            "schema_version": SCHEMA_VERSION,
            "extractor": f"{EXTRACTOR_NAME}/{EXTRACTOR_TAG}",
            "snapshot_id": snapshot_id or "",
            "status": "empty",
            "hint_only": True,
            "files_indexed": 0,
            "files_total": 0,
            "truncated": False,
            "counts": {"files": 0, "symbols": 0, "call_edges": 0, "resolved_call_edges": 0, "boundaries": 0},
            "coverage": {},
            "files": {},
            "warnings": [f"build failed: {type(exc).__name__}: {exc}"],
            "error": f"{type(exc).__name__}: {exc}",
            "built_at": time.time(),
        }
        try:
            _commit_manifest(state, manifest)
        except OSError:
            pass
        out = dict(manifest)
        out["reused"] = False
        out["state_dir"] = str(state)
        return out


# ---------------------------------------------------------------------------
# query surface (hint only)
# ---------------------------------------------------------------------------


class StructuralIndex:
    """Read-only accessor over a built catalog. All answers are hints."""

    def __init__(self, state_dir: str | os.PathLike[str]):
        self.state = Path(state_dir)
        self.catalog = self.state / "catalog.sqlite"
        self.manifest: dict[str, Any] = _read_manifest(self.state) or {}

    @classmethod
    def open(
        cls,
        root: str | os.PathLike[str] | None = None,
        *,
        state_dir: str | os.PathLike[str] | None = None,
    ) -> StructuralIndex:
        if state_dir is None:
            if root is None:
                raise ValueError("StructuralIndex.open needs root or state_dir")
            state_dir = default_state_dir(root)
        return cls(state_dir)

    @property
    def status(self) -> str:
        if self.manifest.get("status") in ("complete", "partial"):
            return str(self.manifest["status"])
        if not self.catalog.is_file():
            return "unavailable"
        return "empty"

    @property
    def snapshot_id(self) -> str:
        return str(self.manifest.get("snapshot_id") or "")

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        if not self.catalog.is_file():
            return []
        try:
            conn = sqlite3.connect(str(self.catalog))
            conn.row_factory = sqlite3.Row
        except sqlite3.Error:
            return []
        try:
            rows = conn.execute(sql, params).fetchall()
            return list(rows)
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    @staticmethod
    def _sym_dict(row: sqlite3.Row) -> dict[str, Any]:
        return dict(row)

    def find_symbol(
        self,
        name: str,
        *,
        kind: str | None = None,
        file_path: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if not name:
            return []
        sql = (
            "SELECT id, name, qualified_name, kind, language, file_path, start_line, end_line, signature"
            " FROM symbols WHERE (name = ? OR qualified_name = ? OR qualified_name LIKE ?)"
        )
        params: list[Any] = [name, name, f"%.{name}"]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        if file_path:
            sql += " AND file_path = ?"
            params.append(file_path.replace("\\", "/"))
        sql += " ORDER BY file_path, start_line LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        return [self._sym_dict(r) for r in self._query(sql, tuple(params))]

    def _resolve_target_ids(self, target: str) -> list[str]:
        if not target:
            return []
        by_id = self._query("SELECT id FROM symbols WHERE id = ?", (target,))
        if by_id:
            return [str(by_id[0]["id"])]
        return [str(s["id"]) for s in self.find_symbol(target, limit=200)]

    def find_callers(self, target: str, *, limit: int = 100) -> list[dict[str, Any]]:
        ids = self._resolve_target_ids(target)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        sql = (
            "SELECT e.caller_id AS caller_id, s.name AS caller_name, s.qualified_name AS caller_qualified_name,"
            " s.file_path AS caller_file, s.start_line AS caller_line, e.line AS call_line"
            " FROM call_edges e LEFT JOIN symbols s ON s.id = e.caller_id"
            f" WHERE e.callee_id IN ({placeholders}) ORDER BY e.file_path, e.line LIMIT ?"
        )
        return [self._sym_dict(r) for r in self._query(sql, (*ids, max(1, min(int(limit), 500))))]

    def find_callees(self, target: str, *, limit: int = 100) -> list[dict[str, Any]]:
        ids = self._resolve_target_ids(target)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        sql = (
            "SELECT e.callee_id AS callee_id, e.callee_name AS callee_name, e.line AS call_line,"
            " s.file_path AS callee_file, s.start_line AS callee_line, s.qualified_name AS callee_qualified_name"
            " FROM call_edges e LEFT JOIN symbols s ON s.id = e.callee_id"
            f" WHERE e.caller_id IN ({placeholders}) ORDER BY e.line, e.callee_name LIMIT ?"
        )
        rows = self._query(sql, (*ids, max(1, min(int(limit), 500))))
        out = []
        for r in rows:
            item = self._sym_dict(r)
            item["resolved"] = item.get("callee_id") is not None
            out.append(item)
        return out

    def function_at(self, file_path: str, line: int) -> dict[str, Any] | None:
        rel = file_path.replace("\\", "/")
        rows = self._query(
            "SELECT b.symbol_id AS symbol_id, b.file_path AS file_path, b.start_line AS start_line,"
            " b.end_line AS end_line, b.parent_symbol AS parent_symbol, s.name AS name,"
            " s.qualified_name AS qualified_name, s.signature AS signature"
            " FROM function_boundaries b LEFT JOIN symbols s ON s.id = b.symbol_id"
            " WHERE b.file_path = ? AND b.start_line <= ? AND b.end_line >= ?"
            " ORDER BY (b.end_line - b.start_line) ASC, b.start_line DESC LIMIT 1",
            (rel, int(line), int(line)),
        )
        return self._sym_dict(rows[0]) if rows else None

    def coverage_summary(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "snapshot_id": self.snapshot_id,
            "hint_only": True,
            "files_total": int(self.manifest.get("files_total", 0) or 0),
            "files_indexed": int(self.manifest.get("files_indexed", 0) or 0),
            "truncated": bool(self.manifest.get("truncated", False)),
            "counts": self.manifest.get("counts", {}),
            "coverage": self.manifest.get("coverage", {}),
            "warnings": self.manifest.get("warnings", [])[:MAX_WARNINGS],
        }


def open_index(
    root: str | os.PathLike[str] | None = None,
    state_dir: str | os.PathLike[str] | None = None,
) -> StructuralIndex:
    return StructuralIndex.open(root, state_dir=state_dir)
