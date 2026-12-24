"""Safe release verification: semver monotonicity, hashes, signatures, archive limits.

Modelled on CodeMender's ``update`` package:

* semantic version parse/compare with monotonic install policy — a newer
  manifest may never carry an older version (or an older date for the same
  version) unless a downgrade is explicitly allowed;
* SHA-256 digest of a downloaded file;
* Ed25519 manifest signature verification (``cryptography`` when available,
  fail-closed when not);
* bounded archive extraction — refuses absolute paths, ``..`` traversal,
  symlink/hardlink entries, too many entries, and oversized entries.
"""

from __future__ import annotations

import hashlib
import io
import os
import tarfile
import zipfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SEMVER_RE = None  # compiled lazily to keep module import cheap
_ARCHIVE_DEFAULT_LIMITS = {
    "max_entries": 1000,
    "max_entry_bytes": 256 * 1024 * 1024,
    "max_total_bytes": 512 * 1024 * 1024,
}


class ReleaseVerificationError(OSError):
    """A release artifact failed a verification gate."""


def _semver_re():
    global _SEMVER_RE
    if _SEMVER_RE is None:
        import re

        _SEMVER_RE = re.compile(
            r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
        )
    return _SEMVER_RE


def parse_semver(value: Any) -> tuple[int, int, int, str] | None:
    match = _semver_re().match(str(value or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3)), match.group(4) or ""


def compare_versions(left: Any, right: Any) -> int | None:
    """Return -1/0/1 comparing semver ``left`` to ``right``; None if invalid."""

    a = parse_semver(left)
    b = parse_semver(right)
    if a is None or b is None:
        return None
    if a[:3] != b[:3]:
        return -1 if a[:3] < b[:3] else 1
    if a[3] == b[3]:
        return 0
    if not a[3]:
        return 1  # release > prerelease
    if not b[3]:
        return -1
    a_parts = a[3].split(".")
    b_parts = b[3].split(".")
    for a_part, b_part in zip(a_parts, b_parts):
        if a_part == b_part:
            continue
        a_num = a_part.isdigit()
        b_num = b_part.isdigit()
        if a_num and b_num:
            return -1 if int(a_part) < int(b_part) else 1
        if a_num != b_num:
            return -1 if a_num else 1  # numeric identifiers sort before alnum
        return -1 if a_part < b_part else 1
    return (-1 if len(a_parts) < len(b_parts) else (1 if len(a_parts) > len(b_parts) else 0))


