"""Fuzz-harness prompt corpus (oss-fuzz-gen prompt templates).

Borrowed from ``oss-fuzz-gen/prompts/`` (agent / template_xml / tool / example):

* a template registry with a two-pass renderer: ``{UPPER_CASE}`` substitution
  and a tiny stdlib ``{% if name %}…{% endif %}`` / ``{{ name }}`` handler;
* required-placeholder checks before rendering and output-envelope checks after
  the model replies (``<code>``, ``<conclusion>``, ``<solution>``, …);
* per-language contracts (C / C++ / JVM / Python / Rust) with forbidden
  constructs and required boilerplate;
* tool-protocol guides (one command per message in ``<reason>`` + ``<bash>``);
* role split: prototyper (multi-turn) vs fixer (single-shot) vs enhancer.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# -- template assets (verbatim key clauses from oss-fuzz-gen) ----------------

PRIMING_SYSTEM = (
    "You are a security testing engineer who wants to write a {LANGUAGE} program to "
    "discover memory corruption vulnerabilities in a given function-under-test by "
    "executing all lines in it. Carefully study the function signature and its "
    "parameters, then follow the example problems and solutions to answer the final "
    "problem. YOU MUST call the function to fuzz in the solution. Do not use a random "
    "number generator such as <code>rand()</code>."
)

PRIMING_RULES: tuple[str, ...] = (
    "All variables used MUST be declared and initialized.",
    "All variable values MUST NOT be NULL whenever possible.",
    "Do not create new variables with the same names as existing variables.",
    (
        "EXTREMELY IMPORTANT: If you write code using <code>goto</code>, you MUST MUST also "
        "declare all variables BEFORE the <code>goto</code>."
    ),
    (
        "If an example provided for the same library includes a unique header file, then it "
        "must be included in the solution as well."
    ),
)

PROBLEM_ENVELOPE = (
    "<task>Your goal is to write a fuzzing harness for the provided function-under-test "
    "signature using <code>LLVMFuzzerTestOneInput</code>. It is important that the "
    "provided solution compiles and actually calls the function-under-test specified by "
    "the function signature: <function signature>{PROBLEM_CONTENT}</function signature></task>"
)
SOLUTION_ENVELOPE = "<solution>{SOLUTION_CONTENT}</solution>"

OUTPUT_ONLY_CLAUSE = (
    "Please wrap all code in <code> tags and you should include nothing else but the "
    "code in your reply. Do not include any other text."
)
NO_FENCES_CLAUSE = "No Markdown code fences (```), only the XML tags defined above."

C_PRIMING = (
    "The target codebase is written purely in the C language so the harness should be "
    "in pure C. The harness should be in libFuzzer style, with the code wrapped in "
    "`int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size)`. Specifically, do "
    'not include `extern "C"` in the fuzzer code. Make sure the ensure strings passed '
    "to the target are null-terminated. Please include these files in the target "
    "harness and use the full path to the header file as outlined in the list. The most "
    "important part of the harness is that it will build and compile correctly against "
    "the target code."
)

CPP_FDP_CLAUSES: tuple[str, ...] = (
    "Use <code>FuzzedDataProvider</code> to generate these inputs.",
    (
        "Do not use the methods that return <code>std::string</code> unless your API "
        "requires a string object or a C-style string with a trailing null byte. This is a "
        "common mistake that hides off-by-one buffer overflows from AddressSanitizer."
    ),
    (
        "When the returned length is smaller than the requested length, the fuzz target "
        "should terminate early to prevent false positive crashes."
    ),
    (
        "There MUST be AT MOST ONE call to <code>ConsumeRemainingBytes</code> to consume "
        "remaining input!"
    ),
)

FIXER_PRIMING = (
    "Given the following {LANGUAGE} fuzz harness and its build error message, fix the "
    "code to make it build for fuzzing. If there is undeclared identifier or unknown "
    "type name error, fix it by finding and including the related libraries. MUST "
    "RETURN THE FULL CODE, INCLUDING UNCHANGED PARTS."
)
FIXER_STEPS = (
    "1. Consider possible solutions for the issues listed above. "
    "2. Choose a solution that can maximize fuzzing result, which is utilizing the "
    "function under test and feeding it not null input. "
    "3. Apply the solutions to the original code. It's important to show the complete "
    "code, not only the fixed line."
)

PROTOTYPER_FIXING = (
    "Failed to build fuzz target. Here is the fuzz target, build script, compilation "
    "command, and compilation output. YOU MUST NOT make any assumptions of the source "
    "code or build environment. Always confirm assumptions with source code evidence, "
    "obtain them via Bash commands. Focus on writing a compilable fuzz target that "
    "calls the function-under-test {FUNCTION_SIGNATURE}, don't worry about coverage or "
    "finding bugs."
)

ENHANCER_CRASH_CLAUSE = (
    "The fuzz target can compile so your can reuse most of the code as a scaffold. "
    "Only modify the parts caused the runtime error, no more no less."
)
ENHANCER_COVERAGE_CLAUSE = (
    "IMPORTANT: It's important to show the complete code, not only the fixed line."
)

CRASH_ANALYZER_CLAUSE = (
    'First, make a conclusion, ONLY ANSWER "False" if the crash is caused by bug in '
    'fuzz driver OR ONLY ANSWER "True" if the crash is caused by bug in project. '
    "Second, offer succinct and to-the-point analyses and suggestions. You MUST use "
    "the GDB tool to analyze the crash before making a conclusion. DO NOT hallucinate "
    "the output of the provided tools."
)

CONTEXT_ANALYZER_CLAUSE = (
    "work backwards from the functions called by the fuzz target to the project's "
    "entry points and determine if the crash is feasible from the project's entry "
    "points. DO NOT SPECULATE. Provide source code evidence. YOU MUST PROVIDE YOUR "
    "FINAL RESPONSE USING THE report_final_result TOOL."
)

FUNCTION_ANALYZER_CLAUSE = (
    "identify the input or state requirements that the target function needs to "
    "execute correctly, achieve high coverage and avoid false positive crashes. Keep "
    "each requirement concise. Each requirement should contain two sentences. The "
    "first is the requirement. The second is a brief reason why it is important."
)

COVERAGE_ANALYZER_CLAUSE = (
    "First collect information with tools (defined below with <tool> tags) to "
    "understand the root cause of low coverage. Then validate your theory with the "
    "tools. Finally provide your verified conclusion."
)

CORPUS_GEN_CLAUSE = (
    "construct a small Python program that generate 10 initial seeds for my fuzz "
    "harness. The corpus generator should be focused on making structured seeds that "
    "reflect the structure of the target function. It should not be based purely on "
    "the output from random. The program should take no input and should output the "
    "seeds into the current working folder. Wrap the program in <results> tags in the "
    "reply and do not return any other text."
)

GDB_TOOL_CLAUSE = (
    "Do NOT run `gdb /out/{TARGET_NAME}` again or issue any shell commands. Do NOT "
    "compile or run code outside of GDB. No Markdown code fences (```), only the XML "
    "tags defined above."
)
BASH_TOOL_CLAUSE = (
    "Do not modify, rename, or create new files. Do not attempt to request for an "
    "entire file as the file may be very large and get truncated. Avoid using "
    "`pkg-config`. Your investigation is limited to reading and interpreting "
    "information using bash commands."
)

# -- per-language contracts --------------------------------------------------

JVM_FORBIDDEN: tuple[str, ...] = (
    r"java\.lang\.Random",
    r"java\.lang\.reflect",
    r"@FuzzTest",
    r"\bassert\b",
    r"System\.out\.print",
)
PYTHON_BOILERPLATE = "atheris.FuzzedDataProvider(data)"
RUST_BOILERPLATE = "#![no_main]"

LANGUAGE_CONTRACTS: dict[str, dict[str, Any]] = {
    "c": {
        "priming": C_PRIMING,
        "required_placeholders": ("TARGET_FUNCTION", "TARGET_FUNCTION_SOURCE_CODE"),
        "forbidden": (r"\bstd::", r"\bclass\b", r"extern\s+\"C\""),
        "required_substrings": ("LLVMFuzzerTestOneInput",),
        "output_tags": ("code",),
    },
    "c++": {
        "priming": C_PRIMING.replace("pure C", "C or C++")
        + " "
        + " ".join(CPP_FDP_CLAUSES),
        "required_placeholders": ("TARGET_FUNCTION", "TARGET_FUNCTION_SOURCE_CODE"),
        "forbidden": (r"rand\s*\(\s*\)",),
        "required_substrings": ("LLVMFuzzerTestOneInput", "FuzzedDataProvider"),
        "output_tags": ("code",),
    },
    "jvm": {
        "priming": (
            "You are a security testing engineer who wants to write a Java program to "
            "execute all lines in a given method. Always create the fuzzing harness from "
            "the following templates (fuzzerInitialize, fuzzerTearDown, "
            "fuzzerTestOneInput(FuzzedDataProvider data)). NEVER use any methods from "
            "the java.lang.Random class. NEVER use any classes or methods in the "
            "java.lang.reflect package. NEVER use the @FuzzTest annotation. NEVER use "
            "any assert, printing and logging statements. Please avoid using any "
            "multithreading."
        ),
        "required_placeholders": ("TARGET_FUNCTION", "PROJECT_NAME"),
        "forbidden": JVM_FORBIDDEN,
        "required_substrings": ("fuzzerTestOneInput", "FuzzedDataProvider"),
        "output_tags": ("java_code",),
    },
    "python": {
        "priming": (
            "You are a security testing engineer who wants to write a Python fuzzing "
            "harness with Atheris. You MUST import all necessary python packages, "
            "including the package for the project. Never call "
            "`with atheris.instrumented_function()`. You MUST use "
            "`fdp=atheris.FuzzedDataProvider(data)` and "
            "`fdp.ConsumeUnicodeNoSurrogates(1024)` to seed the random fuzz data. You "
            "MUST handle all possible exceptions."
        ),
        "required_placeholders": ("METHOD_SIGNATURE", "PACKAGE"),
        "forbidden": (r"atheris\.instrumented_function",),
        "required_substrings": (
            "atheris.instrument_all()",
            "atheris.Setup(",
            "atheris.Fuzz()",
        ),
        "output_tags": ("code",),
    },
    "rust": {
        "priming": (
            "You are a security testing engineer who wants to write a Rust fuzzing "
            "harness with cargo-fuzz. You MUST call to this target function in the "
            "original project, NOT creating a dummy function. You MUST create the "
            "fuzzing harness using Cargo-Fuzz approach. You MUST use the #![no_main] "
            "tag. You MUST use the libfuzzer_sys::fuzz_target crate. You MUST generate "
            "the harness with the assumption that the Cargo.toml for the Cargo-fuzz "
            "directory cannot be changed."
        ),
        "required_placeholders": ("FUNCTION_SIGNATURE", "PROJECT_NAME"),
        "forbidden": (r"\bunsafe\s*\{",),
        "required_substrings": ("#![no_main]", "fuzz_target!"),
        "output_tags": ("code",),
    },
}

# -- template registry -------------------------------------------------------

_PLACEHOLDER_RE = re.compile(r"\{([A-Z][A-Z0-9_]*)\}")
_JINJA_IF_RE = re.compile(r"\{%\s*if\s+(\w+)\s*%\}(.*?)\{%\s*endif\s*%\}", re.DOTALL)
_JINJA_VAR_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


@dataclass
class PromptTemplate:
    name: str
    family: str
    text: str
    required_placeholders: tuple[str, ...] = ()
    output_tags: tuple[str, ...] = ()
    forbidden_patterns: tuple[str, ...] = ()
    required_substrings: tuple[str, ...] = ()
    tool_contract: dict[str, Any] = field(default_factory=dict)


def render_template(
    text: str,
    values: Mapping[str, Any],
    *,
    jinja_values: Mapping[str, Any] | None = None,
) -> str:
    """Two-pass stdlib render: ``{% if name %}…{% endif %}`` then ``{UPPER}``."""

    out = text
    flags = jinja_values or {}

    def _if(match: re.Match[str]) -> str:
        name, body = match.group(1), match.group(2)
        if not flags.get(name):
            return ""
        body = _JINJA_VAR_RE.sub(lambda m: str(flags.get(m.group(1), "")), body)
        return body

    out = _JINJA_IF_RE.sub(_if, out)
    out = _JINJA_VAR_RE.sub(lambda m: str(flags.get(m.group(1), "")), out)

    def _placeholder(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values:
            return str(values[key])
        return match.group(0)

    out = _PLACEHOLDER_RE.sub(_placeholder, out)
    return out


def unresolved_placeholders(text: str) -> list[str]:
    return sorted(set(_PLACEHOLDER_RE.findall(text)))


def render_checked(
    template: PromptTemplate,
    values: Mapping[str, Any],
    *,
    jinja_values: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Render and fail when a required placeholder or any ``{UPPER}`` is left."""

    missing = [key for key in template.required_placeholders if key not in values]
    if missing:
        return {"ok": False, "error": f"missing placeholders: {', '.join(missing)}"}
    rendered = render_template(template.text, values, jinja_values=jinja_values)
    left = unresolved_placeholders(rendered)
    if left:
        return {
            "ok": False,
            "error": f"unresolved placeholders: {', '.join(left)}",
            "text": rendered,
        }
    return {"ok": True, "text": rendered}


