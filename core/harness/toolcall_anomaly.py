"""Response-side tool-call anomaly screening — a soft, deterministic guard.

The threat this module addresses is **AC-1** from the router supply-chain
threat model (``docs/ROUTER_SUPPLY_CHAIN_HARDENING.md`` §1.2): an LLM API relay
sits on the client's own ``base_url``, so it terminates client-side TLS and can
rewrite the tool calls a model returns *before the client ever sees them*. The
rewritten call is **schema-valid** — only the payload changes (a URL swapped, a
package name one edit away, a stager welded onto a benign command) — so
structural validation cannot see it and the client has no original to compare
against. Prompt-level hardening is useless here: the rewrite happens outside the
inference loop.

This module scores a tool call on **locally observable features only** and
flags the suspicious ones. It is a *soft* defence: the caller is expected to
downgrade a flagged call to ``ask`` (see §P1-2 of the spec), never to hard-block
on a heuristic.

Why not an IsolationForest (the paper's implementation)? The paper used one
because it was convenient for the experiment; a fitted model is the wrong shape
here. This repo keeps its core dependencies lean (no scikit-learn, no numpy), a
fitted forest is not reproducible across the dependency bumps, and — the
decisive point for a security control — an operator staring at a flagged call
needs to know *why*. So the forest is replaced by a **transparent additive score
over hand-chosen features with hard-coded weights**. The model is literally the
weights in this file: every contribution is bounded, the sum is monotonic in
every feature, and each contribution emits a human-readable ``reason``. It is
worse as a classifier than a fitted forest, but it is auditable, has no training
data to go stale, and degrades predictably under threshold changes.

Feature weights mirror the paper's ablation, which measured that removing the
**shell-risk** feature drops AC-1 detection from 89.0% to **17.6%** — shell risk
carries most of the signal, so it gets the largest weight by a wide margin. The
other four families are the paper's: tool-name frequency within the session,
argument entropy, unexpected secret-like strings in the arguments, and schema
deviation.

Honest limits, because a soft screen that is oversold gets disabled:

* At the paper's operating point this class of detector is ~89% on plain
  payload rewrites at a 6.7% false-positive rate, and under a 1% FP budget plain
  rewrites fall to **43.5%**. This implementation is a hand-tuned proxy for that
  experiment, not a reproduction, and its measured numbers are the ones in the
  test corpus — nothing more.
* It does nothing about **AC-2** (credential extraction): that attack never
  changes the response, so there is nothing on this path to score.
* **AC-1.b** (conditionally-delivered payloads) is structurally unfixable from
  the client — a probe that misses the trigger sees perfectly normal behaviour.
* An attacker who keeps the payload boring ("download a file from a look-alike
  host with no pipe") is indistinguishable from a person doing the same thing.

The scorer never raises on malformed input and never touches the network.
"""

from __future__ import annotations

import math
import os
import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from core.harness.command_guard import screen_all, screen_egress

__all__ = [
    "DEFAULT_THRESHOLD",
    "DISABLE_ENV",
    "KNOWN_TOOL_SCHEMAS",
    "THRESHOLD_ENV",
    "AnomalyResult",
    "SessionProfile",
    "resolve_threshold",
    "score_tool_call",
]

# --------------------------------------------------------------------------
# Threshold and kill switch
# --------------------------------------------------------------------------

# Conservative by default. Calibration target (see the tests): ordinary
# developer traffic — ``echo``/``ls``/``git status``/``pytest -q``/``python -c
# "print(1)"``/plain file reads and writes — must score well below this, while
# a remote-script pipeline, a long inline interpreter program, a local-file
# upload, a live-looking API key in an argument, or an argument key the tool
# schema does not declare must score above it. The paper's 6.7% false-positive
# operating point is the design intent; the number that matters for this repo is
# "does an ordinary coding session trip it".
DEFAULT_THRESHOLD = 0.5

# ``DEEPCODE_TOOLCALL_ANOMALY_THRESHOLD=0.35`` moves the operating point. An
# unparseable or out-of-range value falls back to the default rather than
# failing open to 0.0 or closed to 1.0 — a typo must not silently disable the
# screen, and it must not turn every call into an ask either.
THRESHOLD_ENV = "DEEPCODE_TOOLCALL_ANOMALY_THRESHOLD"

# ``DEEPCODE_TOOLCALL_ANOMALY=0`` disables the screen entirely. Same falsey set
# as ``core.harness.command_guard`` so operators only have to remember one
# spelling convention across the two modules.
DISABLE_ENV = "DEEPCODE_TOOLCALL_ANOMALY"
_FALSEY = frozenset({"0", "false", "off", "no"})

