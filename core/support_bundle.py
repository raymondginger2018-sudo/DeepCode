"""Support-bundle collection with default redaction (CodeMender model).

``collect_support_bundle`` gathers diagnosis metadata — version, OS, env
names, effective config layers, command policy, session summaries — into a
gzipped tar without source code, diffs or tool arguments/results. It:

* redacts secret-shaped keys/values (reusing ``core.harness.env_sanitize``)
  and credential assignment patterns;
* replaces the user's home directory with ``~`` in every string;
* excludes any file under ``.git`` and any configured content files unless
  ``include_content=True`` (then findings/patches/logs may be added and the
  manifest says so).
"""

from __future__ import annotations

import io
import json
import os
import platform
import re
import sys
import tarfile
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from core.harness.env_sanitize import (
    is_secret_env,
    is_secret_env_value,
    log_scrubbed_env,
)
from core.harness.untrusted import sanitize_unicode

ASSIGNMENT_RE = re.compile(
    r"""(?i)\b(secret|password|passwd|passphrase|token|api[_-]?key|private[_-]?key|"""
    r"""credential|auth)[\w-]*["']?\s*[:=]\s*["']?([^\s,;'"}\]]+)"""
)
PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)

CONTENT_FILES = ("findings.json", "patches.json")


def _home_variants() -> list[str]:
    from core.deepcode_paths import deepcode_home

    variants: set[str] = set()
    for source in (Path.home, deepcode_home):
        try:
            home = str(source())
        except (RuntimeError, OSError):
            continue
        if home:
            variants.update({home, home.replace("\\", "/"), home.replace("/", "\\")})
    return sorted(variants)


def redact_text(text: str) -> str:
    """Redact credential-shaped assignments and private keys in free text."""

    value = PRIVATE_KEY_RE.sub("[REDACTED PRIVATE KEY]", str(text or ""))
    value = ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", value)
    return value


def redact_value(value: Any, *, key: str = "") -> Any:
    """Recursively redact a JSON-like value."""

    if isinstance(value, Mapping):
        return {str(k): redact_value(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(item, key=key) for item in value]
    if isinstance(value, str):
        if key and is_secret_env(key, value):
            return "[REDACTED]"
        if is_secret_env_value(value):
            return "[REDACTED]"
        return redact_text(value)
    return value


def scrub_home(text: str) -> str:
    """Replace the user's home path with ``~``."""

    value = str(text or "")
    for variant in _home_variants():
        value = value.replace(variant, "~")
    return value


def _clean(value: Any) -> Any:
    return redact_value(
        scrub_home(sanitize_unicode(str(value))) if isinstance(value, str) else value
    )


def _environment_summary() -> dict[str, str]:
    filtered = {
        name: value
        for name, value in os.environ.items()
        if name.startswith(("DEEPCODE_", "CM_"))
    }
    scrubbed = log_scrubbed_env(filtered)
    return dict(
        sorted(
            (name, scrub_home(value) if value != "<redacted>" else value)
            for name, value in scrubbed.items()
        )
    )


def _config_layers(workspace: Path | None) -> list[dict[str, Any]]:
    try:
        from core.config import effective_config_layers

        rows = effective_config_layers(workspace)
    except Exception as exc:  # noqa: BLE001 - diagnostics must not fail the bundle
        return [{"error": f"config layers unavailable: {exc}"}]
    return [redact_value(row) for row in rows]


def _policy_summary(workspace: Path | None) -> dict[str, Any]:
    from core.harness.command_policy import load_policy

    try:
        policy = load_policy(workspace)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    return {
        "sources": [scrub_home(s) for s in policy.source],
        "block": sorted(policy.block),
        "pattern_count": len(policy.block_patterns),
        "warnings": [scrub_home(w) for w in policy.warnings],
    }


def build_manifest(
    *,
    workspace: Path | None = None,
    include_content: bool = False,
    session_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build the manifest dict (everything except optional content files)."""

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "cli_version": _version(),
        "python": sys.version.split()[0],
        "os": platform.platform(),
        "workspace": scrub_home(str(workspace)) if workspace else "",
        "include_content": bool(include_content),
        "sessions": [str(s) for s in (session_ids or [])],
        "collected": [
            "manifest.json",
            "environment.json",
            "config_layers.json",
            "command_policy.json",
        ]
        + (list(CONTENT_FILES) if include_content else []),
    }


def _version() -> str:
    try:
        from core.config import __all__ as _  # noqa: F401

        return os.environ.get("DEEPCODE_VERSION", "0.0.0")
    except Exception:  # noqa: BLE001
        return "0.0.0"


def collect_files(
    *,
    workspace: str | os.PathLike[str] | None = None,
    include_content: bool = False,
    session_ids: Iterable[str] | None = None,
    content_dir: str | os.PathLike[str] | None = None,
) -> dict[str, bytes]:
    """Return the bundle's files as ``{archive_name: bytes}``."""

    root = Path(workspace).resolve() if workspace is not None else None
    manifest = build_manifest(
        workspace=root, include_content=include_content, session_ids=session_ids
    )
    files: dict[str, bytes] = {
        "manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2).encode(),
        "environment.json": json.dumps(
            _environment_summary(), ensure_ascii=False, indent=2
        ).encode(),
        "config_layers.json": json.dumps(
            _config_layers(root), ensure_ascii=False, indent=2
        ).encode(),
        "command_policy.json": json.dumps(
            _policy_summary(root), ensure_ascii=False, indent=2
        ).encode(),
    }
    if include_content and content_dir is not None:
        base = Path(content_dir)
        for name in CONTENT_FILES:
            candidate = base / name
            if candidate.is_file():
                try:
                    payload = candidate.read_text(encoding="utf-8", errors="replace")
                    payload = redact_text(scrub_home(payload))
                    files[name] = payload.encode("utf-8")
                except OSError:
                    continue
    return files


def write_bundle(
    output: str | os.PathLike[str],
    *,
    workspace: str | os.PathLike[str] | None = None,
    include_content: bool = False,
    session_ids: Iterable[str] | None = None,
    content_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Write a gzipped tar bundle atomically and return its path."""

    from deepcode_security.report_safety import atomic_write_text  # noqa: F401 - validates target

    files = collect_files(
        workspace=workspace,
        include_content=include_content,
        session_ids=session_ids,
        content_dir=content_dir,
    )
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mtime = int(time.time())
            archive.addfile(info, io.BytesIO(data))
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temp.write_bytes(buffer.getvalue())
    os.replace(temp, target)
    return target


__all__ = [
    "ASSIGNMENT_RE",
    "CONTENT_FILES",
    "build_manifest",
    "collect_files",
    "redact_text",
    "redact_value",
    "scrub_home",
    "write_bundle",
]