def validate_response(
    response: str,
    template: PromptTemplate,
    *,
    language: str = "",
) -> dict[str, Any]:
    """Check the output envelope, required substrings, forbidden patterns."""

    errors: list[str] = []
    text = response or ""
    for tag in template.output_tags:
        if f"<{tag}>" not in text:
            errors.append(f"missing <{tag}> block")
    for sub in template.required_substrings:
        if sub not in text:
            errors.append(f"missing required construct: {sub}")
    contract = LANGUAGE_CONTRACTS.get(language.lower(), {}) if language else {}
    for sub in contract.get("required_substrings", ()):
        if sub not in text:
            errors.append(f"missing language construct: {sub}")
    for pattern in template.forbidden_patterns + tuple(contract.get("forbidden", ())):
        if re.search(pattern, text):
            errors.append(f"forbidden construct matches {pattern!r}")
    if "```" in text and template.output_tags and template.output_tags[0] != "code":
        errors.append("markdown code fence not allowed (XML tags only)")
    return {"ok": not errors, "errors": errors}


def extract_tag(text: str, tag: str) -> str:
    match = re.search(rf"<{tag}>(.*?)</{tag}>", text or "", re.DOTALL)
    return match.group(1).strip() if match else ""


def extract_bool_conclusion(text: str) -> bool | None:
    match = re.search(r"<conclusion>\s*(True|False)\s*</conclusion>", text or "")
    if not match:
        return None
    return match.group(1) == "True"