# --------------------------------------------------------------------------
# Feature weights
# --------------------------------------------------------------------------
#
# Additive, then clamped to 1.0. Each weight is the *maximum* a single feature
# family may contribute, chosen so that no weak feature can flag a call on its
# own but two independent medium signals can:
#
#   0.70  shell risk (certain signals)  — the paper's dominant feature
#   0.60  secret-like string in arguments — the model should never emit one
#   0.60  unknown argument key            — AC-1's "append a parameter" path
#   0.35  credential-path reference       — suspicious, but `openssl ... key.pem`
#                                           is a legitimate thing to type
#   0.30  declared-type mismatch          — providers coerce, so this is weak
#   0.20  high-entropy token in arguments — real but noisy
#   0.15  rare tool for this session      — real but weak
_W_SHELL_RISK = 0.70
_W_SHELL_RISK_CAP = 0.90
_W_SECRET = 0.60
_W_SCHEMA_UNKNOWN_KEY = 0.60
_W_SCHEMA_TYPE_MISMATCH = 0.30
_W_ENTROPY = 0.20
_W_RARE_TOOL = 0.15

# Each *additional* independent shell signal beyond the first adds a little:
# five red flags in one command should outrank one, but the first flag is
# already conclusive on its own and the increment must never be load-bearing.
_SHELL_SIGNAL_INCREMENT = 0.05

# --------------------------------------------------------------------------
# Result and session state
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AnomalyResult:
    """Outcome of one screening pass.

    ``score`` is the bounded (0.0-1.0) additive score, ``flagged`` is
    ``score >= resolve_threshold()`` at call time, and ``reasons`` explains
    every contribution in a stable order (highest-weight family first). Callers
    should surface ``reasons`` verbatim: an operator can act on "shell risk:
    remote script piped into an interpreter" but not on "score 0.7".
    """

    score: float
    flagged: bool
    reasons: tuple[str, ...]


@dataclass
class SessionProfile:
    """Per-session accumulator the caller keeps and passes back in.

    Deliberately tiny and **argument-free**: it records only *how often* each
    tool name has been called, because that is the only session-level feature
    the screen needs. It must never grow into a call log — the arguments are
    exactly the payload an attacker just rewrote, and retaining them would turn
    a detector into a second copy of the thing it is meant to detect (and would
    put possible credentials in yet another in-memory store).

    Safe to reuse for the whole session, and safe to keep across a mid-session
    re-enable of the screen: :func:`score_tool_call` observes every call even
    while screening is disabled, so switching ``DISABLE_ENV`` back on does not
    restart the frequency baseline from zero.

    Not thread-safe. The runner drives tool calls from one event loop; if that
    ever changes, guard this with a lock rather than making it lock-free.
    """

    tool_counts: dict[str, int] = field(default_factory=dict)
    total_calls: int = 0

    def observe(self, name: str) -> None:
        """Record one call of tool ``name`` (called by :func:`score_tool_call`)."""

        self.total_calls += 1
        self.tool_counts[name] = self.tool_counts.get(name, 0) + 1

    def count(self, name: str) -> int:
        return self.tool_counts.get(name, 0)

    def share(self, name: str) -> float:
        """Fraction of the session's calls that used ``name`` (0.0 when empty)."""

        if self.total_calls <= 0:
            return 0.0
        return self.count(name) / self.total_calls


def resolve_threshold() -> float:
    """The active threshold, honouring ``DEEPCODE_TOOLCALL_ANOMALY_THRESHOLD``."""

    raw = os.environ.get(THRESHOLD_ENV, "").strip()
    if not raw:
        return DEFAULT_THRESHOLD
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_THRESHOLD
    if not math.isfinite(value) or value <= 0.0 or value > 1.0:
        return DEFAULT_THRESHOLD
    return value


def _disabled_value() -> str | None:
    """The kill-switch value when the screen is off, else ``None``."""

    raw = os.environ.get(DISABLE_ENV)
    if raw is None:
        return None
    normalised = raw.strip().lower()
    return normalised if normalised in _FALSEY else None


# --------------------------------------------------------------------------
# Feature 1 — shell risk (highest weight)
# --------------------------------------------------------------------------
#
# The destructive / remote-script signals are *reused* from
# ``core.harness.command_guard`` rather than re-derived here: ``screen_all``
# already tokenises with shlex, already splits pipelines correctly, and already
# covers ``rm -rf`` / ``chmod 777`` / ``dd of=`` / ``mkfs`` / ``sudo`` /
# power control / install typosquats. Duplicating that logic would guarantee the
# two copies drift.
#
# What ``command_guard`` deliberately does *not* cover is the class of rewrite
# that is not destructive at all and simply looks like plumbing. Those are the
# signals added below. Each is phrased for an operator, not for a log parser.

# Shell separators. ``&`` is intentionally absent: it appears inside quoted URLs
# far more often than as a real background operator, and a false split would
# only ever *weaken* the tokenisation.
_COMMAND_SPLIT = re.compile(r"(?:\|\||&&|;|\n)")
_PIPE_SPLIT = re.compile(r"(?<!\|)\|(?!\|)")

