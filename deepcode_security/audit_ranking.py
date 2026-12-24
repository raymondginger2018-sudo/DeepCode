"""Deterministic reconnaissance: ranking, sink inventory, snapshots, symlink policy.

Three Mantis/Cloudflare ideas in one module, all zero-LLM and reproducible:

* :func:`scan_target_tree` — refuses to follow tracked symbolic links (the
  Cloudflare ``target-files`` rule: stop, list them, let the user decide).
* :func:`rank_targets` — Mantis Surveyor-style ranking over five measurable
  signals (attack surface 0.35, churn 0.25, boundary 0.20, language risk
  0.10, complexity 0.10), with dead-signal weight redistribution and coverage
  self-disclosure (a low match rate warns instead of silently scoring 0).
* :func:`sink_inventory` — deterministic entrypoint/sink checklist (balanced
  per category, capped per file) so planners/researchers share one ordered list.
* :func:`compute_snapshot_id` — content-addressed snapshot id for provenance.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXIT_SYMLINKS = 11

_PRUNE_DIRS = frozenset(
    {
        "node_modules",
        "vendor",
        "dist",
        "build",
        "target",
        "obj",
        "__pycache__",
        ".git",
        ".venv",
        "venv",
        "coverage",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)
_SOURCE_EXT = frozenset(
    {
        ".py",
        ".go",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".java",
        ".kt",
        ".cs",
        ".rs",
        ".rb",
        ".php",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hh",
        ".hpp",
        ".sol",
        ".tf",
        ".sh",
        ".swift",
        ".scala",
        ".sql",
        ".lua",
        ".pl",
    }
)
_INTERFACE_EXT = frozenset(
    {".proto", ".thrift", ".mojom", ".idl", ".graphql", ".avsc", ".capnp"}
)
_MANIFEST_NAMES = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "setup.py",
        "cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "makefile",
        "cmakelists.txt",
        "composer.json",
        "mix.exs",
        "gemfile",
        "build.gradle.kts",
        "build.bazel",
        "build",
        "meson.build",
    }
)
_LANG_RISK = {
    ".c": 1.0,
    ".cc": 1.0,
    ".cpp": 1.0,
    ".h": 1.0,
    ".hpp": 1.0,
    ".rs": 0.9,
    ".go": 0.7,
    ".java": 0.7,
    ".kt": 0.7,
    ".py": 0.6,
    ".rb": 0.6,
    ".php": 0.6,
    ".js": 0.5,
    ".ts": 0.5,
    ".sol": 1.0,
    ".sh": 0.8,
    ".tf": 0.7,
}
_SURFACE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:exec|eval|system|popen|subprocess|shell_exec|Runtime\.getRuntime)\b"
    ),
    re.compile(r"\b(?:open|fopen|readFile|writeFile|os\.path\.join)\b"),
    re.compile(
        r"\b(?:SELECT|INSERT|UPDATE|DELETE)\b.*(?:\+|\$|fmt\.Sprintf|format\()",
        re.IGNORECASE,
    ),
    re.compile(r"(?:innerHTML|dangerouslySetInnerHTML|document\.write|markup\()"),
    re.compile(
        r"(?:pickle\.loads|yaml\.load|marshal\.loads|ObjectInputStream|readObject)"
    ),
    re.compile(
        r"(?:@app\.route|@router\.|@GetMapping|@PostMapping|@RequestMapping|HandleFunc|mux\.Handle|router\.(?:get|post))"
    ),
    re.compile(r"(?:requests\.(?:get|post)|fetch\(|http\.Get|axios\.)", re.IGNORECASE),
    re.compile(r"(?:verify\s*=\s*False|ssl\._create_unverified|InsecureSkipVerify)"),
    re.compile(r"(?:password|secret|token|api_key)\s*[:=]\s*['\"]", re.IGNORECASE),
)
_SINK_DEFINITIONS: tuple[tuple[str, int, re.Pattern[str]], ...] = (
    (
        "command_exec",
        5,
        re.compile(
            r"\b(?:exec|eval|system|popen|spawn|subprocess\.(?:run|call|Popen|check_output)|os\.system|shell_exec|Runtime\.getRuntime)\s*\("
        ),
    ),
    (
        "sql",
        5,
        re.compile(
            r"\b(?:execute|executemany|raw|query|prepare)\s*\(\s*[^)]*(?:\+|%|\$|f['\"]|format\()"
        ),
    ),
    (
        "deserialization",
        5,
        re.compile(
            r"\b(?:pickle\.loads?|yaml\.load\s*\(|marshal\.loads?|ObjectInputStream|readObject|BinaryFormatter\.Deserialize|unserialize)\b"
        ),
    ),
    (
        "code_injection",
        4,
        re.compile(r"\b(?:eval|Function|setTimeout|new Function|compile)\s*\("),
    ),
    (
        "path_traversal",
        4,
        re.compile(
            r"\b(?:open|fopen|readFile|readFileSync|sendFile|writeFile|os\.path\.join)\s*\("
        ),
    ),
    (
        "template_injection",
        4,
        re.compile(
            r"\b(?:render_template_string|Template\(|Handlebars\.compile|nunjucks\.renderString)\b"
        ),
    ),
    (
        "ssrf",
        4,
        re.compile(
            r"\b(?:requests\.(?:get|post|request)|fetch|http\.Get|urlopen|axios\.(?:get|post))\s*\("
        ),
    ),
    (
        "xss",
        3,
        re.compile(r"(?:innerHTML|outerHTML|document\.write|dangerouslySetInnerHTML)"),
    ),
    (
        "crypto",
        3,
        re.compile(
            r"\b(?:md5|sha1|DES|RC4|ECB|verify\s*=\s*False|InsecureSkipVerify)\b"
        ),
    ),
    (
        "auth",
        3,
        re.compile(
            r"(?:@login_required|@PreAuthorize|hasRole|isAuthenticated|authMiddleware|middleware\(['\"]auth)"
        ),
    ),
    (
        "network_fetch",
        2,
        re.compile(r"\b(?:socket\.connect|new URL|urlparse|url\.parse|HttpClient)\b"),
    ),
)
_ENTRYPOINT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"@(?:app|router|bp|blueprint)\.(?:route|get|post|put|delete|patch)\("),
    re.compile(
        r"@(?:RestController|RequestMapping|GetMapping|PostMapping|PutMapping|DeleteMapping)\b"
    ),
    re.compile(
        r"\b(?:http\.HandleFunc|mux\.Handle|HandleFunc|app\.(?:get|post|use)|server\.listen)\s*\("
    ),
    re.compile(
        r"^\s*(?:def|function|func)\s+(?:main|handler|handle_\w+|index|login|register|upload|download|admin\w*)\s*\(",
        re.MULTILINE,
    ),
)
_COMPLEXITY_RE = re.compile(
    r"\b(?:if|for|while|switch|case|catch|elif|match)\b|[?&|]{2}"
)
_WEIGHTS = {
    "surface": 0.35,
    "churn": 0.25,
    "boundary": 0.20,
    "language": 0.10,
    "complexity": 0.10,
}
_SIGNAL_DEAD_FLOOR = 0.01
_COVERAGE_WEAK_RATE = 0.05


@dataclass
class SymlinkReport:
    """Result of the target-tree symlink policy check."""

    root: str
    tracked: list[str] = field(default_factory=list)
    followed: list[str] = field(default_factory=list)
    stopped: bool = False
    exit_code: int = 0
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "tracked": self.tracked,
            "followed": self.followed,
            "stopped": self.stopped,
            "exit_code": self.exit_code,
            "message": self.message,
        }


def _git_tracked_symlinks(root: Path) -> list[str] | None:
    """Return tracked symlink paths via git, or ``None`` when not a git repo."""

    try:
        proc = subprocess.run(
            ["git", "ls-files", "-s"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    links: list[str] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        meta = parts[0].split()
        if len(meta) >= 2 and meta[0] == "120000":
            links.append(parts[1])
    return links


def scan_target_tree(
    root: str | os.PathLike[str],
    *,
    accept_symlinks: bool = False,
    skip_symlinks: bool = False,
    max_files: int = 5000,
) -> tuple[list[str], SymlinkReport]:
    """List regular source files, refusing to follow symbolic links.

    Mirrors the Cloudflare ``target-files`` rule:

    * a repository with tracked symlinks stops (``stopped=True``,
      ``EXIT_SYMLINKS``) until the user chooses ``accept_symlinks`` or
      ``skip_symlinks``;
    * symlinks are never followed by default, so an audit cannot be lured into
      reading ``~/.ssh`` through a link.
    """

    base = Path(root).resolve()
    tracked = _git_tracked_symlinks(base)
    if tracked is None:
        tracked = []
        for directory, dirnames, filenames in os.walk(base, followlinks=False):
            for name in list(dirnames) + list(filenames):
                candidate = Path(directory) / name
                if candidate.is_symlink():
                    tracked.append(candidate.relative_to(base).as_posix())
        tracked.sort()

    report = SymlinkReport(root=str(base), tracked=list(tracked))
    if tracked and not accept_symlinks and not skip_symlinks:
        report.stopped = True
        report.exit_code = EXIT_SYMLINKS
        shown = ", ".join(tracked[:50])
        report.message = (
            f"the repository has {len(tracked)} tracked symbolic links: "
            f"choose --accept-symlinks or --skip-symlinks ({shown})"
        )
        return [], report

    files: list[str] = []
    for directory, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in _PRUNE_DIRS]
        for name in filenames:
            path = Path(directory) / name
            relative = path.relative_to(base).as_posix()
            if path.is_symlink():
                if accept_symlinks:
                    resolved = path.resolve(strict=False)
                    try:
                        resolved.relative_to(base)
                    except ValueError:
                        # A link pointing outside the target root is never
                        # followed, even when links are accepted.
                        continue
                    if resolved.is_file():
                        report.followed.append(relative)
                else:
                    continue
            if path.suffix.lower() not in _SOURCE_EXT:
                continue
            files.append(relative)
            if len(files) >= max_files:
                return sorted(files), report
    return sorted(files), report


def _directory_groups(files: Iterable[str], depth: int = 2) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for relative in files:
        parts = relative.split("/")
        key = (
            "/".join(parts[:depth])
            if len(parts) > depth
            else (parts[0] if len(parts) > 1 else ".")
        )
        groups.setdefault(key, []).append(relative)
    return groups


def _normalize(values: Mapping[str, float]) -> dict[str, float]:
    if not values:
        return {}
    low = min(values.values())
    high = max(values.values())
    if high - low <= 1e-12:
        return {key: 0.0 for key in values}
    return {key: (value - low) / (high - low) for key, value in values.items()}


def _rebalance_weights(
    signals: Mapping[str, Mapping[str, float]],
) -> tuple[dict[str, float], list[str]]:
    live: dict[str, float] = {}
    dead: list[str] = []
    for name, weight in _WEIGHTS.items():
        values = list((signals.get(name) or {}).values())
        if values and max(values) - min(values) > _SIGNAL_DEAD_FLOOR:
            live[name] = weight
        else:
            dead.append(name)
    if not live:
        return dict(_WEIGHTS), dead
    scale = sum(_WEIGHTS.values()) / sum(live.values())
    return {name: weight * scale for name, weight in live.items()}, dead


def _sample_text(path: Path, limit: int = 64 * 1024) -> str:
    try:
        with path.open("rb") as handle:
            return handle.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def _git_churn(
    root: Path, groups: Mapping[str, list[str]], commits: int = 200
) -> dict[str, float]:
    """Per-group commit counts from a bounded git log (0 when unavailable)."""

    churn = {key: 0.0 for key in groups}
    try:
        proc = subprocess.run(
            ["git", "log", f"-n{commits}", "--name-only", "--pretty=format:"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return churn
    if proc.returncode != 0:
        return churn
    for line in proc.stdout.splitlines():
        parts = line.strip().split("/")
        key = (
            "/".join(parts[:2])
            if len(parts) > 2
            else (parts[0] if len(parts) > 1 else ".")
        )
        if key in churn:
            churn[key] += 1.0
    return churn


def rank_targets(
    root: str | os.PathLike[str],
    *,
    max_slices: int = 20,
    sample_per_group: int = 40,
) -> dict[str, Any]:
    """Rank repository groups by five deterministic signals and disclose coverage.

    Returns ``{"slices": [...], "coverage": {...}, "signals": {...}}``. Each
    slice has ``key``, ``files``, ``score`` and per-signal values.
    """

    base = Path(root).resolve()
    files, report = scan_target_tree(base)
    groups = _directory_groups(files)
    churn_raw = _git_churn(base, groups)

    signals: dict[str, dict[str, float]] = {
        "surface": {},
        "churn": {},
        "boundary": {},
        "language": {},
        "complexity": {},
    }
    opened = 0
    matched = 0
    total_files = 0
    for key, group_files in groups.items():
        total_files += len(group_files)
        step = max(1, len(group_files) // max(1, sample_per_group))
        sample = group_files[::step][:sample_per_group]
        surface_hits = 0
        complexity = 0.0
        boundary_score = 0.0
        language_scores: list[float] = []
        for relative in sample:
            path = base / relative
            text = _sample_text(path)
            opened += 1
            if any(pattern.search(text) for pattern in _SURFACE_PATTERNS):
                surface_hits += 1
                matched += 1
            complexity += min(100.0, float(len(_COMPLEXITY_RE.findall(text))))
            if path.suffix.lower() in _INTERFACE_EXT:
                boundary_score += 3.0
            if path.name.lower() in _MANIFEST_NAMES:
                boundary_score += 1.0
            language_scores.append(_LANG_RISK.get(path.suffix.lower(), 0.3))
        # Size saturation: past ~1500 files a group is too large to be a unit.
        surface = surface_hits / max(1, len(sample))
        if len(group_files) > 1500:
            surface *= 1500.0 / len(group_files)
        signals["surface"][key] = surface
        signals["churn"][key] = min(churn_raw.get(key, 0.0), 200.0)
        signals["boundary"][key] = boundary_score / max(1, len(sample))
        signals["language"][key] = (
            sum(language_scores) / len(language_scores) if language_scores else 0.3
        )
        signals["complexity"][key] = complexity / max(1, len(sample))

    normalized = {name: _normalize(values) for name, values in signals.items()}
    weights, dead = _rebalance_weights(normalized)
    slices: list[dict[str, Any]] = []
    for key, group_files in groups.items():
        score = sum(
            weight * normalized[name].get(key, 0.0) for name, weight in weights.items()
        )
        slices.append(
            {
                "key": key,
                "files": len(group_files),
                "sample": group_files[:5],
                "score": round(score, 6),
                "signals": {
                    name: round(normalized[name].get(key, 0.0), 4) for name in signals
                },
            }
        )
    slices.sort(key=lambda item: (-item["score"], item["key"]))
    coverage_rate = (matched / opened) if opened else 0.0
    return {
        "target": str(base),
        "slices": slices[:max_slices],
        "total_groups": len(groups),
        "coverage": {
            "files": total_files,
            "opened": opened,
            "matched": matched,
            "match_rate": round(coverage_rate, 4),
            "weak": coverage_rate < _COVERAGE_WEAK_RATE,
            "dead_signals": dead,
            "weights": {name: round(weight, 4) for name, weight in weights.items()},
            "symlinks": report.to_dict(),
        },
    }


def sink_inventory(
    root: str | os.PathLike[str],
    *,
    files: Iterable[str] | None = None,
    max_sinks: int = 200,
    max_per_file: int = 10,
) -> list[dict[str, Any]]:
    """Deterministic entrypoint/sink checklist, balanced across categories."""

    base = Path(root).resolve()
    if files is None:
        files, _ = scan_target_tree(base)
    by_category: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, int, str]] = set()
    per_file_counts: dict[str, int] = {}
    for relative in files:
        if Path(relative).suffix.lower() not in _SOURCE_EXT:
            continue
        text = _sample_text(base / relative)
        if not text:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or len(stripped) > 400:
                continue
            for category, severity, pattern in _SINK_DEFINITIONS:
                if not pattern.search(stripped):
                    continue
                key = (relative, line_no, category)
                if key in seen:
                    continue
                if per_file_counts.get(relative, 0) >= max_per_file:
                    break
                seen.add(key)
                per_file_counts[relative] = per_file_counts.get(relative, 0) + 1
                by_category.setdefault(category, []).append(
                    {
                        "file": relative,
                        "line": line_no,
                        "category": category,
                        "severity": severity,
                        "excerpt": stripped[:200],
                    }
                )
                break
            for pattern in _ENTRYPOINT_PATTERNS:
                if pattern.search(stripped):
                    key = (relative, line_no, "entrypoint")
                    if (
                        key not in seen
                        and per_file_counts.get(relative, 0) < max_per_file
                    ):
                        seen.add(key)
                        per_file_counts[relative] = per_file_counts.get(relative, 0) + 1
                        by_category.setdefault("entrypoint", []).append(
                            {
                                "file": relative,
                                "line": line_no,
                                "category": "entrypoint",
                                "severity": 2,
                                "excerpt": stripped[:200],
                            }
                        )
                    break
    # Round-robin across categories so one high-volume class cannot crowd out
    # the rest; within a category order by severity then file/line.
    ordered: list[dict[str, Any]] = []
    categories = sorted(
        by_category,
        key=lambda name: (
            -max((item["severity"] for item in by_category[name]), default=0),
            name,
        ),
    )
    for name in categories:
        by_category[name].sort(
            key=lambda item: (-item["severity"], item["file"], item["line"])
        )
    index = 0
    while len(ordered) < max_sinks and categories:
        progressed = False
        for name in categories:
            bucket = by_category[name]
            if index < len(bucket):
                ordered.append(bucket[index])
                progressed = True
                if len(ordered) >= max_sinks:
                    break
        if not progressed:
            break
        index += 1
    return ordered


def compute_snapshot_id(root: str | os.PathLike[str]) -> str:
    """Content-addressed snapshot id: git commit [+ content hash] or content.

    Matches the Mantis ladder: clean git → ``commit``; dirty git →
    ``commit:contenthash``; no VCS → ``content:<hash>``.
    """

    base = Path(root).resolve()
    commit = ""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(base),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            commit = proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        commit = ""
    digest = hashlib.sha256()
    for relative in sorted(
        p.relative_to(base).as_posix()
        for p in base.rglob("*")
        if p.is_file()
        and ".git" not in p.relative_to(base).parts
        and not p.is_symlink()
    ):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\x00")
        try:
            digest.update(hashlib.sha256((base / relative).read_bytes()).digest())
        except OSError:
            continue
    content_hash = digest.hexdigest()
    if commit:
        clean = True
        try:
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(base),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            clean = status.returncode == 0 and not status.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            clean = False
        return commit if clean else f"{commit}:{content_hash}"
    return f"content:{content_hash}"


__all__ = [
    "EXIT_SYMLINKS",
    "SymlinkReport",
    "compute_snapshot_id",
    "rank_targets",
    "scan_target_tree",
    "sink_inventory",
]