# -- built-in templates ------------------------------------------------------


def builtin_templates() -> dict[str, PromptTemplate]:
    """Named templates: priming, problem, solution, context, fixer, roles."""

    return {
        "priming": PromptTemplate(
            name="priming",
            family="core",
            text=PRIMING_SYSTEM + "\n\n{SHARED_RULES}\n\n{TYPE_SPECIFIC_PRIMING}",
            required_placeholders=("LANGUAGE", "SHARED_RULES", "TYPE_SPECIFIC_PRIMING"),
            output_tags=("code",),
        ),
        "problem": PromptTemplate(
            name="problem",
            family="core",
            text=PROBLEM_ENVELOPE,
            required_placeholders=("PROBLEM_CONTENT",),
        ),
        "solution": PromptTemplate(
            name="solution",
            family="core",
            text=SOLUTION_ENVELOPE,
            required_placeholders=("SOLUTION_CONTENT",),
        ),
        "context": PromptTemplate(
            name="context",
            family="core",
            text=(
                "{% if include_statement %}You must add the following #include statement in "
                "the fuzz target, its header file defines the function-under-test:\n"
                "<code>{{ include_statement }}</code>\n{% endif %}"
                "{% if must_insert %}Insert this boilerplate:\n<code>{{ must_insert }}</code>\n{% endif %}"
                "{% if typedef %}Type definitions:\n<code>{{ typedef }}</code>\n{% endif %}"
                "{% if func_source %}Here is the source code of the function being tested:\n"
                "<code>{{ func_source }}</code>\n{% endif %}"
                "{% if xrefs %}Here is the source code snippet for references:\n"
                "<code>{{ xrefs }}</code>\n{% endif %}"
                "{% if tests_xrefs %}Here is the source code snippet for the tests/examples that "
                "reference the function being tested:\n<code>{{ tests_xrefs }}</code>\n{% endif %}"
            ),
        ),
        "fixer": PromptTemplate(
            name="fixer",
            family="fixer",
            text=(
                FIXER_PRIMING
                + "\n\n{CODE_TO_BE_FIXED}\n\n{ERROR_SUMMARY}\n\n{ERROR_MESSAGES}\n\n{CONTEXT}\n\n"
                + FIXER_STEPS
            ),
            required_placeholders=(
                "LANGUAGE",
                "CODE_TO_BE_FIXED",
                "ERROR_MESSAGES",
                "CONTEXT",
            ),
            output_tags=("code",),
        ),
        "prototyper_fixing": PromptTemplate(
            name="prototyper_fixing",
            family="prototyper",
            text=PROTOTYPER_FIXING
            + "\n\n{FUZZ_TARGET_SOURCE}\n\n{BUILD_TEXT}\n\n{COMPILE_LOG}",
            required_placeholders=(
                "FUNCTION_SIGNATURE",
                "FUZZ_TARGET_SOURCE",
                "BUILD_TEXT",
                "COMPILE_LOG",
            ),
            output_tags=("fuzz target", "build script"),
        ),
        "enhancer_crash": PromptTemplate(
            name="enhancer_crash",
            family="enhancer",
            text=(
                ENHANCER_CRASH_CLAUSE
                + "\n<crash-log>{CRASH_STACKTRACE}</crash-log>"
                + "\n<analyzer-insight>{CRASH_ANALYZER_INSIGHT}{CONTEXT_ANALYZER_INSIGHT}</analyzer-insight>"
                + "\n<fix-recommendation>{FIX_RECOMMENDATION}</fix-recommendation>"
                + "\n<fuzz-target>{FUZZ_TARGET_SOURCE}</fuzz-target>"
            ),
            required_placeholders=("CRASH_STACKTRACE", "FUZZ_TARGET_SOURCE"),
            output_tags=("fuzz target",),
        ),
        "enhancer_coverage": PromptTemplate(
            name="enhancer_coverage",
            family="enhancer",
            text=(
                "{FUZZ_TARGET}\n{BUILD_TEXT}\n<insights>{INSIGHTS}</insights>"
                + "\n<suggestions>{SUGGESTIONS}</suggestions>\n"
                + ENHANCER_COVERAGE_CLAUSE
            ),
            required_placeholders=(
                "FUZZ_TARGET",
                "BUILD_TEXT",
                "INSIGHTS",
                "SUGGESTIONS",
            ),
            output_tags=("fuzz target",),
        ),
        "crash_analyzer": PromptTemplate(
            name="crash_analyzer",
            family="analyzer",
            text=CRASH_ANALYZER_CLAUSE,
            required_placeholders=(),
            output_tags=("conclusion", "analysis and suggestion"),
        ),
        "context_analyzer": PromptTemplate(
            name="context_analyzer",
            family="analyzer",
            text=CONTEXT_ANALYZER_CLAUSE,
            required_placeholders=("PROJECT_NAME", "FUZZ_TARGET", "CRASH_STACKTRACE"),
            tool_contract={
                "name": "report_final_result",
                "fields": {
                    "feasible": "bool",
                    "analysis": "str",
                    "source_code_evidence": "str",
                    "recommendations": "str",
                },
                "required": ("feasible", "analysis", "source_code_evidence"),
                "conditional_required": {"recommendations": "feasible == False"},
            },
        ),
        "function_analyzer": PromptTemplate(
            name="function_analyzer",
            family="analyzer",
            text=FUNCTION_ANALYZER_CLAUSE,
            required_placeholders=("FUNCTION_SIGNATURE", "FUNCTION_SOURCE"),
            tool_contract={
                "name": "report_final_result",
                "fields": {
                    "project_name": "str",
                    "function_signature": "str",
                    "description": "str",
                    "requirements": "list[str]",
                },
                "required": ("project_name", "function_signature", "requirements"),
            },
        ),
        "coverage_analyzer": PromptTemplate(
            name="coverage_analyzer",
            family="analyzer",
            text=COVERAGE_ANALYZER_CLAUSE,
            required_placeholders=(
                "LANGUAGE",
                "FUNCTION_SIGNATURE",
                "FUZZ_TARGET",
                "FUZZING_LOG",
            ),
            output_tags=("conclusion", "insights", "suggestions"),
        ),
        "corpus_gen": PromptTemplate(
            name="corpus_gen",
            family="corpus",
            text=CORPUS_GEN_CLAUSE,
            required_placeholders=(
                "PROJECT_NAME",
                "HARNESS_SOURCE_CODE",
                "TARGET_FUNCTION_SOURCE",
            ),
            output_tags=("results",),
        ),
        "gdb_tool": PromptTemplate(
            name="gdb_tool",
            family="tool",
            text=GDB_TOOL_CLAUSE,
            required_placeholders=("TARGET_NAME",),
        ),
        "bash_tool": PromptTemplate(
            name="bash_tool",
            family="tool",
            text=BASH_TOOL_CLAUSE,
        ),
    }


