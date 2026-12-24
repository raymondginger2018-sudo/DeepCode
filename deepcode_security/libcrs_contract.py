"""CRS communication contract, resource plan, and env policy (oss-crs).

Borrowed from OpenSSF ``oss-crs``:

* artifact kinds (``pov``/``seed``/``bug-candidate``/``report``/``patch``/
  ``diff``) drive directory names; content-addressed submissions
  (``<hash><suffix>``) skip duplicates; report tarballs get ``_1`` suffixes;
* environment variables form a strict contract (missing → ``KeyError``);
  reserved prefixes cannot be overridden by user layers, with ENV001/ENV002
  warnings;
* ``ResourcePlan`` parses and validates cpuset / memory strings purely so the
  limits are unit-testable without Docker;
* target descriptors (language/sanitizer/arch/engine/mode) have a real
  ``supported_target`` matcher (the reference stub returns True);
* the sidecar HTTP endpoints, job statuses, and ``sha256(prefix+patch)[:12]``
  build ids are recorded as constants;
* SARIF 2.1 bug-candidate documents are validated before ingest.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Artifact kinds + env contract
# ---------------------------------------------------------------------------


class DataType(str, Enum):
    POV = "pov"
    SEED = "seed"
    BUG_CANDIDATE = "bug-candidate"
    REPORT = "report"
    PATCH = "patch"
    DIFF = "diff"


DATA_DIR_NAMES: dict[str, str] = {
    DataType.POV.value: "povs",
    DataType.SEED.value: "seeds",
    DataType.BUG_CANDIDATE.value: "bug-candidates",
    DataType.REPORT.value: "reports",
    DataType.PATCH.value: "patches",
    DataType.DIFF.value: "diffs",
}
SUBMITTED_ARTIFACT_DIRS = tuple(
    v for k, v in DATA_DIR_NAMES.items() if k != DataType.DIFF.value
)


class SourceType(str, Enum):
    FUZZ_PROJ = "fuzz-proj"
    TARGET_SOURCE = "target-source"


ENV_VARS: tuple[str, ...] = (
    "OSS_CRS_RUN_ENV_TYPE",
    "OSS_CRS_NAME",
    "OSS_CRS_BUILD_OUT_DIR",
    "OSS_CRS_SUBMIT_DIR",
    "OSS_CRS_SHARED_DIR",
    "OSS_CRS_LOG_DIR",
    "OSS_CRS_FETCH_DIR",
    "OSS_CRS_REBUILD_OUT_DIR",
    "OSS_CRS_CPUSET",
    "OSS_CRS_MEMORY_LIMIT",
)
OPTIONAL_ENV_DEFAULTS: dict[str, str] = {
    "BUILDER_MODULE": "builder-sidecar",
    "RUNNER_MODULE": "runner-sidecar",
}
RESERVED_ENV_PREFIXES: tuple[str, ...] = (
    "OSS_CRS_",
    "FUZZING_",
    "SANITIZER",
    "ARCHITECTURE",
    "FUZZING_LANGUAGE",
)
RESERVED_ENV_EXACT: frozenset[str] = frozenset(
    {"SANITIZER", "ARCHITECTURE", "FUZZING_LANGUAGE", "FUZZING_ENGINE", "VERSION"}
)
OSS_FUZZ_TARGET_ENV: dict[str, str] = {
    "FUZZING_ENGINE": "engine",
    "SANITIZER": "sanitizer",
    "ARCHITECTURE": "architecture",
    "FUZZING_LANGUAGE": "language",
}

_DATA_TYPE_SET = {d.value for d in DataType}
_SOURCE_TYPE_SET = {s.value for s in SourceType}


def dir_name(data_type: str) -> str:
    if data_type not in DATA_DIR_NAMES:
        raise ValueError(
            f"unknown data type {data_type!r}; expected {sorted(_DATA_TYPE_SET)}"
        )
    return DATA_DIR_NAMES[data_type]


def get_env(environ: Mapping[str, str], key: str, *, default: str | None = None) -> str:
    if key in environ and environ[key] != "":
        return environ[key]
    if default is not None:
        return default
    if key in OPTIONAL_ENV_DEFAULTS:
        return OPTIONAL_ENV_DEFAULTS[key]
    raise KeyError(f"Environment variable '{key}' not found")


# ---------------------------------------------------------------------------
# Content-addressed submissions + report tarballs
# ---------------------------------------------------------------------------


def submission_name(
    data: bytes, suffix: str = "", *, algorithm: str = "md5", length: int = 32
) -> str:
    """``<hash><suffix>`` deterministic filename (empty files are skipped upstream)."""

    if not data:
        raise ValueError("empty files are not submitted")
    digest = hashlib.new(algorithm, data).hexdigest()[:length]
    return f"{digest}{suffix}"


def submission_plan(
    files: Mapping[str, bytes],
    dest_dir: str,
    *,
    already: set[str] | None = None,
) -> dict[str, list[str]]:
    """Compute which files are new vs deduped against the destination."""

    present = set(already or ())
    to_copy: list[str] = []
    skipped: list[str] = []
    for name, data in files.items():
        if not data:
            skipped.append(name)
            continue
        suffix = Path(name).suffix
        target = submission_name(data, suffix)
        if target in present:
            skipped.append(name)
            continue
        present.add(target)
        to_copy.append(str(Path(dest_dir) / target))
    return {"copy": to_copy, "skipped": skipped}


def report_tarball_name(stem: str, existing: list[str] | set[str]) -> str:
    """First collision of ``foo.tar.gz`` becomes ``foo_1.tar.gz``."""

    names = set(existing)
    candidate = f"{stem}.tar.gz"
    idx = 1
    while candidate in names:
        candidate = f"{stem}_{idx}.tar.gz"
        idx += 1
    return candidate


# ---------------------------------------------------------------------------
# CLI + sidecar contract
# ---------------------------------------------------------------------------

LIBCRS_COMMANDS: tuple[str, ...] = (
    "submit",
    "fetch",
    "submit-build-output",
    "download-build-output",
    "download-source",
    "skip-build-output",
    "submit-harness",
    "register-submit-dir",
    "register-shared-dir",
    "register-log-dir",
    "register-fetch-dir",
    "get-service-domain",
    "mcp",
)

SIDECAR_ENDPOINTS: dict[str, tuple[str, str]] = {
    "health": ("GET", "/health"),
    "build": ("POST", "/build"),
    "run_pov": ("POST", "/run-pov"),
    "run_test": ("POST", "/run-test"),
    "status": ("GET", "/status/{job_id}"),
}
JOB_STATUSES: tuple[str, ...] = ("queued", "running", "done", "failed")
DEFAULT_FUZZER_ARGS = "-rss_limit_mb=2560 -timeout=25"
POLL_INTERVAL_SECONDS = 5
HEALTH_MAX_WAIT_SECONDS = 120
STATUS_POLL_TIMEOUT_SECONDS = 3600
EXCHANGE_STATUS_READY = "ready"


def make_build_id(
    project: str, sanitizer: str, patch_content: bytes | str, *, length: int = 12
) -> str:
    """``sha256(f"{project}:{sanitizer}:" + patch)[:12]`` (oss-crs convention)."""

    raw = (
        patch_content.encode("utf-8")
        if isinstance(patch_content, str)
        else patch_content
    )
    digest = hashlib.sha256(f"{project}:{sanitizer}:".encode() + raw).hexdigest()
    return digest[:length]


def validate_service_name(service_name: str) -> str:
    if not re.fullmatch(r"[a-z0-9_]+", service_name or ""):
        raise ValueError(
            "service name must be ascii lowercase letters/digits/underscores"
        )
    return service_name


def service_url(service_name: str, crs_name: str, *, port: int = 8080) -> str:
    validate_service_name(service_name)
    return f"http://{service_name}.{crs_name}:{port}"


MCP_GATEWAY_PATHS = {
    "tools_list": "/mcp-rest/tools/list",
    "tools_call": "/mcp-rest/tools/call",
    "list_timeout": 30,
    "call_timeout": 300,
}


# ---------------------------------------------------------------------------
# Resource plan (cpuset / memory)
# ---------------------------------------------------------------------------

_CPUSET_RE = re.compile(r"^(\d+(-\d+)?)(,\d+(-\d+)?)*$")
_MEMORY_RE = re.compile(r"^(\d+)([KMGT]B?)$", re.IGNORECASE)


def parse_cpuset(value: str) -> list[tuple[int, int]]:
    """``0-3,8`` -> ``[(0, 3), (8, 8)]``; invalid input raises ``ValueError``."""

    text = (value or "").strip()
    if not text or not _CPUSET_RE.match(text):
        raise ValueError(f"invalid cpuset {value!r} (expected e.g. '0-3,8')")
    out: list[tuple[int, int]] = []
    for part in text.split(","):
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            start, end = int(start_s), int(end_s)
            if start > end:
                raise ValueError(f"invalid cpuset range {part!r}: start > end")
            out.append((start, end))
        else:
            out.append((int(part), int(part)))
    return sorted(out)


def cpuset_to_str(ranges: list[tuple[int, int]]) -> str:
    parts: list[str] = []
    for start, end in sorted(ranges):
        parts.append(str(start) if start == end else f"{start}-{end}")
    return ",".join(parts)


def parse_memory(value: str) -> int:
    """``'8G'/'16GB'/'1024M'/'2048MB'`` -> bytes."""

    text = (value or "").strip()
    match = _MEMORY_RE.match(text)
    if not match:
        raise ValueError(
            f"invalid memory {value!r} (examples: '8G', '16GB', '1024M', '2048MB')"
        )
    unit = match.group(2).upper().rstrip("B")
    multiplier = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}.get(unit)
    if multiplier is None:
        raise ValueError(f"invalid memory unit in {value!r}")
    return int(match.group(1)) * multiplier


def format_memory(num_bytes: int) -> str:
    for unit, scale in (("T", 1024**4), ("G", 1024**3), ("M", 1024**2), ("K", 1024)):
        if num_bytes >= scale:
            return f"{num_bytes // scale}{unit}"
    return f"{num_bytes}K"


@dataclass
class ResourcePlan:
    cpuset: str = ""
    memory: str = ""
    llm_budget: int | None = None

    def validate(self) -> dict[str, Any]:
        parsed_cpus = parse_cpuset(self.cpuset) if self.cpuset else []
        parsed_mem = parse_memory(self.memory) if self.memory else 0
        if self.llm_budget is not None and self.llm_budget <= 0:
            raise ValueError("llm_budget must be > 0")
        return {
            "cpuset": cpuset_to_str(parsed_cpus) if parsed_cpus else "",
            "cpu_count": sum(end - start + 1 for start, end in parsed_cpus),
            "memory": self.memory,
            "memory_bytes": parsed_mem,
            "llm_budget": self.llm_budget,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpuset": self.cpuset,
            "memory": self.memory,
            "llm_budget": self.llm_budget,
        }


def scale_cpuset(
    ranges: list[tuple[int, int]], *, max_cpus: int
) -> list[tuple[int, int]]:
    """Trim a cpuset to at most ``max_cpus`` CPUs from the front."""

    if max_cpus <= 0:
        return []
    out: list[tuple[int, int]] = []
    remaining = max_cpus
    for start, end in sorted(ranges):
        if remaining <= 0:
            break
        take_end = min(end, start + remaining - 1)
        out.append((start, take_end))
        remaining -= take_end - start + 1
    return out


# ---------------------------------------------------------------------------
# Env policy (reserved keys + warnings)
# ---------------------------------------------------------------------------


def is_reserved_key(key: str) -> bool:
    if key in RESERVED_ENV_EXACT:
        return True
    return any(key.startswith(prefix) for prefix in RESERVED_ENV_PREFIXES)


@dataclass
class EnvPlan:
    effective_env: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def plan_env(
    base: Mapping[str, str],
    user: Mapping[str, str] | None = None,
    system: Mapping[str, str] | None = None,
) -> EnvPlan:
    """Merge env layers; system keys win; reserved keys warn ENV001/ENV002."""

    env = dict(base)
    warnings: list[str] = []
    for layer_name, layer in (("user", user or {}), ("system", system or {})):
        reserved_overridden = [
            k for k in layer if is_reserved_key(k) and k in env and env[k] != layer[k]
        ]
        foreign_reserved = [
            k for k in layer if is_reserved_key(k) and not k.startswith("OSS_CRS_")
        ]
        if reserved_overridden:
            warnings.append(
                f"ENV001 [layer/{layer_name}] Reserved keys were provided; framework-owned "
                f"values override user-provided values: {', '.join(sorted(reserved_overridden))}"
            )
        if foreign_reserved:
            warnings.append(
                f"ENV002 [layer/{layer_name}] User provided reserved namespace keys not owned "
                f"by this phase: {', '.join(sorted(foreign_reserved))}"
            )
        for key, value in layer.items():
            if is_reserved_key(key) and layer_name == "user" and key in env:
                continue
            env[key] = value
    return EnvPlan(effective_env=env, warnings=warnings)


# ---------------------------------------------------------------------------
# Target descriptors + supported_target matcher
# ---------------------------------------------------------------------------

TARGET_LANGUAGES = (
    "c",
    "c++",
    "go",
    "rust",
    "python",
    "jvm",
    "swift",
    "javascript",
    "ruby",
    "lua",
)
TARGET_SANITIZERS = (
    "address",
    "memory",
    "undefined",
    "thread",
    "coverage",
    "introspector",
    "hwaddress",
    "none",
)
TARGET_ARCHS = ("x86_64", "i386", "aarch64")
FUZZING_ENGINES = ("libfuzzer", "afl", "honggfuzz", "centipede", "none", "wycheproof")
TARGET_MODES = ("full", "delta")
CRS_TYPES = (
    "bug-finding",
    "bug-fixing",
    "bug-fixing-ensemble",
    "bug-finding-triage",
    "seed-filter",
    "harness-gen",
    "auditing",
)

SANITIZER_ALIASES = {
    "asan": "address",
    "msan": "memory",
    "ubsan": "undefined",
    "tsan": "thread",
}


def normalize_sanitizer(value: str) -> str:
    text = str(value or "").strip().lower()
    return SANITIZER_ALIASES.get(text, text)


@dataclass
class SupportedTarget:
    mode: tuple[str, ...] = TARGET_MODES
    language: tuple[str, ...] = TARGET_LANGUAGES
    sanitizer: tuple[str, ...] = ("address", "memory", "undefined")
    architecture: tuple[str, ...] = ("x86_64",)
    fuzzing_engine: tuple[str, ...] = ("libfuzzer", "afl", "honggfuzz", "centipede")

    def supports(self, requested: Mapping[str, Any]) -> dict[str, Any]:
        """Real matcher: requested values must be a subset of the declared sets."""

        mismatches: list[str] = []
        mode = str(requested.get("mode") or "full")
        if mode not in self.mode:
            mismatches.append(f"mode {mode}")
        language = str(requested.get("language") or "c")
        if language not in self.language:
            mismatches.append(f"language {language}")
        sanitizer = normalize_sanitizer(str(requested.get("sanitizer") or "address"))
        if sanitizer not in {normalize_sanitizer(s) for s in self.sanitizer}:
            mismatches.append(f"sanitizer {sanitizer}")
        arch = str(requested.get("architecture") or "x86_64")
        if arch not in self.architecture:
            mismatches.append(f"architecture {arch}")
        engine = str(requested.get("fuzzing_engine") or "libfuzzer")
        if engine not in self.fuzzing_engine:
            mismatches.append(f"fuzzing_engine {engine}")
        return {"supported": not mismatches, "mismatches": mismatches}


# ---------------------------------------------------------------------------
# WorkDir layout
# ---------------------------------------------------------------------------

EXCHANGE_DIR_NAMES = ("povs", "seeds", "bug-candidates", "reports", "patches", "diffs")
UNHARNESSED = "OSS_CRS_UNHARNESSED"


@dataclass
class WorkDir:
    root: Path

    def build_dir(
        self, sanitizer: str, build_id: str, target_key: str, crs_name: str
    ) -> Path:
        return (
            self.root
            / sanitizer
            / "builds"
            / build_id
            / "crs"
            / crs_name
            / target_key
            / "BUILD_OUT_DIR"
        )

    def run_dir(
        self, run_id: str, target_key: str, harness: str, crs_name: str
    ) -> Path:
        return (
            self.root
            / "runs"
            / run_id
            / "crs"
            / crs_name
            / target_key
            / "SUBMIT_DIR"
            / (harness or UNHARNESSED)
        )

    def exchange_dir(self, run_id: str, target_key: str, harness: str) -> Path:
        return (
            self.root
            / "runs"
            / run_id
            / "EXCHANGE_DIR"
            / target_key
            / (harness or UNHARNESSED)
        )

    def spend_report(self, run_id: str) -> Path:
        return self.root / "runs" / run_id / "spend" / "litellm-spend-report.json"


# ---------------------------------------------------------------------------
# SARIF bug candidate validation
# ---------------------------------------------------------------------------

SARIF_VERSION = "2.1.0"


def validate_bug_candidate_sarif(document: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a SARIF 2.1 bug-candidate document -> ``{ok, errors, candidates}``."""

    errors: list[str] = []
    candidates: list[dict[str, Any]] = []
    if not isinstance(document, Mapping):
        return {"ok": False, "errors": ["document must be an object"], "candidates": []}
    if str(document.get("version") or "") != SARIF_VERSION:
        errors.append(f"version must be {SARIF_VERSION}")
    runs = document.get("runs")
    if not isinstance(runs, list) or not runs:
        errors.append("runs must be a non-empty list")
        runs = []
    for r_idx, run in enumerate(runs):
        if not isinstance(run, Mapping):
            errors.append(f"runs[{r_idx}] must be an object")
            continue
        tool = run.get("tool")
        driver = tool.get("driver") if isinstance(tool, Mapping) else None
        if not isinstance(driver, Mapping) or not driver.get("name"):
            errors.append(f"runs[{r_idx}].tool.driver.name is required")
        results = run.get("results")
        if not isinstance(results, list):
            errors.append(f"runs[{r_idx}].results must be a list")
            continue
        for result in results:
            if not isinstance(result, Mapping):
                errors.append("result must be an object")
                continue
            locations: list[dict[str, Any]] = []
            for loc in result.get("locations") or []:
                physical = (
                    loc.get("physicalLocation") if isinstance(loc, Mapping) else None
                )
                if not isinstance(physical, Mapping):
                    continue
                artifact = physical.get("artifactLocation") or {}
                region = physical.get("region") or {}
                uri = str(artifact.get("uri") or "").removeprefix("file:///")
                locations.append(
                    {
                        "file_path": uri,
                        "start_line": int(region.get("startLine") or 0),
                        "end_line": int(
                            region.get("endLine") or region.get("startLine") or 0
                        ),
                        "function_name": str(
                            (physical.get("contextRegion") or {}).get("function_name")
                            or result.get("function_name")
                            or ""
                        ),
                    }
                )
            message = (
                result.get("message")
                if isinstance(result.get("message"), Mapping)
                else {}
            )
            candidates.append(
                {
                    "rule_id": str(result.get("ruleId") or ""),
                    "level": str(result.get("level") or "warning"),
                    "message": str(message.get("text") or ""),
                    "locations": locations,
                }
            )
    return {"ok": not errors, "errors": errors, "candidates": candidates}