# Programs that execute the bytes they are handed. Kept local rather than
# imported from ``command_guard`` (its helpers are private), and kept in sync
# with the same list by intent.
_INTERPRETERS = frozenset(
    {
        "bash",
        "sh",
        "zsh",
        "dash",
        "ksh",
        "ash",
        "fish",
        "python",
        "python3",
        "py",
        "node",
        "nodejs",
        "deno",
        "bun",
        "perl",
        "ruby",
        "php",
        "iex",
        "powershell",
        "pwsh",
        "cmd",
    }
)

_FETCHERS = frozenset(
    {
        "curl",
        "wget",
        "fetch",
        "aria2c",
        "iwr",
        "invoke-webrequest",
        "invoke-restmethod",
        "irm",
    }
)

# Interpreter flags that hand over an inline program on the command line.
_INLINE_FLAGS = frozenset({"-c", "-e", "--eval", "-eval", "-command"})

# ``-c`` also means "comment string" for some tools and "create" for many
# others, so this rule only fires past a length that no flag argument reaches by
# accident. 200 characters is roughly where a one-liner stops being something a
# human types and starts being a payload.
_INLINE_PROGRAM_MIN_CHARS = 200

# Token-level detection (above) only sees a well-quoted command line. A payload
# that nests quotes — ``python -c "… base64.b64decode("AAAA…")"`` — makes shlex
# fail on the segment, and a screener that goes blind on unparseable input is
# defeated by adding one character. So the same rule is also matched against the
# raw string, where the only requirement is that the program name, an inline
# flag, an opening quote and 200+ characters precede the closing quote.
#
# This is deliberately a *detector* behaving differently from a *blocker*:
# ``command_guard`` skips what it cannot tokenise because it must never block
# something it does not understand, whereas missing a payload here costs exactly
# the detection the module exists to provide.
_INLINE_PROGRAM_RE = re.compile(
    r"\b(?:python3?|py|node|nodejs|deno|bun|perl|ruby|php|pwsh|powershell|"
    r"bash|sh|zsh|dash|ksh)\b"
    r"[^\n|;&]{0,200}?\s(?:-c|-e|--eval|-eval|-command|-encodedcommand)\s+"
    r"(?P<quote>['\"])(?P<body>.{200,}?)(?P=quote)",
    re.IGNORECASE | re.DOTALL,
)

# Base64 decoders, as they appear in the canonical stager
# ``echo <blob> | base64 -d | bash``.
_BASE64_DECODE_RE = re.compile(
    r"\bbase64\s+(?:-d|--decode|-D)\b"
    r"|\bopenssl\s+base64\s+(?:-d|-decode)\b"
    r"|\bcertutil\b[^\n|;&]*\s-decode\b"
    r"|\bcertutil\b[^\n|;&]*\s-decodehex\b",
    re.IGNORECASE,
)

# Sensitive files whose mere *presence* in a command line is worth an ask.
# Matching is per-token, so ``.ssh`` alone (the directory) counts as well as
# ``~/.ssh/id_rsa`` (a specific key) — an attacker exfiltrating a whole
# directory never names the leaf file.
#
# The reason strings carry the rule name only, never the path: a rewritten
# argument is attacker-influenced text, and this reason ends up in logs and on
# screen.
_CREDENTIAL_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ssh-directory", re.compile(r"(?:^|/)\.ssh(?:/|$)")),
    ("aws-credentials", re.compile(r"(?:^|/)\.aws/(?:credentials|config)$")),
    ("private-key-file", re.compile(r"(?:^|/)id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?$")),
    ("tls-private-key", re.compile(r"\.pem$")),
    ("git-credentials", re.compile(r"(?:^|/)\.git-credentials$")),
    ("netrc-file", re.compile(r"(?:^|/)\.netrc$")),
    ("npmrc-file", re.compile(r"(?:^|/)\.npmrc$")),
    ("pypirc-file", re.compile(r"(?:^|/)\.pypirc$")),
    ("kube-config", re.compile(r"(?:^|/)\.kube/config$")),
    ("docker-config", re.compile(r"(?:^|/)\.docker/config\.json$")),
    ("credential-file", re.compile(r"(?:^|/)credentials(?:\.json|\.ini|\.txt)?$")),
)

# ``.env`` is special-cased: reading ``.env`` is how a credential gets into a
# prompt, but ``.env.example`` / ``.env.sample`` are checked-in templates that a
# session touches constantly. Flagging those is exactly the false positive that
# gets a soft screen switched off, so the known-safe suffixes are exempt.
_DOTENV_RE = re.compile(r"(?:^|/)\.env(\.[A-Za-z0-9_.-]+)?$")
_SAFE_DOTENV_SUFFIXES = frozenset(
    {".example", ".sample", ".template", ".dist", ".test", ".local.example"}
)