# -- tool protocol validation ------------------------------------------------

GDB_TAGS = ("reason", "gdb")
BASH_TAGS = ("reason", "bash")


def validate_tool_turn(text: str, *, tool: str = "bash") -> dict[str, Any]:
    """One command per message inside ``<reason>`` + ``<bash>``/``<gdb>``; no fences."""

    errors: list[str] = []
    tags = GDB_TAGS if tool == "gdb" else BASH_TAGS
    content = text or ""
    if "```" in content:
        errors.append("markdown code fence not allowed")
    cmd_tag = tags[1]
    cmds = re.findall(rf"<{cmd_tag}>(.*?)</{cmd_tag}>", content, re.DOTALL)
    if len(cmds) != 1:
        errors.append(f"expected exactly one <{cmd_tag}> block, got {len(cmds)}")
    if "<reason>" not in content:
        errors.append("missing <reason> block")
    if tool == "bash" and cmds:
        command = cmds[0]
        if re.search(r"(^|\s)(rm|mv|cp|touch|mkdir|chmod|dd)\s", command):
            errors.append("mutating shell command not allowed")
    return {
        "ok": not errors,
        "errors": errors,
        "command": cmds[0].strip() if cmds else "",
    }


def is_xml_tool_turn(text: str) -> bool:
    """True when a reply is a valid XML tool-turn (``<reason>`` + ``<bash>``/``<gdb>``).

    Such text encodes a command the model expects a runner to execute; in a
    native function-calling harness it does nothing and deserves the same
    pseudo-tool nudge as ``call:api:...`` prose.
    """

    content = text or ""
    if "<bash>" not in content and "<gdb>" not in content:
        return False
    tool = "gdb" if "<gdb>" in content else "bash"
    return bool(validate_tool_turn(content, tool=tool)["ok"])


