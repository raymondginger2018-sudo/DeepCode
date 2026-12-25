"""Sandboxed JavaScript rule evaluations (Bambda-style, DEEPCODE-native).

Rules are plain JS function bodies evaluated by Node's permission model
(``--permission`` with no ``--allow-fs-*`` / ``--allow-child-process`` /
``--allow-net`` / ``--allow-worker``). The child receives a single JSON
document on stdin and returns one JSON document on stdout; it inherits no
DEEPCODE secrets in its environment and is killed on timeout. A remote or
workspace rule can therefore annotate, ask or drop a tool call without
touching the host filesystem or network.

A rule is evaluated with one argument ``ctx``::

    // request phase: ctx = {phase, tool_name, arguments}
    // response phase: ctx = {phase, tool_name, content, status}
    return {drop: false, ask: true, reason: "manual review"};

Return ``null``/``undefined``/``false`` for "no opinion". Supported effects:
``drop``, ``ask``, ``reason``, ``arguments`` (request rewrite), ``content``
(response rewrite) and ``annotations`` (``{notes, tags, highlight}``).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.extension_api.intercept import (
    Annotations,
    InterceptedRequest,
    InterceptedResponse,
    RequestReceivedAction,
    RequestToBeSentAction,
    ResponseReceivedAction,
    ResponseToBeSentAction,
)
from core.agent_runtime.processes import hidden_console_kwargs

_HARNESS = r"""
let raw = "";
let bytes = 0;
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  bytes += Buffer.byteLength(chunk);
  if (bytes > 4194304) { process.exit(3); }
  raw += chunk;
});
process.stdin.on("end", () => {
  try {
    const payload = JSON.parse(raw || "{}");
    const source = String(payload.source || "");
    const ctx = payload.context || {};
    const fn = new Function("ctx", '"use strict";\n' + source);
    const out = fn(ctx);
    const text = JSON.stringify({ok: true, result: out === undefined ? null : out});
    if (text.length > 1048576) {
      process.stdout.write(JSON.stringify({ok: false, error: "rule result too large"}));
      return;
    }
    process.stdout.write(text);
  } catch (err) {
    process.stdout.write(JSON.stringify({ok: false, error: String((err && err.message) || err).slice(0, 2000)}));
  }
});
"""


class RuleSandboxError(RuntimeError):
    """A JS rule could not be evaluated safely."""


@dataclass(frozen=True, slots=True)
class JsRule:
    name: str
    source: str
    phase: str = "both"  # request | response | both
    timeout_s: float = 2.0

    def applies_to(self, phase: str) -> bool:
        return self.phase in (phase, "both")


@dataclass(frozen=True, slots=True)
class RuleResult:
    drop: bool = False
    ask: bool = False
    reason: str = ""
    arguments: dict[str, Any] | None = None
    content: str | None = None
    annotations: Annotations | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "drop": self.drop,
            "ask": self.ask,
            "reason": self.reason,
            "arguments": self.arguments,
            "content": self.content,
            "annotations": self.annotations.to_dict() if self.annotations else None,
        }


def _node_executable() -> str:
    return os.environ.get("DEEPCODE_NODE", "").strip() or shutil.which("node") or ""


def _sandbox_env() -> dict[str, str]:
    # Only what Node needs to start; never pass the host's DEEPCODE_* or
    # provider/credential variables into the rule process.
    env: dict[str, str] = {}
    for name in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            env[name] = value
    env["NODE_NO_WARNINGS"] = "1"
    return env


def _coerce_result(result: Any) -> RuleResult:
    if not isinstance(result, Mapping):
        return RuleResult()
    raw_args = result.get("arguments")
    arguments = dict(raw_args) if isinstance(raw_args, Mapping) else None
    raw_content = result.get("content")
    content = None if raw_content is None else str(raw_content)
    raw_ann = result.get("annotations")
    annotations = None
    if isinstance(raw_ann, Mapping):
        annotations = Annotations(
            notes=str(raw_ann.get("notes") or ""),
            highlight=(
                str(raw_ann["highlight"])
                if raw_ann.get("highlight") is not None
                else None
            ),
            tags=tuple(str(t) for t in raw_ann.get("tags") or () if str(t)),
        )
    return RuleResult(
        drop=bool(result.get("drop")),
        ask=bool(result.get("ask")),
        reason=str(result.get("reason") or ""),
        arguments=arguments,
        content=content,
        annotations=annotations,
    )


class JsRuleSandbox:
    """Evaluate untrusted JS rules in an isolated Node child process."""

    def __init__(self, *, node: str | None = None) -> None:
        self._node = node if node is not None else _node_executable()

    @property
    def available(self) -> bool:
        return bool(self._node)

    def evaluate(
        self,
        source: str,
        context: Mapping[str, Any],
        *,
        timeout_s: float = 2.0,
    ) -> RuleResult:
        if not isinstance(source, str) or not source.strip():
            raise RuleSandboxError("rule source must be a non-empty string")
        if not self._node:
            raise RuleSandboxError("Node.js is required for the JS rule sandbox")
        payload = json.dumps(
            {"source": source, "context": dict(context)},
            ensure_ascii=False,
            default=str,
        )
        try:
            proc = subprocess.run(
                [self._node, "--permission", "--no-warnings", "-e", _HARNESS],
                input=payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_sandbox_env(),
                cwd=Path.cwd(),
                timeout=float(timeout_s),
                check=False,
                **hidden_console_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            raise RuleSandboxError(f"rule timed out after {timeout_s:g}s") from exc
        except OSError as exc:
            raise RuleSandboxError(f"rule process failed to start: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-500:]
            raise RuleSandboxError(
                f"rule process exited with code {proc.returncode}"
                + (f": {detail}" if detail else "")
            )
        try:
            response = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise RuleSandboxError(f"rule returned non-JSON output: {exc}") from exc
        if not isinstance(response, Mapping) or not response.get("ok"):
            error = (
                response.get("error")
                if isinstance(response, Mapping)
                else "malformed rule response"
            )
            raise RuleSandboxError(str(error or "rule failed"))
        return _coerce_result(response.get("result"))


def load_rule_file(path: str | Path, *, name: str = "") -> JsRule:
    target = Path(path).expanduser()
    try:
        source = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuleSandboxError(f"cannot read rule {target}: {exc}") from exc
    return JsRule(name=name or target.stem, source=source)


def load_rules_from_spec(spec: str | Sequence[str] | None) -> tuple[JsRule, ...]:
    raw_items: list[str] = []
    if isinstance(spec, str):
        raw_items = [
            part.strip() for part in spec.replace(";", ",").split(",") if part.strip()
        ]
    elif spec:
        raw_items = [str(part).strip() for part in spec if str(part).strip()]
    rules: list[JsRule] = []
    for item in raw_items:
        path = Path(item).expanduser()
        if path.is_dir():
            for file_path in sorted(path.glob("*.js")):
                rules.append(load_rule_file(file_path))
        else:
            rules.append(load_rule_file(path))
    return tuple(rules)


def _reason_annotations(
    annotations: Annotations | None, reason: str
) -> Annotations | None:
    if not reason:
        return annotations
    if annotations is None:
        return Annotations(notes=reason)
    if not annotations.notes:
        return annotations.with_notes(reason)
    return annotations


@dataclass
class SandboxRuleHandler:
    """InterceptPipeline handler that applies JS rules in order."""

    rules: tuple[JsRule, ...]
    sandbox: JsRuleSandbox = field(default_factory=JsRuleSandbox)
    on_error: str = "skip"  # skip | fail_closed

    def _run_rules(self, phase: str, context: Mapping[str, Any]) -> RuleResult:
        merged = RuleResult()
        arguments: dict[str, Any] | None = None
        content: str | None = None
        annotations: Annotations | None = None
        for rule in self.rules:
            if not rule.applies_to(phase):
                continue
            ctx = dict(context)
            if arguments is not None and phase == "request":
                ctx["arguments"] = dict(arguments)
            if content is not None and phase == "response":
                ctx["content"] = content
            try:
                outcome = self.sandbox.evaluate(
                    rule.source, ctx, timeout_s=rule.timeout_s
                )
            except RuleSandboxError as exc:
                if self.on_error == "fail_closed":
                    return RuleResult(
                        drop=True,
                        reason=f"rule {rule.name} failed: {exc}",
                    )
                continue
            if outcome.drop:
                return RuleResult(
                    drop=True,
                    reason=outcome.reason or f"dropped by rule {rule.name}",
                )
            if outcome.ask and not merged.ask:
                merged = RuleResult(
                    drop=merged.drop,
                    ask=True,
                    reason=outcome.reason or f"rule {rule.name} requires approval",
                )
            if outcome.arguments is not None and phase == "request":
                arguments = dict(outcome.arguments)
            if outcome.content is not None and phase == "response":
                content = outcome.content
            if outcome.annotations is not None:
                annotations = (
                    annotations.merge(outcome.annotations)
                    if annotations is not None
                    else outcome.annotations
                )
        return RuleResult(
            drop=merged.drop,
            ask=merged.ask,
            reason=merged.reason,
            arguments=arguments,
            content=content,
            annotations=annotations,
        )

    # RequestHandler -----------------------------------------------------
    def handle_request_received(
        self, request: InterceptedRequest
    ) -> RequestReceivedAction:
        result = self._run_rules(
            "request",
            {
                "phase": "request",
                "stage": "received",
                "tool_name": request.tool_name,
                "arguments": dict(request.arguments),
            },
        )
        answer_annotations = _reason_annotations(result.annotations, result.reason)
        if result.drop:
            return RequestReceivedAction.drop(annotations=answer_annotations)
        updated = request
        if result.arguments is not None:
            updated = updated.with_arguments(result.arguments)
        if answer_annotations is not None:
            updated = updated.with_annotations(
                updated.annotations.merge(answer_annotations)
            )
        if result.ask:
            return RequestReceivedAction.intercept(
                updated, annotations=answer_annotations
            )
        return RequestReceivedAction.continue_with(updated)

    def handle_request_to_be_sent(
        self, request: InterceptedRequest
    ) -> RequestToBeSentAction:
        result = self._run_rules(
            "request",
            {
                "phase": "request",
                "stage": "to_be_sent",
                "tool_name": request.tool_name,
                "arguments": dict(request.arguments),
            },
        )
        answer_annotations = _reason_annotations(result.annotations, result.reason)
        if result.drop:
            return RequestToBeSentAction.drop(annotations=answer_annotations)
        updated = request
        if result.arguments is not None:
            updated = updated.with_arguments(result.arguments)
        if answer_annotations is not None:
            updated = updated.with_annotations(
                updated.annotations.merge(answer_annotations)
            )
        return RequestToBeSentAction.continue_with(updated)

    # ResponseHandler ----------------------------------------------------
    def handle_response_received(
        self, response: InterceptedResponse
    ) -> ResponseReceivedAction:
        result = self._run_rules(
            "response",
            {
                "phase": "response",
                "stage": "received",
                "tool_name": response.tool_name,
                "content": str(response.content),
                "status": response.status,
            },
        )
        answer_annotations = _reason_annotations(result.annotations, result.reason)
        if result.drop:
            return ResponseReceivedAction.drop(annotations=answer_annotations)
        updated = response
        if result.content is not None:
            updated = updated.with_content(result.content)
        if answer_annotations is not None:
            updated = updated.with_annotations(
                updated.annotations.merge(answer_annotations)
            )
        if result.ask:
            return ResponseReceivedAction.intercept(
                updated, annotations=answer_annotations
            )
        return ResponseReceivedAction.continue_with(updated)

    def handle_response_to_be_sent(
        self, response: InterceptedResponse
    ) -> ResponseToBeSentAction:
        result = self._run_rules(
            "response",
            {
                "phase": "response",
                "stage": "to_be_sent",
                "tool_name": response.tool_name,
                "content": str(response.content),
                "status": response.status,
            },
        )
        answer_annotations = _reason_annotations(result.annotations, result.reason)
        if result.drop:
            return ResponseToBeSentAction.drop(annotations=answer_annotations)
        updated = response
        if result.content is not None:
            updated = updated.with_content(result.content)
        if answer_annotations is not None:
            updated = updated.with_annotations(
                updated.annotations.merge(answer_annotations)
            )
        return ResponseToBeSentAction.continue_with(updated)


__all__ = [
    "JsRule",
    "JsRuleSandbox",
    "RuleResult",
    "RuleSandboxError",
    "SandboxRuleHandler",
    "load_rule_file",
    "load_rules_from_spec",
]