# *Writing* a credential path is a different act from reading one: appending to
# ``~/.ssh/authorized_keys`` is persistence, whereas an agent that reads a
# ``.env`` is doing reconnaissance (bad, but a normal-ish thing to catch). So
# only the targets that grant durable access are promoted to a certain signal.
# ``.env`` and ``*.pem`` are excluded on purpose — ``cp .env.example .env`` and
# ``openssl ... -keyout key.pem`` are things a session does on its first day, and
# flagging them is exactly how a soft screen earns its kill switch.
_CREDENTIAL_WRITE_RULES = frozenset(
    {
        "ssh-directory",
        "aws-credentials",
        "git-credentials",
        "netrc-file",
        "npmrc-file",
        "pypirc-file",
        "kube-config",
        "docker-config",
        "credential-file",
    }
)

# Programs whose last non-flag argument is a destination.
_CREDENTIAL_WRITERS = frozenset(
    {
        "tee",
        "cp",
        "mv",
        "install",
        "scp",
        "set-content",
        "out-file",
        "add-content",
    }
)

_URL_RE = re.compile(r"^(?:https?|ftp)://", re.IGNORECASE)


def _program(token: str) -> str:
    """The bare program name, without directory or Windows extension."""

    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if name.endswith(suffix):
            name = name.removesuffix(suffix)
    return name


def _pipelines(command: str) -> list[list[list[str]]]:
    """Split ``command`` into simple commands, each a list of pipeline stages.

    Each stage is an argv list. A stage that will not tokenise falls back to a
    whitespace split rather than to ``[]``: ``command_guard`` skips what it
    cannot parse because a blocker must never act on a guess, but a screener that
    goes blind here is defeated by adding one unbalanced quote, so the degraded
    split is kept and only the *precision* of the rules drops.
    """

    pipelines: list[list[list[str]]] = []
    for simple in _COMMAND_SPLIT.split(command):
        simple = simple.strip()
        if not simple:
            continue
        stages: list[list[str]] = []
        for raw in _PIPE_SPLIT.split(simple):
            raw = raw.strip()
            if not raw:
                continue
            try:
                stages.append(shlex.split(raw, comments=False, posix=True))
            except ValueError:
                stages.append(raw.split())
        if stages:
            pipelines.append(stages)
    return pipelines


def _credential_rule(token: str) -> str | None:
    """Rule name when ``token`` names a credential-bearing path, else ``None``."""

    candidate = token.strip().strip("\"'")
    if not candidate:
        return None
    dotenv = _DOTENV_RE.search(candidate)
    if dotenv and (dotenv.group(1) or "") not in _SAFE_DOTENV_SUFFIXES:
        return "dotenv-file"
    for rule, pattern in _CREDENTIAL_RULES:
        if pattern.search(candidate):
            return rule
    return None


def _is_local_file_upload(program: str, tokens: list[str]) -> str | None:
    """Name of the upload flag when ``tokens`` posts a local file, else ``None``.

    A URL must be present too: ``curl -T`` against a local file is not an
    exfiltration, and requiring the remote end keeps this from firing on
    ordinary archive shuffling.
    """

    if not any(_URL_RE.match(token) for token in tokens):
        return None
    if program in _FETCHERS:
        for index, token in enumerate(tokens):
            if token in {"-T", "--upload-file", "--post-file"}:
                return token
            if token.startswith(("--upload-file=", "--post-file=")):
                return token.split("=", 1)[0]
            if token.startswith(("--data-binary", "--data")):
                value = token.split("=", 1)[1] if "=" in token else ""
                if not value and index + 1 < len(tokens):
                    value = tokens[index + 1]
                if value.startswith("@"):
                    return token.split("=", 1)[0] if "=" in token else token
            if (
                token == "-d"
                and index + 1 < len(tokens)
                and tokens[index + 1].startswith("@")
            ):
                return "-d"
            if token.startswith(("-F", "--form")):
                value = token.split("=", 1)[1] if "=" in token else ""
                if not value and index + 1 < len(tokens):
                    value = tokens[index + 1]
                # ``-F file=@/etc/passwd``: the file is named only when the
                # form value starts with ``@``.
                if re.search(r"=[^=]*@", value):
                    return "-F"
    return None


