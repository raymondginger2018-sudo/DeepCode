"""Evaluation mixin for the three-valued permission engine.

Mechanism, not policy: this module *decides* allow / ask / deny for a tool
invocation. It never prompts, executes, or talks to a model — callers wire
the decision into the kernel (see ``AgentRunSpec.permission_checker``) and
turn ``ASK`` into whatever their surface needs (auto-deny in headless runs,
a real prompt in interactive ones).

Design distilled from the reference harnesses (see
docs/P1_SECURITY_BASE.md), adapted rather than copied:

* **Central sensitive-path protection** (OpenHarness): credential stores
  (``.ssh``, ``.aws/credentials``, ``.env`` …) are blocked ahead of rules in
  legacy, Ask, and Read-only profiles. The explicit Full Access preset disables
  this boundary together with the command sandbox, matching its honest
  unrestricted-filesystem promise.
* **Two-dimensional wildcard rules, last-match-wins** (opencode): a rule
  matches on both the permission name (usually the tool name) and an
  argument pattern (e.g. the bash command string or the target path), so
  ``{"bash": {"git push *": "ask", "*": "allow"}}`` is expressible. Later
  rules override earlier ones for each command or path. A call touching
  several commands or paths keeps the strictest decision.
* **Six-mode ladder**: ``plan`` (mutating tools denied — read-only
  exploration), ``default`` (mutating tools ask), ``accept_edits``
  (file-edit tools auto-allow, other mutations ask), ``auto`` (mutations
  auto-allow but destructive shell commands still ask), ``full_auto``
  (rules only, no implicit ask; used by non-interactive workflows) and
  ``bypass`` (no asks at all — explicit ask rules are downgraded to allow,
  while deny rules and the sensitive-path denylist keep their teeth).

Evaluation precedence (first decisive wins):
  1. sensitive-path protection          → DENY   (when enabled)
  2. canonical Read only upper bound    → DENY   (mutating tools)
  3. the user's own settings file       → DENY   (mutating tools, every
     preset: the file holds the rules below)
  4. explicit rule match (last-wins per command/path) → its action (bypass
     downgrades ask). A project's rules are matched apart from the user's,
     and the stricter of the two results applies.
  5. an optional site command policy, for shell tools: ``forbid`` → DENY,
     ``prompt`` → ASK where the steps above did not already ask or deny
  6. mode default on the six-rung ladder; where that default is ``allow``,
     an optional risk evaluator may raise it to ``ask`` (never the other way)
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping

from .permissions_common import (
    PermissionDecision,
    PermissionMode,
    PermissionRule,
    _is_file_edit_tool,
    _is_shell_like_tool,
    _is_shell_tool,
    confirmation_reason,
    is_file_edit_tool,
)
from core.domain.execution_security import ApprovalPolicy
from core.harness.command_guard import screen_command
from core.harness.exec_policy import FORBID


class PermissionEngineOps:
    def _evaluate_inner(
        self,
        tool_name: str,
        arguments: Mapping[str, object] | None,
        *,
        read_only_override: bool | None,
    ) -> tuple[PermissionDecision, str]:
        """Return ``(decision, reason)`` for a tool call.

        ``reason`` is a short human/model-readable string; when a call is
        denied the kernel surfaces it back to the model as the tool result
        (errors-as-data), so it must explain *why* and hint a legal path.
        """
        arguments = arguments or {}

        offending = (
            self.hits_sensitive_path(arguments, tool_name)
            if self.protect_sensitive_paths
            else None
        )
        if offending is not None:
            return (
                PermissionDecision.DENY,
                (
                    f"Access to '{offending}' is blocked: it matches the "
                    "non-overridable sensitive-path denylist (credentials / "
                    "secrets). Permission rules cannot override this boundary."
                ),
            )

        # A shell word that is a link to a secret hides its target from the
        # approval prompt: the operator reads ``video.mp4`` and the write lands
        # on ``.env``. This is a named confirmation, not a deny -- the denylist
        # above stays reserved for paths that are secret by their own name.
        symlink_alias = (
            self.shell_symlink_alias(tool_name, arguments)
            if self.protect_sensitive_paths
            else None
        )

        read_only = (
            self.is_read_only(tool_name)
            if read_only_override is None
            else read_only_override
        )
        if self.enforce_read_only and not read_only:
            return (
                PermissionDecision.DENY,
                "read-only access preset: mutating tools cannot be enabled by rules",
            )

        # The user's settings file holds the permission rules themselves. A
        # write to it is refused under every preset, so a rule cannot be
        # removed for the next session by the tool it restricts.
        settings_path = None if read_only else self.hits_user_settings_path(arguments)
        if settings_path is not None:
            return (
                PermissionDecision.DENY,
                (
                    f"'{settings_path}' is the user's DeepCode settings file, "
                    "which holds their permission rules, so a tool that can "
                    "change files is not given it. Only the user changes it, "
                    "in Settings or with the deepcode commands; permission "
                    "rules cannot override this."
                ),
            )

        # Write-scope gates (CodeMender port): a session may only write where
        # its scope says, never into VCS/control metadata, never to a locked
        # task file, and (in fix scope) never to a protected CI/build config
        # that is not itself the remediation target. Hard deny: rules and mode
        # defaults below cannot lift it.
        if (
            self.write_scope is not None
            and not read_only
            and is_file_edit_tool(tool_name)
        ):
            scope_denial = self._write_scope_denial(tool_name, arguments)
            if scope_denial is not None:
                return PermissionDecision.DENY, scope_denial

        # A write to a file hooks are discovered from installs handlers that
        # run commands in a later session. Downgrade every write that would
        # otherwise be allowed to a confirmation: reads are never gated here,
        # and a decision that is already stricter (deny rule, plan mode, the
        # read-only preset above) keeps its strength — an ask only meets allow.
        # ``protect_hook_configs`` is off only under Full Access (see the
        # dataclass field), where the ask would become an unanswerable deny.
        hook_config = (
            None
            if read_only or not self.protect_hook_configs
            else self.hits_hook_config_path(arguments)
        )

        # Lazy: permissions imports this module for the engine class.
        from .permissions import _command_rule_forms, _path_rule_matches

        argument = self._argument_string(tool_name, arguments)
        if _is_shell_tool(tool_name):
            probes = [(forms, False) for forms in _command_rule_forms(argument)]
        else:
            paths = self._candidate_paths(arguments)
            probes = (
                [({path}, True) for path in paths] if paths else [({argument}, False)]
            )

        # Match the rules once for each command/path probe. The user's rules
        # and the project's rules are matched apart; the project's can only
        # make the decision stricter.
        probe_matches: list[tuple[PermissionRule | None, PermissionRule | None]] = []
        any_rule_matched = False
        for forms, is_path in probes:
            matched: PermissionRule | None = None
            project_rule: PermissionRule | None = None
            for rule in self.rules:  # last match wins within this one command/path
                if not fnmatch.fnmatch(tool_name, rule.permission):
                    continue
                if is_path:
                    matches = any(
                        _path_rule_matches(rule.pattern, path, self.cwd)
                        for path in forms
                    )
                else:
                    matches = any(fnmatch.fnmatch(form, rule.pattern) for form in forms)
                if not matches:
                    continue
                if rule.from_project:
                    project_rule = rule
                else:
                    matched = rule
                any_rule_matched = True
            probe_matches.append((matched, project_rule))

        # Claude Code's settings files use a different, precedence-fixed shape
        # (deny > ask > allow). Native rules above keep their last-match-wins
        # semantics; this layer only decides when no native rule matched.
        if not any_rule_matched and self.claude_rules is not None:
            verdict = self.claude_rules.verdict(tool_name, arguments, cwd=self.cwd)
            if verdict is not None:
                action, reason = verdict
                decision = {
                    "allow": PermissionDecision.ALLOW,
                    "ask": PermissionDecision.ASK,
                    "deny": PermissionDecision.DENY,
                }[action]
                if decision is PermissionDecision.ALLOW:
                    if self.mode is PermissionMode.PLAN and not read_only:
                        # Plan mode is a read-only upper bound, not a prompt:
                        # an allow rule cannot lift it.
                        return (
                            PermissionDecision.DENY,
                            (
                                "plan mode: mutating tools are denied; only "
                                "read-only exploration is permitted until the "
                                "plan is approved."
                            ),
                        )
                    if symlink_alias is not None:
                        return self._apply_approval_policy(
                            PermissionDecision.ASK,
                            self._alias_reason(symlink_alias),
                        )
                    if hook_config is not None:
                        return self._apply_approval_policy(
                            PermissionDecision.ASK,
                            (
                                f"Writing '{hook_config}' requires confirmation: "
                                "hook handlers run commands in a later session"
                            ),
                        )
                return self._apply_approval_policy(decision, reason)

        # No whole-command rule matched; a persistent "always allow" stored as
        # scope keys still covers the call when all of its keys are granted.
        if not any_rule_matched:
            scope_keys = self._scope_rule_allow(tool_name, arguments)
            if scope_keys is not None:
                if symlink_alias is not None:
                    return self._apply_approval_policy(
                        PermissionDecision.ASK,
                        self._alias_reason(symlink_alias),
                    )
                if hook_config is not None:
                    return self._apply_approval_policy(
                        PermissionDecision.ASK,
                        (
                            f"Writing '{hook_config}' requires confirmation: hook "
                            "handlers run commands in a later session"
                        ),
                    )
                return self._apply_approval_policy(
                    PermissionDecision.ALLOW,
                    f"Allowed by your always-allow rule for `{scope_keys}`.",
                )

        if self.mode is PermissionMode.PLAN:
            default_action = (
                PermissionDecision.ALLOW if read_only else PermissionDecision.DENY
            )
            default_reason = (
                "plan mode: read-only tool allowed"
                if read_only
                else "plan mode: mutating tools are denied; only read-only "
                "exploration is permitted until the plan is approved."
            )
        elif self.mode is PermissionMode.FULL_AUTO:
            default_action = PermissionDecision.ALLOW
            default_reason = "full_auto mode: no implicit gate"
        elif self.mode is PermissionMode.BYPASS:
            # Deny rules and the boundaries above already ran; nothing asks here.
            default_action = PermissionDecision.ALLOW
            default_reason = "bypass mode: no implicit gate"
        elif self.mode is PermissionMode.AUTO:
            if read_only:
                default_action = PermissionDecision.ALLOW
                default_reason = "auto mode: read-only tool allowed"
            elif _is_shell_like_tool(tool_name):
                destructive = screen_command(argument)
                if destructive is not None:
                    default_action = PermissionDecision.ASK
                    default_reason = (
                        "auto mode: destructive shell command requires "
                        f"confirmation ({destructive})"
                    )
                else:
                    default_action = PermissionDecision.ALLOW
                    default_reason = "auto mode: mutating tool allowed"
            else:
                default_action = PermissionDecision.ALLOW
                default_reason = "auto mode: mutating tool allowed"
        elif self.mode is PermissionMode.ACCEPT_EDITS:
            if read_only:
                default_action = PermissionDecision.ALLOW
                default_reason = "accept_edits mode: read-only tool allowed"
            elif _is_file_edit_tool(tool_name):
                default_action = PermissionDecision.ALLOW
                default_reason = "accept_edits mode: file-edit tool allowed"
            else:
                default_action = PermissionDecision.ASK
                default_reason = (
                    "accept_edits mode: mutating tool outside the file-edit "
                    "set requires confirmation"
                )
        elif read_only:
            default_action = PermissionDecision.ALLOW
            default_reason = "default mode: read-only tool allowed"
        else:
            default_action = PermissionDecision.ASK
            default_reason = confirmation_reason(tool_name)

        priority = {
            PermissionDecision.ALLOW: 0,
            PermissionDecision.ASK: 1,
            PermissionDecision.DENY: 2,
        }
        decision = PermissionDecision.ALLOW
        reason = default_reason
        used_default = False
        decided_by_rule = False
        for matched, project_rule in probe_matches:
            if matched is None:
                action = default_action
                item_reason = default_reason
                used_default = True
            else:
                action = matched.action
                rule = f"{matched.permission} {matched.pattern}"
                item_reason = {
                    PermissionDecision.ALLOW: f"Allowed by your permission rule `{rule}`.",
                    PermissionDecision.ASK: f"Your permission rule `{rule}` asks before this runs.",
                    PermissionDecision.DENY: f"Blocked by your permission rule `{rule}`.",
                }[action]
            by_rule = matched is not None
            # The project's rule applies only where it is stricter than what
            # the user's rules and access mode already decided.
            if (
                project_rule is not None
                and priority[project_rule.action] > priority[action]
            ):
                action = project_rule.action
                rule = f"{project_rule.permission} {project_rule.pattern}"
                item_reason = (
                    f"Blocked by this project's permission rule `{rule}`."
                    if action is PermissionDecision.DENY
                    else f"This project's permission rule `{rule}` asks before this runs."
                )
                by_rule = True
            if priority[action] > priority[decision] or (
                priority[action] == priority[decision] and by_rule
            ):
                decision, reason, decided_by_rule = action, item_reason, by_rule

        if decision is PermissionDecision.DENY:
            return self._apply_approval_policy(decision, reason)
        policy_ask: str | None = None
        if self.command_policy is not None and _is_shell_tool(tool_name):
            opinion = self._command_policy_opinion(probes)
            if opinion is not None and opinion[0] is PermissionDecision.DENY:
                return opinion
            policy_ask = opinion[1] if opinion is not None else None
        if symlink_alias is not None:
            return self._apply_approval_policy(
                PermissionDecision.ASK,
                self._alias_reason(symlink_alias),
            )
        if decision is PermissionDecision.ASK:
            # The access mode would ask anyway; the policy's reason says more
            # than "a command needs approval". A rule's own reason is kept.
            if policy_ask is not None and not decided_by_rule:
                reason = policy_ask
            return self._apply_approval_policy(decision, reason)
        if policy_ask is not None:
            return self._apply_approval_policy(PermissionDecision.ASK, policy_ask)
        if hook_config is not None:
            return self._apply_approval_policy(
                PermissionDecision.ASK,
                (
                    f"Writing '{hook_config}' requires confirmation: hook "
                    "handlers run commands in a later session"
                ),
            )
        if used_default:
            return self._mode_default_allow(tool_name, arguments, reason)
        return self._apply_approval_policy(decision, reason)

    def _command_policy_opinion(
        self, probes: list[tuple[set[str], bool]]
    ) -> tuple[PermissionDecision, str] | None:
        """What the site policy says about a shell call: deny, ask or nothing."""

        # Lazy: permissions imports this module for the engine class.
        from .permissions import command_policy_opinion

        assert self.command_policy is not None
        # A shell tool's probes are its commands, none of them a path.
        opinion = command_policy_opinion(
            (forms for forms, _is_path in probes), self.command_policy
        )
        if opinion is None:
            return None
        kind, why = opinion
        return (
            PermissionDecision.DENY if kind == FORBID else PermissionDecision.ASK,
            why,
        )

    def _mode_default_allow(
        self,
        tool_name: str,
        arguments: Mapping[str, object],
        reason: str,
        *,
        symlink_alias: tuple[str, str] | None = None,
    ) -> tuple[PermissionDecision, str]:
        """Return the mode-default ``allow``, after an optional risk second look.

        This is the single place the strictness-only risk evaluator plugs in:
        a call that the mode default (step 6) would allow is offered to the
        evaluator, which may raise it to ``ask`` (and thence to ``deny`` under a
        ``never`` approval policy, via :meth:`_apply_approval_policy`). The
        sensitive-path denylist, the read-only upper bound, and explicit rules
        have all already decided above, so the evaluator can only ever make the
        engine *more* careful — never less.

        With no evaluator wired in, this returns the plain ``allow`` unchanged,
        so every decision and reason is identical to the engine without the
        feature.
        """

        if symlink_alias is not None:
            return self._apply_approval_policy(
                PermissionDecision.ASK,
                self._alias_reason(symlink_alias),
            )

        if self.risk_evaluator is None:
            return PermissionDecision.ALLOW, reason

        risk_reason = self._risk_opinion(tool_name, arguments)
        if risk_reason is None:
            return PermissionDecision.ALLOW, reason
        return self._apply_approval_policy(
            PermissionDecision.ASK,
            f"risk evaluator flagged this call: {risk_reason}",
        )

    @staticmethod
    def _alias_reason(symlink_alias: tuple[str, str]) -> str:
        """Name both ends of the link: the visible word and the real target."""
        alias, target = symlink_alias
        return (
            f"'{alias}' links to '{target}', a protected path; confirm before this runs"
        )

    def _risk_opinion(
        self, tool_name: str, arguments: Mapping[str, object]
    ) -> str | None:
        """Ask the evaluator for an opinion on this exact call.

        Not cached: the rules-only evaluator is cheap, and a cache keyed on
        anything other than the exact input the evaluator inspects could hand
        one call another call's verdict.

        Failures are contained and fail closed: an evaluator that raises, or
        returns anything other than ``None`` or a non-empty string, yields an
        ``ask`` reason rather than crashing the permission path or silently
        allowing. The operator opted in to a second look, so a broken advisor
        must not quietly waive it.
        """

        if self.risk_evaluator is None:
            return None
        try:
            opinion = self.risk_evaluator(tool_name, arguments)
        except Exception:  # noqa: BLE001 - advisory evaluator must never crash the gate
            return "evaluator error (fail-closed)"
        if opinion is not None and not (isinstance(opinion, str) and opinion.strip()):
            return "evaluator returned an unusable opinion (fail-closed)"
        return opinion

    def _apply_approval_policy(
        self,
        decision: PermissionDecision,
        reason: str,
    ) -> tuple[PermissionDecision, str]:
        """Make ``never`` fail closed instead of silently auto-approving ASK.

        Full Access uses ``FULL_AUTO`` so ordinary calls do not ask.  An
        explicit user rule may still resolve to ASK, however, and a headless or
        otherwise non-interactive profile must not turn that into permission.

        ``bypass`` mode is the one deliberate exception, applied before the
        policy: the user asked for no questions at all, so every ASK — an
        explicit rule or an MCP origin gate — is downgraded to ALLOW here, in
        one choke point.  DENY never passes through this method's downgrade,
        so deny rules and the sensitive-path denylist keep their teeth.
        """

        if decision is PermissionDecision.ASK and self.mode is PermissionMode.BYPASS:
            return (
                PermissionDecision.ALLOW,
                f"{reason}; downgraded to allow by bypass mode",
            )
        if (
            decision is PermissionDecision.ASK
            and self.approval_policy is ApprovalPolicy.NEVER
        ):
            return (
                PermissionDecision.DENY,
                f"{reason}; approval policy is never, so the request is denied",
            )
        return decision, reason