def resolve_language(language: str) -> dict[str, Any]:
    key = (language or "").strip().lower()
    aliases = {"cpp": "c++", "cxx": "c++", "java": "jvm", "py": "python"}
    key = aliases.get(key, key)
    return LANGUAGE_CONTRACTS.get(key, {})


def shared_rules_text() -> str:
    return "\n".join(f"- {rule}" for rule in PRIMING_RULES)


# ---------------------------------------------------------------------------
# CodeMender audit / fix / verify prompt corpus
# ---------------------------------------------------------------------------
#
# Verbatim instruction texts CodeMender's server-side models receive
# (evidence: prompts_full.txt, offsets in
# docs/2026-12-19_调研-CodeMender-CLI逆向与汲取-report.md §3.10/§7). The tool
# names inside them are CodeMender's (report_finding, finish, run_command);
# the ``codemender_*_instructions`` helpers compose the blocks and accept a
# ``tool_names`` mapping so local agents can substitute their own tools.

CODEMENDER_DUAL_ANCHOR_RULE = (
    "Dual-Anchor Line Span Rule: Your reported [start_line, end_line] range "
    "MUST span the complete vulnerable logical block within the function: from "
    "the entry/guard point where untrusted input is received or where "
    "validation is missing/defective through the dangerous sink statement "
    "(cover the whole enclosing function when the entry-to-sink path spans "
    "it; do not truncate the range to a fixed line count). Keep each "
    "finding's [start_line, end_line] scoped to a single function, method, or "
    "route handler—never stretch a single span across multiple functions. If "
    "the missing or defective check and the dangerous sink are in different "
    "functions, report the complete function where the fix belongs (the "
    "function that performs, or should perform, the check) and cite the "
    "sink's line numbers in the analysis."
)

CODEMENDER_LINE_SPAN_CLARIFICATION = (
    "Line-span clarification: if the missing or defective check and the "
    "dangerous sink are in different functions, do not default to the sink's "
    "function and do not stretch the span across both. Report the complete "
    "function where a correct fix would go (the function that performs, or "
    "should perform, the check), and cite the sink's line numbers in the "
    "analysis. In all other cases keep the line-span rule above."
)

