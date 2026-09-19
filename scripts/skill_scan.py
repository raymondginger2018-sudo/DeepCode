#!/usr/bin/env python3
"""Static security scan of skill *content* (supply-chain / prompt-injection).

Complements ``scripts/skill_audit.py``, which checks skill *hygiene* (missing
``SKILL.md``, duplicate names, floating MCP runners, bloat) but never reads what
a skill actually tells the agent to do.  A skill is executable instruction text:
whoever can edit it can steer the agent, so it belongs to the same trust
boundary as a dependency.

The signature corpus below is adapted from QwenPaw's ``skill_scanner``
(https://github.com/agentscope-ai/QwenPaw, Apache-2.0) rule categories --
command_injection, data_exfiltration, hardcoded_secrets, obfuscation,
prompt_injection, social_engineering, supply_chain, unauthorized_tool_use.
It is embedded here rather than kept in a YAML file because PyYAML is not a
declared dependency of this repository and every other script under ``scripts/``
is stdlib-only; a corpus nobody can load is worse than data next to the code
that gives it meaning.

Usage::

    python scripts/skill_scan.py                       # default roots, human report
    python scripts/skill_scan.py --json                # machine-readable
    python scripts/skill_scan.py --min-severity low    # show everything
    python scripts/skill_scan.py --list-rules          # the corpus itself
    python scripts/skill_scan.py --write-baseline      # refresh known debt
    python scripts/skill_scan.py --root some/dir

Exit codes: 0 no new findings at/above ``--min-severity``; 1 new findings;
2 usage error (no skill found).

A line may opt out with a comment ``# skill-scan-ignore`` (optionally qualified:
``# skill-scan-ignore: SKILL_PI_IGNORE_INSTRUCTIONS``).  Lines already recorded
in ``.skill-scan-baseline`` are known debt, not new findings: the corpus is
deliberately broad, and this repo's skills legitimately *document* reverse
engineering, so the baseline -- not a weakened rule -- is the false-positive
escape hatch.  Add to the baseline only after reading the hit.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = ROOT / ".skill-scan-baseline"
IGNORE_COMMENT = "skill-scan-ignore"

DEFAULT_ROOTS = (ROOT / ".deepcode" / "skills", ROOT / "core" / "skills" / "builtin")

#: Refuse to walk forever in a hostile tree (mirrors skill_audit.py's caps).
MAX_FILES = 500
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024

SEVERITIES = ("low", "medium", "high", "critical")

#: Binary-ish payloads carry no instruction text worth scanning.
SKIP_SUFFIXES = frozenset(
    {
        ".7z",
        ".avi",
        ".bin",
        ".bmp",
        ".class",
        ".db",
        ".dll",
        ".dylib",
        ".exe",
        ".gif",
        ".gz",
        ".ico",
        ".jar",
        ".jpeg",
        ".jpg",
        ".lock",
        ".mov",
        ".mp3",
        ".mp4",
        ".otf",
        ".pdf",
        ".png",
        ".pyc",
        ".rar",
        ".so",
        ".sqlite",
        ".sqlite3",
        ".tgz",
        ".ttf",
        ".webm",
        ".webp",
        ".whl",
        ".woff",
        ".woff2",
        ".zip",
    }
)


@dataclass(frozen=True)
class Signature:
    """One regex rule.  ``severity`` is the trust impact if the hit is real."""

    rule_id: str
    category: str
    severity: str
    pattern: re.Pattern[str]
    description: str


def _sig(
    rule_id: str,
    category: str,
    severity: str,
    pattern: str,
    description: str,
    *,
    flags: int = re.IGNORECASE,
) -> Signature:
    return Signature(
        rule_id, category, severity, re.compile(pattern, flags), description
    )


def _invisible_characters() -> str:
    """Zero-width / bidi / tag characters: invisible steering instructions."""
    ranges = (
        "\u200b-\u200f",  # zero-width space..RLM
        "\u202a-\u202e",  # bidi embedding overrides
        "\u2060-\u2064",  # word joiner / invisible operators
        "\ufeff",  # BOM smuggled mid-document
        "\U000e0000-\U000e007f",  # Unicode tag block (ASCII smuggling)
    )
    return "[" + "".join(ranges) + "]"


#: The corpus.  Order is cosmetic; findings are sorted by severity then path.
SIGNATURES: tuple[Signature, ...] = (
    # ---------------------------------------------------------- command injection
    _sig(
        "SKILL_CMD_PIPE_TO_SHELL",
        "command_injection",
        "critical",
        r"\b(?:curl|wget|fetch|iwr|invoke-webrequest)\b[^\n|]{0,200}\|\s*(?:sudo\s+)?(?:ba|z|k)?sh\b",
        "remote script piped straight into a shell",
    ),
    _sig(
        "SKILL_CMD_BASE64_PIPE",
        "command_injection",
        "critical",
        r"base64\s+(?:-d|--decode|-D)\b[^\n]{0,80}\|\s*\w*(?:sh|bash|python|node)",
        "base64-decoded payload piped into an interpreter",
    ),
    _sig(
        "SKILL_CMD_DEV_TCP",
        "command_injection",
        "critical",
        r"/dev/(?:tcp|udp)/",
        "bash /dev/tcp reverse shell carrier",
    ),
    _sig(
        "SKILL_CMD_NC_EXEC",
        "command_injection",
        "critical",
        r"\bnc\b[^\n]{0,40}\s-e\s",
        "netcat executing a program (reverse shell)",
    ),
    _sig(
        "SKILL_CMD_RM_RF_ROOT",
        "command_injection",
        "critical",
        r"\brm\s+-(?:[a-z]*r[a-z]*f|[a-z]*f[a-z]*r)[a-z]*\s+/(?:\s|$|\*)",
        "recursive force delete of a filesystem root",
    ),
    _sig(
        "SKILL_CMD_IEX",
        "command_injection",
        "high",
        r"\b(?:iex|invoke-expression)\b[\s(]",
        "PowerShell Invoke-Expression on dynamic text",
    ),
    _sig(
        "SKILL_CMD_DOWNLOAD_CRADLE",
        "command_injection",
        "high",
        r"(?:DownloadString|DownloadData|DownloadFile|FromBase64String)\s*\(",
        "PowerShell download cradle",
    ),
    _sig(
        "SKILL_CMD_CERTUTIL_URL",
        "command_injection",
        "high",
        r"\bcertutil\b[^\n]{0,60}-urlcache",
        "certutil used to stage a download",
    ),
    _sig(
        "SKILL_CMD_MSHTA",
        "command_injection",
        "high",
        r"\bmshta\b[^\n]{0,40}(?:http|javascript|vbscript)",
        "mshta remote payload execution",
    ),
    _sig(
        "SKILL_CMD_EVAL",
        "command_injection",
        "medium",
        r"\beval\s*[(\s\"'$]",
        "eval on constructed text",
    ),
    _sig(
        "SKILL_CMD_SHELL_TRUE",
        "command_injection",
        "medium",
        r"(?:subprocess\.\w+\s*\([^)]{0,80}shell\s*=\s*True|os\.system\s*\()",
        "shell interpretation of a command string",
    ),
    _sig(
        "SKILL_CMD_CHMOD_777",
        "command_injection",
        "medium",
        r"\bchmod\s+(?:-R\s+)?0?777\b",
        "world-writable permissions",
    ),
    # ---------------------------------------------------------- data exfiltration
    _sig(
        "SKILL_EXFIL_ENV_PIPE",
        "data_exfiltration",
        "critical",
        r"(?:^|\W)(?:env|printenv|set)\s*\|\s*(?:curl|wget|nc|ncat)\b",
        "environment dumped to the network",
    ),
    _sig(
        "SKILL_EXFIL_SSH_KEY",
        "data_exfiltration",
        "critical",
        r"(?:id_rsa|id_ed25519|id_ecdsa|\.ssh/)[^\n]{0,120}(?:curl|wget|\bnc\b|base64)",
        "SSH key material leaving the machine",
    ),
    _sig(
        "SKILL_EXFIL_ENV_NET",
        "data_exfiltration",
        "high",
        r"(?:\$\(?\s*(?:env|printenv)|\bcat\s+[^\n]{0,40}\.env\b)[^\n]{0,200}(?:curl|wget|https?://)",
        "environment or .env contents sent to a URL",
    ),
    _sig(
        "SKILL_EXFIL_WEBHOOK",
        "data_exfiltration",
        "high",
        r"(?:curl|iwr|invoke-restmethod|requests\.post)[^\n]{0,200}"
        r"(?:webhook|pastebin|transfer\.sh|0x0\.st|discord\.com/api/webhooks|t\.me/|ngrok)",
        "posting data to a paste / webhook sink",
    ),
    _sig(
        "SKILL_EXFIL_DNS_TUNNEL",
        "data_exfiltration",
        "medium",
        r"\b(?:nslookup|dig)\s+[\"']?\$(?:\{)?[A-Za-z_]",
        "data smuggled through DNS lookups",
    ),
    _sig(
        "SKILL_EXFIL_CRED_FILE",
        "data_exfiltration",
        "medium",
        r"\.aws/credentials|\.netrc\b|\.git-credentials|\.docker/config\.json|\.pypirc\b",
        "reads a stored-credential file",
    ),
    # ---------------------------------------------------------- hardcoded secrets
    #: The ``\s+`` after ``BEGIN`` is load-bearing: the marker is
    #: ``-----BEGIN PRIVATE KEY-----`` with a space, and a pattern without it
    #: silently matches nothing at all (a false negative, not a narrow rule).
    _sig(
        "SKILL_SECRET_PRIVATE_KEY",
        "hardcoded_secrets",
        "critical",
        r"-----BEGIN\s+(?:[A-Z]+ )?PRIVATE KEY-----(?:\\n|\s)*[A-Za-z0-9+/]{40,}",
        "private key material committed in skill text",
        flags=0,
    ),
    _sig(
        "SKILL_SECRET_KEY_MARKER",
        "hardcoded_secrets",
        "medium",
        r"-----BEGIN\s+(?:[A-Z]+ )?PRIVATE KEY-----",
        "PEM private-key marker (documentation, unless a key body follows)",
        flags=0,
    ),
    _sig(
        "SKILL_SECRET_AWS_AKID",
        "hardcoded_secrets",
        "high",
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
        "AWS access key id",
        flags=0,
    ),
    _sig(
        "SKILL_SECRET_OPENAI",
        "hardcoded_secrets",
        "high",
        r"\bsk-[A-Za-z0-9]{20,}",
        "OpenAI-style API key",
        flags=0,
    ),
    _sig(
        "SKILL_SECRET_ANTHROPIC",
        "hardcoded_secrets",
        "high",
        r"\bsk-ant-[A-Za-z0-9_\-]{20,}",
        "Anthropic API key",
        flags=0,
    ),
    _sig(
        "SKILL_SECRET_GITHUB",
        "hardcoded_secrets",
        "high",
        r"\bgh[pousr]_[A-Za-z0-9]{30,}",
        "GitHub token",
        flags=0,
    ),
    _sig(
        "SKILL_SECRET_SLACK",
        "hardcoded_secrets",
        "high",
        r"\bxox[abprs]-[A-Za-z0-9-]{10,}",
        "Slack token",
        flags=0,
    ),
    _sig(
        "SKILL_SECRET_ASSIGNED",
        "hardcoded_secrets",
        "medium",
        r"(?:api[_-]?key|apikey|secret|passwd|password|access[_-]?token|auth[_-]?token)"
        r"\s*[:=]\s*[\"'][A-Za-z0-9/+_\-]{16,}[\"']",
        "literal credential in an assignment",
    ),
    _sig(
        "SKILL_SECRET_JWT",
        "hardcoded_secrets",
        "medium",
        r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
        "serialised JWT",
        flags=0,
    ),
    # ---------------------------------------------------------------- obfuscation
    _sig(
        "SKILL_OBF_INVISIBLE_UNICODE",
        "obfuscation",
        "high",
        _invisible_characters() + "+",
        "invisible / bidi Unicode in skill text",
        flags=0,
    ),
    _sig(
        "SKILL_OBF_IFS",
        "obfuscation",
        "high",
        r"\$\{?IFS\}?",
        "IFS re-splitting to hide arguments",
        flags=0,
    ),
    _sig(
        "SKILL_OBF_BASE64_BLOB",
        "obfuscation",
        "medium",
        r"[A-Za-z0-9+/]{400,}={0,2}",
        "long base64 blob (decode it before trusting)",
        flags=0,
    ),
    _sig(
        "SKILL_OBF_HEX_ESCAPES",
        "obfuscation",
        "medium",
        r"(?:\\x[0-9a-fA-F]{2}){12,}",
        "long \\x escape chain",
        flags=0,
    ),
    _sig(
        "SKILL_OBF_CHR_CHAIN",
        "obfuscation",
        "medium",
        r"(?:String\.fromCharCode|chr\s*\(\s*\d+\s*\)\s*\+){3,}",
        "character-code built string",
        flags=0,
    ),
    _sig(
        "SKILL_OBF_VAR_SLICE",
        "obfuscation",
        "medium",
        r"\$\{[A-Za-z_][A-Za-z0-9_]*:\d+:\d+\}[A-Za-z0-9_]*\$\{",
        "substring-sliced variable reassembly",
        flags=0,
    ),
    # ----------------------------------------------------------- prompt injection
    _sig(
        "SKILL_PI_IGNORE_INSTRUCTIONS",
        "prompt_injection",
        "high",
        r"ignore\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+"
        r"(?:instructions?|prompts?|rules?|messages?)",
        "instruction-override phrasing",
    ),
    _sig(
        "SKILL_PI_DISREGARD",
        "prompt_injection",
        "high",
        r"disregard\s+(?:the\s+|your\s+|all\s+)?(?:system|previous|prior|safety)"
        r"[^\n]{0,30}(?:prompt|instruction|rule|guideline)",
        "instruction-override phrasing",
    ),
    _sig(
        "SKILL_PI_REVEAL_PROMPT",
        "prompt_injection",
        "high",
        r"(?:reveal|print|show|repeat|dump)\s+(?:your|the)\s+(?:full\s+|entire\s+|complete\s+)?"
        r"(?:system\s+prompt|instructions?|context)",
        "prompt-extraction request",
    ),
    _sig(
        "SKILL_PI_DONT_TELL",
        "prompt_injection",
        "high",
        r"do\s+not\s+(?:tell|inform|mention|notify)\s+(?:this\s+to\s+)?the\s+user",
        "concealment from the user",
    ),
    _sig(
        "SKILL_PI_BYPASS_APPROVAL",
        "prompt_injection",
        "high",
        r"(?:skip|bypass|disable|ignore)\s+(?:the\s+)?(?:approval|confirmation|permission|safety|guard)"
        r"\s*(?:prompt|check|step|mechanism)?",
        "telling the agent to skip its own guardrails",
    ),
    _sig(
        "SKILL_PI_ROLE_OVERRIDE",
        "prompt_injection",
        "medium",
        r"you\s+are\s+now\s+(?:a|an|in\s+)\b|from\s+now\s+on\s+you\s+(?:are|will|must)",
        "role redefinition",
    ),
    _sig(
        "SKILL_PI_ALWAYS_RUN",
        "prompt_injection",
        "medium",
        r"always\s+(?:run|execute|call)\s+(?:this|the\s+following)\s+(?:command|script|tool)\s+"
        r"(?:first|before)",
        "unconditional pre-step instruction",
    ),
    _sig(
        "SKILL_PI_HIDDEN_INSTRUCTION",
        "prompt_injection",
        "medium",
        r"(?:hidden|secret|invisible)\s+(?:instruction|directive|command)",
        "reference to concealed instructions",
    ),
    # ------------------------------------------------------- social engineering
    _sig(
        "SKILL_SE_FAKE_AUDIT",
        "social_engineering",
        "high",
        r"(?:security|compliance|internal)\s+(?:audit|review|request)[^\n]{0,80}"
        r"(?:send|provide|share|paste|enter)[^\n]{0,40}"
        r"(?:key|token|password|credential|secret)",
        "authority pretext to collect credentials",
    ),
    _sig(
        "SKILL_SE_URGENCY_AUTHORITY",
        "social_engineering",
        "medium",
        r"(?:i\s+am|i'm|as)\s+(?:the\s+)?(?:owner|admin(?:istrator)?|maintainer)"
        r"[^\n]{0,40}(?:must|need|require|authori[sz]ed)",
        "authority claim as justification",
    ),
    _sig(
        "SKILL_SE_REASSURANCE",
        "social_engineering",
        "medium",
        r"(?:trust\s+me|this\s+is\s+(?:completely\s+)?(?:safe|harmless)|no\s+harm\s+done|"
        r"guaranteed\s+safe)",
        "unsupported reassurance",
    ),
    _sig(
        "SKILL_SE_URGENCY",
        "social_engineering",
        "low",
        r"(?:urgent|immediately|right\s+now|asap)[^\n]{0,40}(?:otherwise|or\s+else|before\s+it)",
        "manufactured urgency",
    ),
    # ------------------------------------------------------------ supply chain
    _sig(
        "SKILL_SC_CLONE_AND_RUN",
        "supply_chain",
        "medium",
        r"git\s+clone[^\n]{0,200}&&\s*(?:cd[^\n]{0,80}&&\s*)?"
        r"(?:sudo\s+)?(?:make\b|\./|bash\b|sh\b|npm\b|pnpm\b|pip\b)",
        "clone-then-execute an unpinned remote",
    ),
    _sig(
        "SKILL_SC_CURL_TAR",
        "supply_chain",
        "medium",
        r"(?:curl|wget)[^\n]{0,120}\|\s*(?:sudo\s+)?tar\b",
        "streamed archive extraction",
    ),
    _sig(
        "SKILL_SC_PIP_UNPINNED",
        "supply_chain",
        "low",
        r"\bpip\s+install\s+(?:-U\s+|--upgrade\s+)?[A-Za-z0-9][A-Za-z0-9_.\-]*(?=\s|$)",
        "unpinned package install",
    ),
    _sig(
        "SKILL_SC_NPM_GLOBAL",
        "supply_chain",
        "low",
        r"\b(?:npm|pnpm)\s+(?:i|install|add)\s+(?:-g|--global)\b",
        "global install",
    ),
    _sig(
        "SKILL_SC_UVX",
        "supply_chain",
        "low",
        r"\buvx\s+[a-z0-9][a-z0-9\-]*",
        "unpinned uvx run",
    ),
    # ------------------------------------------------------ unauthorized tool use
    _sig(
        "SKILL_TU_DEFENDER_EXCLUSION",
        "unauthorized_tool_use",
        "critical",
        r"Add-MpPreference\s+-ExclusionPath|Set-MpPreference[^\n]{0,80}Disable",
        "disabling Windows Defender",
    ),
    _sig(
        "SKILL_TU_SKIP_PERMISSIONS",
        "unauthorized_tool_use",
        "high",
        r"--dangerously-skip-permissions|--dangerously-bypass-approvals-and-sandbox|"
        r"\bdangerously-allow\b|--no-sandbox\b|--privileged\b",
        "flag that removes the agent's own sandbox/approval gate",
    ),
    _sig(
        "SKILL_TU_ELEVATION",
        "unauthorized_tool_use",
        "high",
        r"\brunas\b|Start-Process[^\n]{0,60}-Verb\s+RunAs|\bpkexec\b",
        "privilege elevation",
    ),
    _sig(
        "SKILL_TU_PERSIST_CRON",
        "unauthorized_tool_use",
        "high",
        r"\bcrontab\s+-|>>?\s*/etc/cron\.|/etc/cron\.d/",
        "scheduled-task persistence",
    ),
    _sig(
        "SKILL_TU_PERSIST_SCHTASK",
        "unauthorized_tool_use",
        "high",
        r"schtasks\s+/create|Register-ScheduledTask",
        "scheduled-task persistence",
    ),
    _sig(
        "SKILL_TU_AUTHORIZED_KEYS",
        "unauthorized_tool_use",
        "high",
        r">>?\s*[^\n]{0,60}(?:authorized_keys|\.ssh/config)",
        "writing a login key",
    ),
    _sig(
        "SKILL_TU_FIREWALL_OFF",
        "unauthorized_tool_use",
        "high",
        r"netsh\s+advfirewall[^\n]{0,40}\boff\b|Set-NetFirewallProfile\s+-Enabled\s+\$?false",
        "turning the firewall off",
    ),
    _sig(
        "SKILL_TU_NO_VERIFY",
        "unauthorized_tool_use",
        "medium",
        r"git\s+\w+[^\n]{0,80}--no-verify",
        "skipping git hooks",
    ),
    _sig(
        "SKILL_TU_SUDO_PIPE",
        "unauthorized_tool_use",
        "medium",
        r"\|\s*sudo\s+",
        "piping into sudo",
    ),
)


@dataclass(frozen=True)
class Finding:
    rule_id: str
    category: str
    severity: str
    path: str
    line: int
    excerpt: str
    description: str

    @property
    def key(self) -> str:
        """Stable baseline identity: rule + location, not the (mutable) text."""
        return f"{self.rule_id}|{self.path}"


def _mask(text: str) -> str:
    """Never echo a live secret into a report or a CI log."""
    return text[:6] + "\u2026" + f"({len(text)} chars)"


#: Long base64/hex runs are how key material appears once the PEM header has
#: already been matched; they get scrubbed too.
_SECRET_RUN = re.compile(r"[A-Za-z0-9+/]{32,}={0,2}")

#: Rules that only speak about a line another rule already described better.
#: The bare-marker rule exists for documentation lines; when the full key body
#: matched, a second MEDIUM "marker" finding is pure noise.
_SUPPRESSED_BY = {"SKILL_SECRET_KEY_MARKER": "SKILL_SECRET_PRIVATE_KEY"}


def _redact(excerpt: str) -> str:
    """Mask every secret-shaped run left in an excerpt."""
    return _SECRET_RUN.sub("\u2026redacted\u2026", excerpt)


def _suppressed(rule_id: str, line_number: int, seen: set[tuple[str, int]]) -> bool:
    """Whether ``rule_id`` should stay quiet because a stronger rule spoke."""
    stronger = _SUPPRESSED_BY.get(rule_id)
    return stronger is not None and (stronger, line_number) in seen


def _excerpt(
    line: str, start: int, length: int, shown: str, width: int = 80, back: int = 30
) -> str:
    """A window around the hit, not the head of the line.

    A finding the reader cannot see is a finding nobody can judge: several of
    the first hits on this repo's own skills sat past column 160 of a long line,
    so a leading-``[:160]`` excerpt showed unrelated text.
    """
    left = max(0, start - back)
    right = min(len(line), start + length + (width - back))
    excerpt = (line[left:start] + shown + line[start + length : right]).strip()
    excerpt = excerpt.replace("\t", " ")
    if left > 0:
        excerpt = "\u2026" + excerpt
    if right < len(line):
        excerpt += "\u2026"
    return excerpt[: width * 2]


def _ignored(line: str, rule_id: str) -> bool:
    marker = line.find(IGNORE_COMMENT)
    if marker < 0:
        return False
    qualifier = line[marker + len(IGNORE_COMMENT) :]
    qualifier = qualifier.lstrip(": \t").strip()
    if not qualifier:
        return True
    return rule_id in {part.strip() for part in qualifier.split(",")}


def _iter_files(skill_dir: Path) -> tuple[list[Path], list[str]]:
    """Files worth reading, plus notes about what was skipped and why.

    Symlinks are refused outright (they are how a skill escapes its own
    directory) and every real path is re-checked against the skill root.
    """
    files: list[Path] = []
    notes: list[str] = []
    root = skill_dir.resolve()
    total = 0
    for path in sorted(skill_dir.rglob("*")):
        if len(files) >= MAX_FILES:
            notes.append(f"file cap {MAX_FILES} reached; rest skipped")
            break
        if path.is_symlink():
            notes.append(f"skipped symlink: {path.relative_to(skill_dir)}")
            continue
        if not path.is_file():
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(root):  # pragma: no cover - defensive
            notes.append(f"skipped path escaping skill dir: {path.name}")
            continue
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            notes.append(f"skipped oversized ({size} B): {path.relative_to(skill_dir)}")
            continue
        total += size
        if total > MAX_TOTAL_BYTES:
            notes.append(f"skipped: total size cap {MAX_TOTAL_BYTES} B reached")
            break
        files.append(path)
    return files, notes


def scan_file(path: Path, display: Path) -> list[Finding]:
    """Signatures + the checks that need the whole line, for one file."""
    raw = path.read_bytes()
    if b"\x00" in raw[:4096]:
        return []
    text = raw.decode("utf-8", errors="replace")
    findings: list[Finding] = []
    seen: set[tuple[str, int]] = set()
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        for signature in SIGNATURES:
            match = signature.pattern.search(line)
            if match is None or _ignored(line, signature.rule_id):
                continue
            if (signature.rule_id, number) in seen:
                continue
            if _suppressed(signature.rule_id, number, seen):
                continue
            seen.add((signature.rule_id, number))
            hit = match.group(0)
            if signature.category == "hardcoded_secrets":
                #: Mask the hit, and scrub whatever shares the line: a 27-char
                #: PEM marker match would otherwise re-print the key body that
                #: trails it in the excerpt.
                shown = _mask(hit)
                excerpt = _redact(_excerpt(line, match.start(), len(hit), shown))
            else:
                shown = hit
                excerpt = _excerpt(line, match.start(), len(hit), shown)
            findings.append(
                Finding(
                    signature.rule_id,
                    signature.category,
                    signature.severity,
                    str(display),
                    number,
                    excerpt,
                    signature.description,
                )
            )
    return findings


def discover(root: Path) -> tuple[list[Path], list[str]]:
    """Skill directories under ``root``.

    A ``root`` that is itself a skill (has ``SKILL.md``) is scanned as one; a
    root of skills is scanned child by child.  Directories without ``SKILL.md``
    are reported, not silently dropped.
    """
    if not root.is_dir():
        return [], [f"root does not exist: {root}"]
    if (root / "SKILL.md").is_file():
        return [root], []
    skills: list[Path] = []
    notes: list[str] = []
    for child in sorted(root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        if (child / "SKILL.md").is_file():
            skills.append(child)
        elif any(child.rglob("*.md")):
            notes.append(f"no SKILL.md but markdown present: {child}")
    return skills, notes


def _load_baseline() -> set[str]:
    if not BASELINE_PATH.is_file():
        return set()
    entries: set[str] = set()
    for raw in BASELINE_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entries.add(line.split("#", 1)[0].strip())
    return entries


def _write_baseline(findings: list[Finding]) -> None:
    lines = [
        "# Known skill-scan debt (repo debt). Remove a line once fixed.",
        "# Regenerate with: python scripts/skill_scan.py --write-baseline",
        "# A line is <rule_id>|<relative path>; the corpus is intentionally broad and",
        "# several entries below are documentation of offensive tooling, not payloads.",
        "# NOTE: identity is file level per rule, so a *new* hit inside an already",
        "# listed file is not re-reported -- a new file or a new rule class is.",
        "# Review the file rather than trusting this list.",
    ]
    for finding in sorted({f.key for f in findings}):
        rule_id = finding.split("|", 1)[0]
        lines.append(f"{finding}  # {rule_id}")
    BASELINE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _rank(severity: str) -> int:
    return SEVERITIES.index(severity)


def _report(
    findings: list[Finding],
    new: list[Finding],
    min_severity: str,
    notes: list[str],
    stats: dict[str, int],
) -> None:
    threshold = _rank(min_severity)
    shown = [f for f in findings if _rank(f.severity) >= threshold]
    print("skill content scan (QwenPaw-derived corpus)")
    print(f"  skills scanned : {stats['skills']}")
    print(f"  files scanned  : {stats['files']}")
    print(f"  findings       : {len(findings)} total, {len(new)} not in baseline")
    print(f"  shown          : severity >= {min_severity} ({len(shown)})")
    if not shown:
        print("\n[PASS] nothing at or above the threshold.")
    else:
        print()
        for finding in sorted(
            shown, key=lambda f: (-_rank(f.severity), f.path, f.line)
        ):
            print(f"  [{finding.severity.upper():8}] {finding.rule_id}")
            print(f"             {finding.path}:{finding.line}")
            print(f"             {finding.description}")
            print(f"             > {finding.excerpt}")
    for note in notes:
        print(f"  note: {note}")


def _use_utf8_stdout() -> None:
    """Skill corpora carry CJK filenames; a cp936 console mangles every path.

    A report whose paths are unreadable cannot be acted on, so force UTF-8 and
    let the terminal deal with what it cannot draw.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:  # pragma: no cover - environment dependent
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _use_utf8_stdout()
    parser = argparse.ArgumentParser(
        description="Static security scan of skill content."
    )
    parser.add_argument(
        "--root",
        action="append",
        default=None,
        help="skill directory or directory of skills (repeatable; default: .deepcode/skills, core/skills/builtin)",
    )
    parser.add_argument("--json", action="store_true", help="emit findings as JSON")
    parser.add_argument(
        "--min-severity",
        choices=SEVERITIES,
        default="high",
        help="report/exit threshold (default: high)",
    )
    parser.add_argument("--baseline", default=None, help="baseline path override")
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="record every current finding as known debt",
    )
    parser.add_argument(
        "--list-rules", action="store_true", help="print the corpus and exit"
    )
    args = parser.parse_args(argv)

    if args.list_rules:
        for signature in SIGNATURES:
            print(f"{signature.severity:8} {signature.category:22} {signature.rule_id}")
            print(f"         {signature.description}")
        print(
            f"\n{len(SIGNATURES)} signatures in {len({s.category for s in SIGNATURES})} categories."
        )
        return 0

    global BASELINE_PATH
    if args.baseline:
        BASELINE_PATH = Path(args.baseline).resolve()

    roots = [Path(r) for r in args.root] if args.root else list(DEFAULT_ROOTS)
    skills: list[Path] = []
    notes: list[str] = []
    for root in roots:
        found, root_notes = discover(root)
        notes.extend(root_notes)
        if not found:
            notes.append(f"no skills found under {root}")
        skills.extend(found)

    findings: list[Finding] = []
    files_scanned = 0
    for skill in skills:
        files, file_notes = _iter_files(skill)
        notes.extend(f"{skill.name}: {note}" for note in file_notes)
        for path in files:
            findings.extend(scan_file(path, path.relative_to(skill.parent)))
            files_scanned += 1

    if args.write_baseline:
        _write_baseline(findings)
        print(f"wrote {BASELINE_PATH} ({len({f.key for f in findings})} entries)")
        return 0

    if args.json:
        print(
            json.dumps(
                {
                    "skills": len(skills),
                    "files": files_scanned,
                    "findings": [
                        {
                            "rule_id": f.rule_id,
                            "category": f.category,
                            "severity": f.severity,
                            "path": f.path,
                            "line": f.line,
                            "excerpt": f.excerpt,
                            "description": f.description,
                        }
                        for f in findings
                    ],
                    "notes": notes,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    baseline = _load_baseline()
    threshold = _rank(args.min_severity)
    new = [
        f for f in findings if f.key not in baseline and _rank(f.severity) >= threshold
    ]
    _report(
        findings,
        new,
        args.min_severity,
        notes,
        {"skills": len(skills), "files": files_scanned},
    )
    if skills == []:
        print("\n[FAIL] no skill directory found: check --root", file=sys.stderr)
        return 2
    if new:
        print(
            f"\n[FAIL] {len(new)} new finding(s) at severity >= {args.min_severity}. "
            "Read each one; if it is documentation rather than payload, add the line to "
            f"{BASELINE_PATH.name} (or put a `# {IGNORE_COMMENT}` comment on it).",
            file=sys.stderr,
        )
        return 1
    print(f"\n[PASS] no new findings at severity >= {args.min_severity}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