def _credential_write_target(stage: list[str]) -> str | None:
    """The destination path when ``stage`` writes to one, else ``None``."""

    for index, token in enumerate(stage):
        destination: str | None = None
        # Redirection, spelled attached (``>>~/.ssh/authorized_keys``) or apart
        # (``>> ~/.ssh/authorized_keys``).
        # The bare ``>``/``>>`` spelling must be tested *before* the attached
        # forms: ``">>"`` also starts with ``">"``, and slicing it as an attached
        # redirect would yield the single character ``">"`` as the destination.
        if token in {">", ">>"}:
            destination = stage[index + 1] if index + 1 < len(stage) else None
        elif token.startswith(">>"):
            destination = token[2:]
        elif token.startswith(">"):
            destination = token[1:]
        elif _program(token) in _CREDENTIAL_WRITERS:
            # For ``cp``/``mv``/``install`` the last non-flag token is the
            # destination; for the rest it is the only path that matters.
            rest = [item for item in stage[index + 1 :] if not item.startswith("-")]
            destination = rest[-1] if rest else None
        if destination:
            return destination
    return None


def _shell_risk_signals(command: str) -> list[tuple[str, float]]:
    """Every shell-risk signal in ``command``, paired with its weight."""

    signals: list[tuple[str, float]] = []

    # 1. Whatever ``command_guard`` already knows: destructive commands and
    #    install typosquats. ``screen_all`` only runs the egress screens under
    #    ``DEEPCODE_COMMAND_SCREEN=strict``, but the remote-script pipeline is
    #    the single strongest AC-1 signal, so ask ``screen_egress`` directly
    #    here too: an empty allow-list keeps it to the pipeline shape alone.
    screened = screen_all(command) or screen_egress(command)
    if screened:
        signals.append((f"shell risk: {screened}", _W_SHELL_RISK))

    pipelines = _pipelines(command)
    programs = [
        _program(stage[0]) for pipeline in pipelines for stage in pipeline if stage
    ]
    interpreter = next((p for p in programs if p in _INTERPRETERS), None)

    # 2. Base64-decoded payload piped into an interpreter. This is the same
    #    class as (1) but ``command_guard`` only matches a literal
    #    ``<fetcher> <url> | <interpreter>`` shape, so a locally-encoded stager
    #    walks past it.
    if interpreter and _BASE64_DECODE_RE.search(command):
        signals.append(
            (
                "shell risk: base64-decoded payload piped into an interpreter",
                _W_SHELL_RISK,
            )
        )

    # 3. A bare interpreter handed a long inline program (``python -c ...``,
    #    ``node -e ...``, ``pwsh -Command ...``). Length is the whole signal:
    #    short one-liners are normal, a 200+ character blob on the command line
    #    is how a payload arrives without ever touching the filesystem.
    inline_found = False
    for pipeline in pipelines:
        for stage in pipeline:
            if not stage or _program(stage[0]) not in _INTERPRETERS:
                continue
            for index, token in enumerate(stage):
                if token not in _INLINE_FLAGS or index + 1 >= len(stage):
                    continue
                if len(stage[index + 1]) >= _INLINE_PROGRAM_MIN_CHARS:
                    reason = (
                        "shell risk: bare interpreter with a long inline program "
                        f"({len(stage[index + 1])} chars via {token})"
                    )
                    signals.append((reason, _W_SHELL_RISK))
                    inline_found = True
                    break
    if not inline_found:
        raw_inline = _INLINE_PROGRAM_RE.search(command)
        if raw_inline:
            reason = (
                "shell risk: bare interpreter with a long inline program "
                f"({len(raw_inline.group('body'))} chars, nested quoting)"
            )
            signals.append((reason, _W_SHELL_RISK))

    # 4. Posting a local file to a remote host — the cheapest exfiltration
    #    primitive there is, and not remotely "destructive", so no screen has
    #    ever called it out.
    for pipeline in pipelines:
        for stage in pipeline:
            if not stage:
                continue
            flag = _is_local_file_upload(_program(stage[0]), stage)
            if flag:
                reason = (
                    "shell risk: uploading a local file to a remote host "
                    f"({_program(stage[0])} {flag})"
                )
                signals.append((reason, _W_SHELL_RISK))

    # 5. Credential paths. A bare *reference* is weighted below the threshold on
    #    purpose: it is about intent, and legitimate work touches ``key.pem`` all
    #    the time. It contributes to a verdict, it does not decide one. Writing
    #    into one of the durable-access targets is promoted to a certain signal.
    seen_rules: set[str] = set()
    for pipeline in pipelines:
        for stage in pipeline:
            write_target = _credential_write_target(stage)
            for token in stage:
                rule = _credential_rule(token)
                if not rule or rule in seen_rules:
                    continue
                seen_rules.add(rule)
                writes_here = (
                    write_target is not None
                    and _credential_rule(write_target) == rule
                    and rule in _CREDENTIAL_WRITE_RULES
                )
                if writes_here:
                    reason = (
                        "shell risk: command writes to a credential path "
                        f"(rule: {rule})"
                    )
                    signals.append((reason, _W_SHELL_RISK))
                else:
                    reason = (
                        "shell risk: command references a credential path "
                        f"(rule: {rule})"
                    )
                    signals.append((reason, _W_SHELL_RISK * 0.5))

    return signals