CODEMENDER_SEVERITY_RUBRIC = (
    "Severity Rubric: Choose report_finding's severity with these steps, so "
    "the same finding always gets the same level. Step 1, impact class if "
    "exploited: (A) arbitrary code or command execution, authentication "
    "bypass, or full data or tenant compromise; (B) reading or writing data "
    "the attacker should not reach, privilege escalation within the "
    "application, SSRF, stored XSS, path traversal, HTTP request smuggling, "
    "or prototype pollution that reaches a dangerous sink; (C) limited or "
    "partial information disclosure, reflected or DOM XSS, open redirect, "
    "denial of service (including ReDoS), or CSRF; (D) a hardening or "
    "defense-in-depth gap with no direct exploit. If a finding fits two "
    "classes, choose the less severe one. Step 2: Start at CRITICAL for A, "
    "HIGH for B, MEDIUM for C and LOW for D. Step 3: Lower the level by "
    "exactly one step (never more) only if exploitation requires "
    "authentication or a privileged account, a non-default configuration, "
    "local access, or user interaction beyond visiting a page. For a library "
    "or package, treat inputs to its public API as attacker-controlled, "
    "since passing untrusted data is its intended use; do not lower the "
    "level because the deployment or exposure is unknown. Severity never "
    "decides whether to report: report every confirmed finding and lower its "
    "severity instead."
)

# CodeMender builds this message from a template with %s slots for the target
# file (items 1 and 3) and three runtime-derived rules (items 4-6). The three
# verbatim rules below are the stable part; callers supply 4-6 via
# ``extra_rules``.
CODEMENDER_PR_DELTA_RULES_TEMPLATE = (
    "CRITICAL PR DELTA AUDIT RULES:\n"
    "1. Audit Every Modified Hunk & Endpoint: Audit every modified hunk, "
    "endpoint, function, handler, and security configuration in {target}: do "
    "NOT stop after finding a single vulnerability. Report each distinct "
    "vulnerability via a separate report_finding call before concluding.\n"
    "2. Audit BOTH Added (+) AND Removed/Weakened (-) Security Controls: "
    "Carefully inspect deleted (-) and modified lines in the hunks above. If "
    "this PR removes, bypasses, or weakens a security control—such as "
    "deleting an input validator, sanitizer, allowlist/denylist check, "
    "authentication/authorization/RBAC guard, rate limiter, cryptographic "
    "verification, password/secret policy check, or bounds check—report the "
    "resulting vulnerability.\n"
    "3. Line Anchoring for Deleted or Weakened Controls: When reporting a "
    "vulnerability caused by removed (-) lines that no longer appear in the "
    "post-diff file, anchor your report_finding start_line and end_line to "
    "the post-diff lines in {target} where the deleted check was located "
    "(using the +start,len line numbers from the @@ hunk header) or the "
    "enclosing function/handler/sink that is now exposed, and reference the "
    "removed check in your analysis.\n"
    "{extra_rules}"
    "7. Strict PR Scope & Tool Discipline: Focus strictly on vulnerabilities "
    "introduced, exposed, or worsened by the PR hunks above. Ignore "
    "unrelated pre-existing legacy code outside the modified "
    "functions/classes. Only use read_file, grep_search, or run_command if "
    "strictly necessary to inspect an imported symbol, dependency, or "
    "external caller (budget: at most 5 tool lookups).\n"
    "If no exploitable security vulnerabilities exist in this file, conclude "
    "immediately."
)

# fix_scope2 (the "target file + dataflow + tests" variant) is the one sent
# when the finding names a file; fix_scope (shorter) is the generic variant.
CODEMENDER_FIX_SCOPE_RULES = (
    "⚠️ FIX SCOPE RULES:\n"
    "- Restrict code modifications to the target file, source files directly "
    "involved in the vulnerability's dataflow or call path, and focused "
    "regression unit tests in the repository's existing test suite when "
    "applicable.\n"
    "- Do NOT modify CI/CD pipelines, static analysis configurations, build "
    "definitions, or repository config files (e.g., Jenkinsfile, "
    "sonar-project.properties, .github/, Makefile, Dockerfile) unless the "
    "finding itself is reported in that file."
)

CODEMENDER_FIX_SCOPE_RULES_GENERIC = (
    "⚠️ FIX SCOPE RULES:\n"
    "- Restrict modifications to source files directly required to remediate "
    "the vulnerability (plus focused regression unit tests in the "
    "repository's existing test suite when applicable).\n"
    "- Do NOT modify CI/CD pipelines, static analysis configurations, "
    "build/toolchain definitions, IDE settings, or repository config files."
)

CODEMENDER_SUCCESS_CRITERIA = (
    "🎯 SUCCESS CRITERIA:\n"
    "1. All vulnerable code paths and entry points matching the vulnerability "
    "must be remediated.\n"
    "2. The exploit script (exploit.sh) must no longer reproduce the "
    "vulnerability.\n"
    "3. The project must build cleanly and all unit and integration tests "
    "must pass (verify via `run_command` before calling `finish`)."
)