def validate_manifest_date(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def check_upgrade_allowed(
    *,
    installed_version: str,
    installed_date: str = "",
    manifest_version: str,
    manifest_date: str = "",
    allow_downgrade: bool = False,
) -> dict[str, Any]:
    """Decide whether a manifest may replace the installed binary.

    Rules (CodeMender ``update``):
    * semver must increase — same version only when the manifest date is newer;
    * a downgrade is refused unless ``allow_downgrade``;
    * an invalid version or date is refused (fail-closed).
    """

    order = compare_versions(manifest_version, installed_version)
    if order is None:
        return {
            "ok": False,
            "reason": f"invalid version: installed={installed_version!r} manifest={manifest_version!r}",
        }
    manifest_dt = validate_manifest_date(manifest_date)
    if manifest_date and manifest_dt is None:
        return {"ok": False, "reason": f"invalid manifest date {manifest_date!r}"}
    installed_dt = validate_manifest_date(installed_date)
    if installed_date and installed_dt is None:
        return {"ok": False, "reason": f"invalid installed date {installed_date!r}"}
    if order > 0:
        return {"ok": True, "reason": "newer version"}
    if order < 0:
        if allow_downgrade:
            return {"ok": True, "reason": "downgrade allowed explicitly"}
        return {
            "ok": False,
            "reason": f"refusing to downgrade {installed_version} -> {manifest_version}",
        }
    # Same version: accept only a rebuild with a strictly newer manifest date.
    if manifest_dt is None:
        return {"ok": False, "reason": "same version requires a manifest date"}
    if installed_dt is None:
        return {"ok": True, "reason": "same version with a dated manifest"}
    if manifest_dt > installed_dt:
        return {"ok": True, "reason": "newer rebuild of the same version"}
    return {
        "ok": False,
        "reason": f"manifest dated {manifest_date} is not newer than installed {installed_date}",
    }


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_digest(data: bytes, expected_sha256: str) -> bool:
    expected = str(expected_sha256 or "").strip().lower()
    if not expected:
        return False
    return hashlib.sha256(data).hexdigest().lower() == expected


def verify_ed25519_signature(
    payload: bytes,
    signature: bytes,
    public_key_pem: bytes | str,
) -> bool:
    """Verify an Ed25519 signature; fails closed when cryptography is missing."""

    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except Exception:  # noqa: BLE001 - fail-closed
        return False
    try:
        key_bytes = public_key_pem.encode() if isinstance(public_key_pem, str) else public_key_pem
        key = load_pem_public_key(key_bytes)
        if not isinstance(key, Ed25519PublicKey):
            return False
        key.verify(signature, payload)
        return True
    except Exception:  # noqa: BLE001 - any verification failure is a refusal
        return False


def _safe_member_path(destination: Path, name: str) -> Path:
    candidate = Path(name)
    if candidate.is_absolute() or candidate.drive or name.startswith(("/", "\\")):
        raise ReleaseVerificationError(f"archive entry has an absolute path: {name!r}")
    parts = [part for part in name.replace("\\", "/").split("/") if part and part != "."]
    if any(part == ".." for part in parts):
        raise ReleaseVerificationError(f"archive entry escapes destination: {name!r}")
    resolved = (destination / Path(*parts)).resolve()
    dest_root = destination.resolve()
    try:
        resolved.relative_to(dest_root)
    except ValueError as exc:
        raise ReleaseVerificationError(f"archive entry escapes destination: {name!r}") from exc
    return resolved


def _check_limits(
    entries: int,
    total: int,
    size: int,
    limits: Mapping[str, int],
) -> None:
    if entries > limits["max_entries"]:
        raise ReleaseVerificationError(f"archive has more than {limits['max_entries']} entries")
    if size > limits["max_entry_bytes"]:
        raise ReleaseVerificationError(f"archive entry exceeds {limits['max_entry_bytes']} bytes")
    if total > limits["max_total_bytes"]:
        raise ReleaseVerificationError(f"archive expands past {limits['max_total_bytes']} bytes")


def extract_tar_safely(
    data: bytes,
    destination: str | os.PathLike[str],
    *,
    limits: Mapping[str, int] | None = None,
) -> list[str]:
    """Extract a tar.gz (or plain tar) refusing links, traversal and bombs."""

    bounds = {**_ARCHIVE_DEFAULT_LIMITS, **dict(limits or {})}
    dest = Path(destination)
    dest.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    entries = 0
    total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        for member in archive.getmembers():
            entries += 1
            if member.issym() or member.islnk():
                raise ReleaseVerificationError(f"archive entry is a link: {member.name!r}")
            if member.isdir():
                _check_limits(entries, total, 0, bounds)
                _safe_member_path(dest, member.name).mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ReleaseVerificationError(f"archive entry is not a regular file: {member.name!r}")
            size = int(member.size or 0)
            total += size
            _check_limits(entries, total, size, bounds)
            target = _safe_member_path(dest, member.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                continue
            with open(target, "wb") as handle:
                remaining = size
                while remaining > 0:
                    chunk = source.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    handle.write(chunk)
                    remaining -= len(chunk)
            written.append(member.name)
    return written


def extract_zip_safely(
    data: bytes,
    destination: str | os.PathLike[str],
    *,
    limits: Mapping[str, int] | None = None,
) -> list[str]:
    """Extract a zip refusing traversal, symlinks and bombs."""

    bounds = {**_ARCHIVE_DEFAULT_LIMITS, **dict(limits or {})}
    dest = Path(destination)
    dest.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    entries = 0
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            entries += 1
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ReleaseVerificationError(f"zip entry is a symlink: {info.filename!r}")
            if info.is_dir():
                _check_limits(entries, total, 0, bounds)
                _safe_member_path(dest, info.filename).mkdir(parents=True, exist_ok=True)
                continue
            size = int(info.file_size or 0)
            total += size
            _check_limits(entries, total, size, bounds)
            target = _safe_member_path(dest, info.filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(target, "wb") as handle:
                while True:
                    chunk = source.read(1 << 20)
                    if not chunk:
                        break
                    handle.write(chunk)
            written.append(info.filename)
    return written


def verify_release(
    *,
    archive_bytes: bytes,
    expected_sha256: str,
    signature: bytes | None = None,
    public_key_pem: bytes | str | None = None,
    installed_version: str,
    installed_date: str = "",
    manifest_version: str,
    manifest_date: str = "",
    allow_downgrade: bool = False,
) -> dict[str, Any]:
    """Run every release gate in order; returns ``{ok, checks, reason}``."""

    checks: dict[str, bool] = {}
    checks["upgrade_allowed"] = check_upgrade_allowed(
        installed_version=installed_version,
        installed_date=installed_date,
        manifest_version=manifest_version,
        manifest_date=manifest_date,
        allow_downgrade=allow_downgrade,
    )["ok"]
    checks["sha256"] = verify_digest(archive_bytes, expected_sha256)
    if signature is not None or public_key_pem is not None:
        checks["signature"] = bool(
            signature is not None
            and public_key_pem is not None
            and verify_ed25519_signature(archive_bytes, signature, public_key_pem)
        )
    failed = [name for name, passed in checks.items() if not passed]
    return {"ok": not failed, "checks": checks, "failed": failed}


__all__ = [
    "ReleaseVerificationError",
    "check_upgrade_allowed",
    "compare_versions",
    "extract_tar_safely",
    "extract_zip_safely",
    "parse_semver",
    "sha256_bytes",
    "sha256_file",
    "validate_manifest_date",
    "verify_digest",
    "verify_ed25519_signature",
    "verify_release",
]