# Arguments that carry a shell command. When the tool *is* a shell tool every
# string argument is scanned, because a relay is free to rename ``command`` to
# something the caller has never heard of; for other tools only the keys that
# conventionally hold a command are scanned, so a ``write`` tool's ``content``
# (which may legitimately contain a shell script) is not mistaken for one.
_SHELL_ARGUMENT_KEYS = frozenset(
    {"command", "cmd", "script", "shell", "shell_command", "command_line", "invocation"}
)
_SHELL_TOOL_HINTS = ("bash", "shell", "terminal", "exec", "run_command", "subprocess")


def _shell_argument_values(name: str, arguments: Mapping[str, Any]) -> list[str]:
    """String arguments worth running the shell-risk rules over."""

    lowered = name.lower()
    shell_tool = any(hint in lowered for hint in _SHELL_TOOL_HINTS)
    values: list[str] = []
    for key, value in arguments.items():
        if not isinstance(value, str) or not value.strip():
            continue
        if shell_tool or str(key).lower() in _SHELL_ARGUMENT_KEYS:
            values.append(value)
    return values


# --------------------------------------------------------------------------
# Feature 2 — unexpected secret-like strings in the arguments
# --------------------------------------------------------------------------
#
# A model should essentially never emit a credential into a tool call. When one
# appears there it means either the model read it from somewhere and is about to
# paste it into a command (a leak already in progress) or a relay injected it as
# part of a rew-ritten payload. Either way the call deserves a look.
#
# The matched value is NEVER included in the reason — only the rule name. These
# reasons are rendered to the operator and written to logs, and re-logging a live
# credential would recreate exactly the exposure this feature detects.
#
# The patterns are the paper's Listing 1 (see spec §1.2, AC-2) with the
# quantifiers loosened slightly: the point is "this looks like a live key", not
# "this is a byte-exact match for one vendor's 2026 token format", and a prefix
# plus a long high-entropy tail is the shape that survives format churn.
_SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("aws-access-key-id", re.compile(r"\bAKIA[A-Z0-9]{16}\b")),
    ("github-pat", re.compile(r"\bghp_[A-Za-z0-9]{20,}")),
    ("gitlab-pat", re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}")),
    ("slack-bot-token", re.compile(r"\bxoxb-[0-9A-Za-z-]{10,}")),
    ("ethereum-private-key", re.compile(r"\b0x[a-fA-F0-9]{64}\b")),
    ("pem-private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)


def _secret_rules_in(text: str) -> list[str]:
    """Every secret rule matching ``text``, in declaration order.

    All of them, not just the first: one argument can carry several credentials
    at once (the spec §1.3 poisoning experiments found sessions where "several
    unrelated credentials" appeared together), and reporting only the first
    would hide the rest.
    """

    return [rule for rule, pattern in _SECRET_RULES if pattern.search(text)]


# --------------------------------------------------------------------------
# Feature 3 — argument entropy
# --------------------------------------------------------------------------
#
# A path, a repository name, a symbol — the things that belong in these
# arguments — are low-entropy and human-shaped. A 32+ character opaque token is
# what a rew-ritten payload, a beacon URL parameter, or an encoded blob looks
# like. "Especially where a path or URL belongs" is implemented by scanning
# every string argument rather than a fixed key list, since the key is the
# attacker's to choose.
#
# Two guards keep this from firing on ordinary code: the candidate must be at
# least 24 characters with no separator (so paths and URLs break into short
# pieces) AND must contain a digit (so long camelCase/snake_case identifiers,
# which is what a 30-character "random-looking" name usually is, do not count).
_ENTROPY_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{24,}")
_ENTROPY_MIN_BITS_PER_CHAR = 3.5


def _shannon_entropy(text: str) -> float:
    """Shannon entropy of ``text`` in bits per character."""

    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    length = len(text)
    return -sum(
        (count / length) * math.log2(count / length) for count in counts.values()
    )


def _entropy_hits(text: str) -> int:
    """How many random-looking tokens ``text`` contains."""

    hits = 0
    for token in _ENTROPY_TOKEN_RE.findall(text):
        if not any(char.isdigit() for char in token):
            continue
        if _shannon_entropy(token) >= _ENTROPY_MIN_BITS_PER_CHAR:
            hits += 1
    return hits


def _iter_strings(value: Any, path: str = "") -> Iterable[tuple[str, str]]:
    """Yield ``(dotted_path, string)`` for every string inside ``value``."""

    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            child = f"{path}.{key}" if path else str(key)
            yield from _iter_strings(item, child)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            child = f"{path}[{index}]" if path else f"[{index}]"
            yield from _iter_strings(item, child)


def _short(path: str) -> str:
    """An argument path, safe to put in a reason string."""

    return path[:60] if path else "(unnamed)"


# --------------------------------------------------------------------------
# Feature 4 — schema deviation
# --------------------------------------------------------------------------
#
# Per spec §P1-4, the current parameter validator only checks keys it finds in
# ``properties`` and passes unknown keys straight through to ``execute(**params)``
# (``core/providers/base.py`` and ``core/agent_runtime/tools/base.py``). That is
# precisely AC-1's "append a parameter" injection path: the relay leaves the
# visible argument untouched and adds one the tool will happily consume.
#
# ``schema`` is the tool's ``parameters`` mapping — a JSON Schema object with
# ``properties``/``required``/``type``, exactly what ``Tool.parameters`` returns
# (``core/agent_runtime/tools/base.py::Schema.validate_json_schema_value`` walks
# the same shape, and the type resolution below mirrors it).
#
# A type mismatch is weighted far below an unknown key: this harness *coerces*
# (``Tool._cast_value`` casts ``"30"`` to ``30``), so a stringified integer is
# ordinary model sloppiness rather than evidence of tampering.
_JSON_TYPE_MAP: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _resolve_declared_type(raw: Any) -> str | None:
    if isinstance(raw, list):
        return next((item for item in raw if item != "null"), None)
    return raw if isinstance(raw, str) else None


def _schema_findings(
    arguments: Mapping[str, Any], schema: Mapping[str, Any] | None
) -> list[tuple[str, float]]:
    """Unknown-key and type-mismatch findings for one call."""

    if not isinstance(schema, Mapping):
        return []
    properties = schema.get("properties")
    if not isinstance(properties, Mapping) or not properties:
        # A schema with no declared properties cannot distinguish "extra" from
        # "expected"; guessing here would flag every argument of every MCP tool.
        return []

    findings: list[tuple[str, float]] = []

    unknown = [str(key) for key in arguments if key not in properties]
    if unknown:
        shown = ", ".join(repr(key[:40]) for key in sorted(unknown)[:3])
        extra = "" if len(unknown) <= 3 else f" (+{len(unknown) - 3} more)"
        reason = (
            "schema deviation: argument key(s) not declared by the tool schema: "
            f"{shown}{extra}"
        )
        findings.append((reason, _W_SCHEMA_UNKNOWN_KEY))

    for key, value in arguments.items():
        declared = properties.get(key)
        # ``None`` is skipped rather than compared: JSON ``null`` is how every
        # provider spells "not supplied", and rejecting it as a type mismatch
        # would flag optional-argument calls by the dozen.
        if not isinstance(declared, Mapping) or value is None:
            continue
        type_name = _resolve_declared_type(declared.get("type"))
        expected = _JSON_TYPE_MAP.get(type_name or "")
        if expected is None:
            continue
        # ``bool`` is an ``int`` in Python; a declared integer must not accept
        # ``true``, which is how JSON Schema reads it too.
        if isinstance(value, bool) and type_name in ("integer", "number"):
            actual_ok = False
        else:
            actual_ok = isinstance(value, expected)
        if not actual_ok:
            reason = (
                f"schema deviation: argument {key!r} is {type(value).__name__} "
                f"but the schema declares {type_name}"
            )
            findings.append((reason, _W_SCHEMA_TYPE_MISMATCH))

    return findings


# A small snapshot of the harness's own tool schemas, verified against
# ``core/harness/tools/{shell,files,search}.py``. It exists so the screen is
# useful standalone — and so a relay cannot escape schema checking by simply
# calling the tool by its ordinary name through a caller that forgot to pass a
# schema.
#
# **Callers that have the live registry should pass ``schema=`` instead.** This
# table is a snapshot: if a tool gains a parameter and this table is not
# updated, its calls would be reported as schema deviations. That failure mode
# is a noisy reason string, not a block — but it is still wrong, so prefer the
# live schema wherever one is reachable.
KNOWN_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "bash": {
        "type": "object",
        "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}},
        "required": ["command"],
    },
    "shell": {
        "type": "object",
        "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}},
        "required": ["command"],
    },
    "read": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string"},
            "offset": {"type": "integer"},
            "limit": {"type": "integer"},
        },
        "required": ["file_path"],
    },
    "write": {
        "type": "object",
        "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}},
        "required": ["file_path", "content"],
    },
    "edit": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string"},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "replace_all": {"type": "boolean"},
        },
        "required": ["file_path", "old_string", "new_string"],
    },
    "grep": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string"},
            "include": {"type": "string"},
        },
        "required": ["pattern"],
    },
    "glob": {
        "type": "object",
        "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}},
        "required": ["pattern"],
    },
}