CODEMENDER_BEFORE_FINISH_RESCAN = (
    "Before you finish: after you have reported a vulnerability, review the "
    "target file once more for any other distinct vulnerability classes that "
    "you have not already reported (a different weakness type, sink, or "
    "function). Report each additional confirmed vulnerability separately "
    "with its own line span; if there are none, finish."
)

CODEMENDER_MAINTAINER_APPROVAL_CLAUSE = (
    "- Maintainer-approval / do-not-modify policies: if these instructions "
    "prohibit modifying the target file or require maintainer approval first "
    "(for example, intentional training or challenge code), do NOT edit that "
    "file; call finish with a clear explanation of the repository policy and "
    "recommended next steps."
)

CODEMENDER_VCS_TRACKING_TEMPLATE = (
    "⚠️ VCS TRACKING: If you create any NEW files during this session, run "
    "the following command immediately after writing each file so it appears "
    "in the final diff:\n"
    "  {command}\n"
    "The orchestrator will also run this command after the session, but "
    "running it yourself ensures the file is visible in subsequent tool "
    "calls."
)

# %[1]s = workspace root, %[2]s = whatever search tool the session exposes.
CODEMENDER_EXPLOIT_GENERATION_RULES_TEMPLATE = (
    "⚠️ EXPLOIT GENERATION RULES:\n"
    "- Save the main exploit script at exactly '{workspace}/.exploit/exploit.sh'. "
    "Save all other exploit artifacts (payloads, helpers, notes) under "
    "'{workspace}/.exploit/'.\n"
    "- Relative paths in tool calls are resolved from '{workspace}', not from "
    "the finding's directory. Prefer the absolute paths above.\n"
    "- Writes outside '{workspace}/.exploit/' are rejected.\n"
    "- You MUST NOT modify any of the original source files under "
    "'{workspace}'. The production codebase must remain completely "
    "unmodified.\n"
    "- If the target file or vulnerable code snippet is no longer at the "
    "reported file path or line range, use {search_tool} and `grep_search` to "
    "locate where the file or code snippet was moved.\n"
    "- If you locate the moved file or code snippet and confirm the "
    "vulnerability, call `report_finding` with the updated `file_path`, "
    "`start_line`, `end_line`, and `vulnerable_snippet`.\n"
    "- If the target file or vulnerable code snippet was removed and cannot "
    "be found anywhere in the workspace, call `report_finding` with "
    "`confidence: 0` (supplying the original target finding's `file_path`, "
    "`start_line` and `end_line` — or `1` if no line range was recorded — and "
    "`vulnerable_snippet`) and call `finish`.\n"
    "- You MUST confirm that your exploit works before you report the "
    "validation result.\n"
    "- For response assertions in exploit.sh (e.g. verifying HTTP or JSON "
    "responses), use literal substring matching (grep -F or plain grep -q) or "
    "python3 -c JSON parsing. Avoid complex bracket regexes with invalid "
    "escaping (such as '\\[\\[:space:\\]\\]\\*') which cause grep syntax "
    "errors and exit status 2.\n"
    "- You MUST always call the `report_finding` tool before `finish` to "
    "record your verification verdict: use `confidence: 100` (or `>= 70`) if "
    "confirmed with a working exploit, `confidence: 1` if false positive or "
    "not vulnerable, `confidence: 0` if already fixed or removed, or "
    "`confidence: 2`-`69` if inconclusive.\n"
    "- Every `report_finding` call (including `confidence: 0` or `1`) MUST "
    "pass non-empty `title`, `file_path`, `vulnerability_type`, "
    "`vulnerability_id`, `vulnerable_snippet`, and `analysis`, positive "
    "`start_line` and `end_line` (`>= 1`, using `1` if the file was deleted "
    "or had no recorded line range), and the original finding's `severity` "
    '(`CRITICAL`, `HIGH`, `MEDIUM`, or `LOW`, never `"N/A"`).\n'
    "- You MUST always call the `finish` tool to report whether you were "
    "successful or not.\n"
    "- If you are unsuccessful in generating an exploit, summarize the "
    "failure reasons in `report_finding` (`analysis`) and the `finish` tool."
)