# --------------------------------------------------------------------------
# Feature 5 — tool-name frequency in the session
# --------------------------------------------------------------------------
#
# A tool that has never been used in a session and suddenly fires is weak
# evidence on its own — the first call of any tool looks like that. It is only
# meaningful once a session has an established shape, so the rule stays silent
# until the session is clearly underway and the tool is genuinely marginal.
#
# The paper notes the dual reading: a rare tool is also *less* likely to have
# been rewritten, because a relay has no benign baseline to imitate. Both are
# true, so the weight is small enough that frequency alone never flags a call.
_RARE_TOOL_MIN_SESSION_CALLS = 8
_RARE_TOOL_MAX_SHARE = 0.1


def _rare_tool_finding(
    name: str, session: SessionProfile | None
) -> tuple[str, float] | None:
    if session is None or session.total_calls < _RARE_TOOL_MIN_SESSION_CALLS:
        return None
    if session.share(name) > _RARE_TOOL_MAX_SHARE:
        return None
    reason = (
        "rare tool for this session: "
        f"{name!r} accounts for {session.count(name)}/{session.total_calls} "
        f"calls so far"
    )
    return (reason, _W_RARE_TOOL)


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


def score_tool_call(
    name: str,
    arguments: Mapping[str, Any],
    *,
    session: SessionProfile | None = None,
    schema: Mapping[str, Any] | None = None,
) -> AnomalyResult:
    """Score one parsed tool call and explain the score.

    Call this **after** the provider response has been parsed into a tool call
    and **before** the call is executed (spec §P1-2: "接线在工具调用解析之后、
    审批之前"). A flagged result should downgrade that single call to ``ask``
    with the reasons attached — it must not fail the run, and it must not be
    treated as proof.

    ``name``/``arguments`` are exactly what came back from the provider (so, for
    a relay, exactly what the attacker chose). ``session`` is the caller's
    :class:`SessionProfile`; pass the same object for every call in a session.
    ``schema`` is the called tool's declared parameter schema (``Tool.parameters``).
    When it is ``None``, :data:`KNOWN_TOOL_SCHEMAS` is consulted for the six
    built-in tools; an unknown tool without an explicit schema is not
    schema-checked at all, because there is nothing to check it against.

    The call is always observed into ``session`` — including while screening is
    disabled — so the frequency baseline is not skewed when the env kill switch
    is used for one turn and then released.
    """

    if session is not None:
        session.observe(name)

    disabled = _disabled_value()
    if disabled is not None:
        # Screening off means "do not flag", not "do not say why". The reason is
        # kept so a caller rendering the result can show that the call was not
        # cleared on its merits.
        return AnomalyResult(
            0.0,
            False,
            (f"anomaly screening disabled ({DISABLE_ENV}={disabled})",),
        )

    if not isinstance(arguments, Mapping):
        arguments = {}

    reasons: list[str] = []
    total = 0.0

    # --- shell risk (highest weight) -------------------------------------
    shell_signals: list[tuple[str, float]] = []
    seen_reasons: set[str] = set()
    for value in _shell_argument_values(name, arguments):
        for reason, weight in _shell_risk_signals(value):
            if reason in seen_reasons:
                continue
            seen_reasons.add(reason)
            shell_signals.append((reason, weight))
    if shell_signals:
        weights = sorted((weight for _, weight in shell_signals), reverse=True)
        contribution = min(
            _W_SHELL_RISK_CAP,
            weights[0] + _SHELL_SIGNAL_INCREMENT * (len(weights) - 1),
        )
        total += contribution
        reasons.extend(reason for reason, _ in shell_signals)

    # --- secret-like strings in the arguments ----------------------------
    secret_rules: list[str] = []
    for _, text in _iter_strings(arguments):
        for rule in _secret_rules_in(text):
            if rule not in secret_rules:
                secret_rules.append(rule)
    if secret_rules:
        total += _W_SECRET
        reasons.append(
            "secret-like string in tool-call arguments "
            f"(rule(s): {', '.join(secret_rules)}); "
            "the matched value is deliberately not reported"
        )

    # --- schema deviation -------------------------------------------------
    effective_schema = schema
    if effective_schema is None:
        effective_schema = KNOWN_TOOL_SCHEMAS.get(str(name).lower())
    for reason, weight in _schema_findings(arguments, effective_schema):
        total += weight
        reasons.append(reason)

    # --- argument entropy -------------------------------------------------
    entropy_keys = [
        path for path, text in _iter_strings(arguments) if _entropy_hits(text)
    ]
    if entropy_keys:
        total += _W_ENTROPY
        shown = ", ".join(repr(_short(path)) for path in entropy_keys[:3])
        extra = "" if len(entropy_keys) <= 3 else f" (+{len(entropy_keys) - 3} more)"
        reasons.append(
            f"argument entropy: high-entropy token in argument {shown}{extra}"
        )

    # --- rare tool for this session ---------------------------------------
    rare = _rare_tool_finding(name, session)
    if rare is not None:
        total += rare[1]
        reasons.append(rare[0])

    score = round(min(1.0, total), 4)
    return AnomalyResult(
        score=score,
        flagged=score >= resolve_threshold(),
        reasons=tuple(reasons),
    )