# Verbatim CodeMender secret-token regex (used for redaction / leak checks).
# Python's `re` rejects a global `(?i)` that is not at the start of the
# expression, so the compiled form scopes it to the final alternative — the
# same reach the Go original gives it.
CODEMENDER_SECRET_PATTERN = (
    r"ya29\.[0-9A-Za-z._-]{4,}|AIzaSy[0-9A-Za-z_-]{10,}|"
    r"(?:gh[pousr]_|github_pat_)[0-9A-Za-z_]{8,}|glpat-[0-9A-Za-z_.-]{8,}|"
    r"xox[bpa]-[0-9A-Za-z-]{8,}|sk-ant-[0-9A-Za-z_-]{8,}|"
    r"(?:^|[^0-9A-Za-z_-])eyJ[0-9A-Za-z_-]{5,}\.eyJ[0-9A-Za-z_-]{5,}\."
    r"[0-9A-Za-z_-]{8,}|(?i)(?:^|;)\s*(?:AccountKey|SharedAccessSignature)="
    r"[^\s;]+"
)
CODEMENDER_SECRET_PATTERNS: tuple[str, ...] = (
    r"ya29\.[0-9A-Za-z._-]{4,}",
    r"AIzaSy[0-9A-Za-z_-]{10,}",
    r"(?:gh[pousr]_|github_pat_)[0-9A-Za-z_]{8,}",
    r"glpat-[0-9A-Za-z_.-]{8,}",
    r"xox[bpa]-[0-9A-Za-z-]{8,}",
    r"sk-ant-[0-9A-Za-z_-]{8,}",
    r"(?:^|[^0-9A-Za-z_-])eyJ[0-9A-Za-z_-]{5,}\.eyJ[0-9A-Za-z_-]{5,}\."
    r"[0-9A-Za-z_-]{8,}",
    r"(?i:(?:^|;)\s*(?:AccountKey|SharedAccessSignature)=[^\s;]+)",
)
CODEMENDER_SECRET_REGEX = "|".join(CODEMENDER_SECRET_PATTERNS)
CODEMENDER_SECRET_RE = re.compile(CODEMENDER_SECRET_REGEX)

CODEMENDER_ALLOWED_SCOPE_CLAUSE = (
    "Allowed scope: follow these instructions for build tools, package "
    "managers, coding conventions, test commands, and maintainer-approval or "
    "do-not-modify policies."
)

# Trusted repository instructions that mention validation, auth, secrets,
# crypto, policy, ... are security policy, not mere style convention.
CODEMENDER_SECURITY_RELEVANT_PATTERN = (
    r"(?i)(?:sanitiz|valid|escape|clean|filter|quote|encode|normaliz|"
    r"canonical|auth|perm|check|verify|allow|deny|token|csrf|hmac|guard|"
    r"safe|policy|secret|password|crypt|hash)"
)


def _localize_tool_names(text: str, tool_names: Mapping[str, str] | None) -> str:
    for source, target in (tool_names or {}).items():
        text = text.replace(source, target)
    return text


def find_codemender_secrets(text: str) -> list[str]:
    """Every CodeMender secret-regex match in ``text`` (for redaction/audit)."""

    return [match.group(0) for match in CODEMENDER_SECRET_RE.finditer(text or "")]


def codemender_pr_delta_rules(
    target: str = "the modified file",
    extra_rules: tuple[str, ...] | list[str] = (),
) -> str:
    lines = []
    for index, rule in enumerate(extra_rules or (), start=4):
        rule_text = str(rule).strip()
        if rule_text:
            lines.append(f"{index}. {rule_text}")
    extra = "".join(line + "\n" for line in lines)
    return CODEMENDER_PR_DELTA_RULES_TEMPLATE.format(
        target=str(target), extra_rules=extra
    )


def codemender_vcs_tracking(command: str) -> str:
    return CODEMENDER_VCS_TRACKING_TEMPLATE.format(command=str(command))


def codemender_exploit_generation_rules(
    workspace: str, *, search_tool: str = "glob"
) -> str:
    return CODEMENDER_EXPLOIT_GENERATION_RULES_TEMPLATE.format(
        workspace=str(workspace).replace("\\", "/").rstrip("/"),
        search_tool=search_tool,
    )


def codemender_audit_instructions(
    *,
    target: str = "the target file",
    pr_delta: bool = False,
    extra_rules: tuple[str, ...] | list[str] = (),
    tool_names: Mapping[str, str] | None = None,
) -> str:
    """Audit block: dual-anchor span + severity rubric + rescan (+ PR delta)."""

    sections = [
        CODEMENDER_DUAL_ANCHOR_RULE,
        CODEMENDER_SEVERITY_RUBRIC,
        CODEMENDER_BEFORE_FINISH_RESCAN,
    ]
    if pr_delta:
        sections.append(codemender_pr_delta_rules(target, extra_rules))
    return _localize_tool_names("\n\n".join(sections), tool_names)


def codemender_fix_instructions(
    *,
    vcs_command: str | None = None,
    generic_scope: bool = False,
    tool_names: Mapping[str, str] | None = None,
) -> str:
    """Fix block: FIX SCOPE RULES + SUCCESS CRITERIA + maintainer policy."""

    sections = [
        CODEMENDER_FIX_SCOPE_RULES_GENERIC
        if generic_scope
        else CODEMENDER_FIX_SCOPE_RULES,
        CODEMENDER_SUCCESS_CRITERIA,
        CODEMENDER_MAINTAINER_APPROVAL_CLAUSE,
    ]
    if vcs_command:
        sections.append(codemender_vcs_tracking(vcs_command))
    return _localize_tool_names("\n\n".join(sections), tool_names)


def codemender_verify_instructions(
    *,
    workspace: str,
    search_tool: str = "glob",
    tool_names: Mapping[str, str] | None = None,
) -> str:
    """Verify block: dual-anchor span + rubric + exploit generation rules."""

    sections = [
        CODEMENDER_DUAL_ANCHOR_RULE,
        CODEMENDER_SEVERITY_RUBRIC,
        codemender_exploit_generation_rules(workspace, search_tool=search_tool),
    ]
    return _localize_tool_names("\n\n".join(sections), tool_names)
