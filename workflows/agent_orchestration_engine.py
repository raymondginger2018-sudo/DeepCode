try:
    from .agent_orchestration_engine_part import orchestrate_document_preprocessing_agent, orchestrate_code_planning_agent, automate_repository_acquisition_agent, orchestrate_codebase_intelligence_agent, synthesize_code_implementation_agent, run_chat_planning_agent, execute_multi_agent_research_pipeline, paper_code_preparation, execute_chat_based_planning_pipeline
except ImportError:
    from agent_orchestration_engine_part import orchestrate_document_preprocessing_agent, orchestrate_code_planning_agent, automate_repository_acquisition_agent, orchestrate_codebase_intelligence_agent, synthesize_code_implementation_agent, run_chat_planning_agent, execute_multi_agent_research_pipeline, paper_code_preparation, execute_chat_based_planning_pipeline  # type: ignore

"""
Intelligent Agent Orchestration Engine for Research-to-Code Automation

This module serves as the core orchestration engine that coordinates multiple specialized
AI agents to automate the complete research-to-code transformation pipeline:

1. Research Analysis Agent - Intelligent content processing and extraction
2. Workspace Infrastructure Agent - Automated environment synthesis
3. Code Architecture Agent - AI-driven design and planning
4. Reference Intelligence Agent - Automated knowledge discovery
5. Repository Acquisition Agent - Intelligent code repository management
6. Codebase Intelligence Agent - Advanced relationship analysis
7. Code Implementation Agent - AI-powered code synthesis

Core Features:
- Multi-agent coordination with intelligent task distribution
- Local environment automation for seamless deployment
- Real-time progress monitoring with comprehensive error handling
- Adaptive workflow optimization based on processing requirements
- Advanced intelligence analysis with configurable performance modes

Architecture:
- Async/await based high-performance agent coordination
- Modular agent design with specialized role separation
- Intelligent resource management and optimization
- Comprehensive logging and monitoring infrastructure
"""

import asyncio
import json
import os
import re
import textwrap
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

# MCP Agent imports
from core.compat import Agent, RequestParams
from core.agent_runtime.runner import AgentRunResult
from core.llm_runtime import attach_workflow_llm

# Local imports
from prompts.code_prompts import (
    PAPER_REFERENCE_ANALYZER_PROMPT,
    CHAT_AGENT_PLANNING_PROMPT,
)
from utils.file_processor import FileProcessor
from workflows.code_implementation_workflow import CodeImplementationWorkflow
from tools.pdf_downloader import move_file_to, download_file_to
from utils.llm_utils import (
    should_use_document_segmentation,
    get_adaptive_prompts,
    get_token_limits,
)
from workflows.agents.document_segmentation_agent import prepare_document_segments
from workflows.agents.requirement_analysis_agent import RequirementAnalysisAgent
from workflows.environment import prepare_workflow_environment
from workflows.planning_runtime import (
    append_planning_attempt,
    build_planning_checkpoint_callback,
    clear_planning_checkpoint,
    coerce_text_to_minimal_plan,
    is_existing_plan_usable,
    read_planning_meta,
    validate_plan_text,
    write_planning_meta,
)
from workflows.plan_review_runtime import (
    PlanReviewCallback,
    PlanReviewCancelled,
    run_plan_review_gate,
)
from workflows.workflow_context import WorkflowContext

# Environment configuration
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # Prevent .pyc file generation

_DEFAULT_CODE_ANALYZER_TIMEOUT_S = 180


def _get_code_analyzer_timeout_s() -> int:
    """Return the wall-clock timeout for a single planning LLM attempt."""
    raw = (
        os.environ.get("DEEPCODE_CODE_ANALYZER_TIMEOUT_S")
        or os.environ.get("NANOBOT_CODE_ANALYZER_TIMEOUT_S")
        or ""
    ).strip()
    if not raw:
        return _DEFAULT_CODE_ANALYZER_TIMEOUT_S
    try:
        value = int(raw)
    except ValueError:
        print(
            f"⚠️ Invalid code analyzer timeout '{raw}', using default {_DEFAULT_CODE_ANALYZER_TIMEOUT_S}s"
        )
        return _DEFAULT_CODE_ANALYZER_TIMEOUT_S
    if value <= 0:
        print(
            f"⚠️ Non-positive code analyzer timeout '{raw}', using default {_DEFAULT_CODE_ANALYZER_TIMEOUT_S}s"
        )
        return _DEFAULT_CODE_ANALYZER_TIMEOUT_S
    return value


async def _generate_plan_with_single_agent(
    planner_agent: Agent,
    *,
    message: str,
    request_params: RequestParams,
    timeout_s: int,
    logger,
) -> AgentRunResult:
    """Generate a plan with the planner agent only.

    This path is used as the stable default for traditional full-document
    planning when the paper content is already preloaded locally. In practice
    it avoids the slowest branch in the parallel planning fan-out while still
    producing a complete YAML plan for the downstream workflow.
    """
    async with planner_agent:
        planner_llm = await attach_workflow_llm(planner_agent, phase="planning")
        logger.info(
            f"Single-agent planning started (timeout={timeout_s}s, agent={planner_agent.name})"
        )
        return await planner_llm.generate(
            message=message,
            request_params=request_params,
        )


def _load_paper_markdown_content(paper_dir: str, logger) -> tuple[str, str]:
    """Load the primary markdown artifact used for planning."""
    markdown_candidates = [
        filename
        for filename in os.listdir(paper_dir)
        if filename.endswith(".md")
        and not filename.endswith("implement_code_summary.md")
    ]
    if not markdown_candidates:
        raise FileNotFoundError(f"No markdown file found in {paper_dir}")

    paper_file_path = os.path.join(paper_dir, markdown_candidates[0])
    with open(paper_file_path, "r", encoding="utf-8") as f:
        paper_content = f.read()

    logger.info(
        f"Loaded paper markdown for planning: {paper_file_path} ({len(paper_content)} chars)"
    )
    return paper_file_path, paper_content


def _load_document_segments_context(
    paper_dir: str, *, max_segments: int = 8, max_chars: int = 24000
) -> Optional[str]:
    """Build deterministic planner context from the segmentation index."""
    index_path = os.path.join(paper_dir, "document_segments", "document_index.json")
    if not os.path.exists(index_path):
        return None

    with open(index_path, "r", encoding="utf-8") as f:
        index_data = json.load(f)

    segments = index_data.get("segments") or []
    if not segments:
        return None

    ranked_segments = sorted(
        segments,
        key=lambda seg: (
            float((seg.get("relevance_scores") or {}).get("code_planning", 0.0)),
            int(seg.get("char_count", 0)),
        ),
        reverse=True,
    )

    selected_segments: List[Dict[str, Any]] = []
    selected_chars = 0
    for segment in ranked_segments:
        content = (segment.get("content") or "").strip()
        if not content:
            continue
        content_len = len(content)
        if selected_segments and (
            len(selected_segments) >= max_segments
            or selected_chars + content_len > max_chars
        ):
            continue
        selected_segments.append(segment)
        selected_chars += content_len
        if len(selected_segments) >= max_segments or selected_chars >= max_chars:
            break

    if not selected_segments:
        return None

    overview = (
        f"document_type={index_data.get('document_type', 'unknown')}, "
        f"strategy={index_data.get('segmentation_strategy', 'unknown')}, "
        f"total_segments={index_data.get('total_segments', len(segments))}"
    )
    chunks = [f"SEGMENT OVERVIEW: {overview}"]
    for idx, segment in enumerate(selected_segments, start=1):
        relevance = (segment.get("relevance_scores") or {}).get("code_planning", 0.0)
        chunks.append(
            textwrap.dedent(
                f"""\
                --- SEGMENT {idx} ---
                title: {segment.get("title", f"Segment {idx}")}
                content_type: {segment.get("content_type", "general")}
                code_planning_relevance: {relevance}
                keywords: {", ".join((segment.get("keywords") or [])[:12])}
                content:
                {segment.get("content", "").strip()}
                """
            ).strip()
        )

    return "\n\n".join(chunks)


def _build_planning_message(
    *,
    paper_dir: str,
    paper_content: str,
    use_segmentation: bool,
    segmented_context: Optional[str],
) -> str:
    """Create planner input for segmented or full-document planning."""
    if use_segmentation and segmented_context:
        return textwrap.dedent(
            f"""\
            Create a complete implementation plan for the research paper in `{paper_dir}`.

            Use the segmented document context below as the authoritative source. Produce a full YAML reproduction plan with all five required sections. Do not defer work to other agents and do not describe a parallel analysis process.

            === SEGMENTED DOCUMENT CONTEXT START ===
            {segmented_context}
            === SEGMENTED DOCUMENT CONTEXT END ===
            """
        )

    return textwrap.dedent(
        f"""\
        Analyze the research paper provided below and generate a comprehensive code reproduction plan.

        === PAPER CONTENT START ===
        {paper_content}
        === PAPER CONTENT END ===

        Based on this paper, generate a complete implementation plan detailed enough for independent implementation.
        """
    )


def _planner_instruction(base_prompt: str, *, use_segmentation: bool) -> str:
    """Return the planner prompt aligned with the tools actually attached."""
    if not use_segmentation:
        return base_prompt
    return (
        base_prompt
        + "\n\n# RUNTIME TOOL CONTRACT OVERRIDE\n"
        + "You do not have access to any tools in this planning step. The segmented document context is already provided in the user message and is authoritative. Do not request, mention, or emit read_document_segments calls. Do not output XML-like <tool_call> text. Produce the final YAML plan immediately with these exact required keys: file_structure, implementation_components, validation_approach, environment_setup, implementation_strategy.\n"
    )


def _is_deferred_planning_output(text: str) -> bool:
    """Return True when the planner defers work instead of producing a plan."""
    lowered = (text or "").lower()
    return any(
        marker in lowered
        for marker in (
            "<tool_call",
            "read_document_segments",
            "need to gather more",
            "let me read",
            "before creating the complete plan",
        )
    )


def _assess_output_completeness(text: str) -> float:
    """
    Accurately assess the completeness of YAML-formatted implementation plans.

    Based on the actual requirements of CODE_PLANNING_PROMPT_TRADITIONAL:
    1. Check if all 5 required YAML sections are present
    2. Verify YAML structure integrity (start and end markers)
    3. Check if the last line is truncated
    4. Verify minimum reasonable length

    Returns:
        float: Completeness score (0.0-1.0), higher indicates more complete
    """
    if not text or len(text.strip()) < 500:
        return 0.0

    score = 0.0
    text_lower = text.lower()

    # 1. Check for 5 required YAML sections (weight: 0.5 - most important)
    # These are the 5 sections explicitly required by the prompt
    required_sections = [
        "file_structure:",
        "implementation_components:",
        "validation_approach:",
        "environment_setup:",
        "implementation_strategy:",
    ]

    sections_found = sum(1 for section in required_sections if section in text_lower)
    section_score = sections_found / len(required_sections)
    score += section_score * 0.5

    print(f"   📋 Required sections: {sections_found}/{len(required_sections)}")

    # 2. Check YAML structure integrity (weight: 0.2)
    has_yaml_start = any(
        marker in text
        for marker in ["```yaml", "complete_reproduction_plan:", "paper_info:"]
    )
    has_yaml_end = any(
        marker in text[-500:]
        for marker in ["```", "implementation_strategy:", "validation_approach:"]
    )

    if has_yaml_start and has_yaml_end:
        score += 0.2
    elif has_yaml_start:
        score += 0.1

    # 3. Check last line integrity (weight: 0.15)
    lines = text.strip().split("\n")
    if lines:
        last_line = lines[-1].strip()
        # YAML's last line is usually an indented content line or end marker
        if (
            last_line.endswith(("```", ".", ":", "]", "}"))
            or last_line.startswith(
                ("-", "*", " ")
            )  # YAML list items or indented content
            or (
                len(last_line) < 100 and not last_line.endswith(",")
            )  # Short line and not truncated
        ):
            score += 0.15
        else:
            # Long line without proper ending, likely truncated
            print(f"   ⚠️  Last line suspicious: '{last_line[-50:]}'")

    # 4. Check reasonable minimum length (weight: 0.15)
    # A complete 5-section plan should be at least 8000 characters
    length = len(text)
    if length >= 10000:
        score += 0.15
    elif length >= 5000:
        score += 0.10
    elif length >= 2000:
        score += 0.05

    print(f"   📏 Content length: {length} chars")

    return min(score, 1.0)


def _adjust_params_for_retry(params: RequestParams, retry_count: int) -> RequestParams:
    """
    Token减少策略以适应模型context限制

    策略说明（针对总context有限的模型，例如 qwen/qwen-max 的 32768 token 限制）：
    - 第1次重试：REDUCE到retry_max_tokens（从 deepcode_config.json 读取）
    - 第2次重试：REDUCE到retry_max_tokens的80%
    - 第3次重试：REDUCE到retry_max_tokens的60%
    - 降低temperature提高稳定性和可预测性

    为什么要REDUCE而不是INCREASE？
    - 模型总 context = input + output。
    - 当遇到 "maximum context length exceeded" 错误时，说明 input + requested_output 超限。
    - INCREASING max_tokens 只会让问题更严重；正确做法是 DECREASE output tokens
      为更多 input 留出空间。
    """
    _, retry_max_tokens = get_token_limits()

    # Token减少策略 - 为input腾出更多空间
    if retry_count == 0:
        # 第一次重试：使用配置的retry_max_tokens
        new_max_tokens = retry_max_tokens
    elif retry_count == 1:
        # 第二次重试：减少到retry_max_tokens的80%
        new_max_tokens = int(retry_max_tokens * 0.9)
    else:
        # 第三次及以上：减少到retry_max_tokens的60%
        new_max_tokens = int(retry_max_tokens * 0.8)

    # Decrease temperature with each retry to get more consistent and predictable output
    new_temperature = max(params.temperature - (retry_count * 0.15), 0.05)

    print(f"🔧 Adjusting parameters for retry {retry_count + 1}:")
    print(f"   Token limit: {params.maxTokens} → {new_max_tokens}")
    print(f"   Temperature: {params.temperature:.2f} → {new_temperature:.2f}")
    print(
        "   💡 Strategy: REDUCE output tokens to fit within model's total context limit"
    )

    # return RequestParams(
    #     maxTokens=new_max_tokens,  # 注意：使用 camelCase
    #     temperature=new_temperature,
    # )
    return new_max_tokens, new_temperature


async def execute_requirement_analysis_workflow(
    user_input: str,
    analysis_mode: str,
    user_answers: Optional[Dict[str, str]] = None,
    logger=None,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> Dict[str, Any]:
    """
    Lightweight orchestrator to run requirement-analysis-specific flows.
    """

    normalized_input = (user_input or "").strip()
    if not normalized_input:
        return {
            "status": "error",
            "error": "User requirement input cannot be empty.",
        }

    user_answers = user_answers or {}

    try:
        async with RequirementAnalysisAgent(logger=logger) as agent:
            if progress_callback:
                progress_callback(5, "🤖 Initializing requirement analysis agent...")

            if analysis_mode == "generate_questions":
                questions = await agent.generate_guiding_questions(normalized_input)
                if progress_callback:
                    progress_callback(100, "🧠 Guiding questions generated.")
                return {
                    "status": "success",
                    "result": json.dumps(questions, ensure_ascii=False),
                }

            if analysis_mode == "summarize_requirements":
                summary = await agent.summarize_detailed_requirements(
                    normalized_input, user_answers
                )
                if progress_callback:
                    progress_callback(100, "📄 Requirement document created.")
                return {"status": "success", "result": summary}

            raise ValueError(f"Unsupported analysis_mode: {analysis_mode}")

    except Exception as exc:
        message = str(exc)
        if logger:
            try:
                logger.error("Requirement analysis workflow failed: %s", message)
            except Exception:
                pass
        return {"status": "error", "error": message}


def get_default_search_server() -> str:
    """Return the default auxiliary search server name from runtime config."""
    try:
        from core.compat.runtime import get_runtime

        default_server = (
            get_runtime().config.tools.default_search_server or "filesystem"
        )
        print(f"🔍 Using search server: {default_server}")
        return default_server
    except Exception as e:
        print(f"⚠️ Could not read default search server from config: {e}")
        print("🔍 Falling back to default search server: filesystem")
        return "filesystem"


def get_search_server_names(
    additional_servers: Optional[List[str]] = None,
) -> List[str]:
    """
    Get server names list with fetch plus the configured auxiliary server.

    Args:
        additional_servers: Optional list of additional servers to include

    Returns:
        List[str]: List of server names including fetch and optional extra servers
    """
    default_search = get_default_search_server()
    server_names = ["fetch"]

    if default_search and default_search not in server_names:
        server_names.append(default_search)

    if additional_servers:
        # Add additional servers, avoiding duplicates
        for server in additional_servers:
            if server not in server_names:
                server_names.append(server)

    return server_names


_URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)
_CHAT_PLANNING_WEB_KEYWORDS = (
    "url",
    "link",
    "web",
    "website",
    "fetch",
    "download",
    "github",
    "gitlab",
    "arxiv",
    "链接",
    "网址",
    "网页",
    "联网",
    "在线",
    "下载",
)


def _chat_planning_needs_fetch(user_input: str) -> bool:
    """Return whether chat planning needs network-backed fetch tools."""
    text = user_input or ""
    if _URL_RE.search(text):
        return True
    lowered = text.lower()
    return any(keyword in lowered for keyword in _CHAT_PLANNING_WEB_KEYWORDS)


def get_chat_planning_server_names(user_input: str) -> List[str]:
    """Expose fetch to chat planning only when the request asks for web context."""
    return ["fetch"] if _chat_planning_needs_fetch(user_input) else []


async def acquire_input_artifact(ctx: WorkflowContext, logger) -> None:
    """Phase 2 - deterministic input acquisition.

    Routes ``ctx.input_source`` to the right MCP file-downloader tool purely
    based on ``ctx.input_kind`` (already classified by Phase 0+1 in
    :func:`workflows.environment.prepare_workflow_environment`). No LLM
    call, no JSON parsing, no fallback heuristics. On failure it raises so
    that ``execute_multi_agent_research_pipeline``'s outer ``try/except``
    reports it through the standard error path.

    Replaces the legacy ``run_research_analyzer`` (LLM-classify) +
    ``run_resource_processor`` (LLM-fallback wrapper) +
    ``orchestrate_research_analysis_agent`` (sequencer) trio. Saves about
    one LLM round-trip and 10 s of artificial sleep per task.
    """

    paper_dir = str(ctx.task_dir)
    # The downloader preserves a known source extension, while still giving
    # extensionless PDF URLs a deterministic name.
    target_name = "paper.pdf"

    logger.info(f"📋 Paper ID: {ctx.task_id}")
    logger.info(f"📂 Paper directory: {paper_dir}")
    logger.info(f"📥 Processing {ctx.input_kind}: {ctx.input_source}")

    if ctx.input_kind == "url":
        operation_result = await download_file_to(
            url=ctx.input_source,
            destination=paper_dir,
            filename=target_name,
        )
    else:
        operation_result = await move_file_to(
            source=ctx.input_source,
            destination=paper_dir,
            filename=target_name,
        )

    if "[SUCCESS]" not in operation_result or "[ERROR]" in operation_result:
        logger.error(f"❌ Input acquisition failed: {operation_result}")
        raise RuntimeError(
            f"Failed to acquire input artifact for task {ctx.task_id}: "
            f"{operation_result}"
        )

    _record_acquired_artifacts(ctx)
    logger.info(f"✅ Input acquired:\n{operation_result}")


def _record_acquired_artifacts(ctx: WorkflowContext) -> None:
    """Enforce Phase 2's contract and record the original + Markdown paths."""

    markdown_candidates = sorted(ctx.task_dir.glob("*.md"))
    if not markdown_candidates:
        raise RuntimeError(
            "Input was copied, but conversion did not produce the required Markdown "
            f"artifact for format '{ctx.input_kind}'."
        )
    preferred_markdown = ctx.task_dir / "paper.md"
    ctx.paper_md_path = (
        preferred_markdown
        if preferred_markdown in markdown_candidates
        else markdown_candidates[0]
    )
    source_candidates = sorted(
        path
        for path in ctx.task_dir.glob("paper.*")
        if path.is_file() and path != ctx.paper_md_path
    )
    ctx.paper_path = source_candidates[0] if source_candidates else ctx.paper_md_path


async def run_code_analyzer(
    paper_dir: str,
    logger,
    use_segmentation: bool = True,
    *,
    strict_plan_validation: bool = False,
) -> str:
    """
    Run code planning through a single authoritative planner.

    Segmentation may be used to prepare a compact deterministic context, but
    final plan generation is always performed by one planner agent. This keeps
    planning architecture consistent and avoids fan-out deadlocks.

    Args:
        paper_dir: Directory path containing the research paper and related resources
        logger: Logger instance for logging information
        use_segmentation: Whether to use document segmentation capabilities

    Returns:
        str: Comprehensive implementation plan generated by the planner
    """
    print(
        f"?? Code analysis mode: {'Segmented' if use_segmentation else 'Traditional'}"
    )
    print("   ?? Planner architecture: single authoritative planner")

    paper_file_path, paper_content = _load_paper_markdown_content(paper_dir, logger)
    logger.info(f"Planning source markdown: {paper_file_path}")

    segmented_context = None
    if use_segmentation:
        segmented_context = _load_document_segments_context(paper_dir)
        if segmented_context:
            logger.info(
                "Using segmented planner context derived from document_index.json"
            )
        else:
            logger.warning(
                "Segmented planning requested but no usable segments were found; falling back to full-document planning context"
            )
            use_segmentation = False

    prompts = get_adaptive_prompts(use_segmentation)
    code_planner_agent = Agent(
        name="CodePlannerAgent",
        instruction=_planner_instruction(
            prompts["code_planning"], use_segmentation=use_segmentation
        ),
        server_names=[],
    )

    base_max_tokens, _ = get_token_limits()
    max_iterations = 5 if use_segmentation else 2
    current_max_tokens = base_max_tokens
    current_temperature = 0.2 if use_segmentation else 0.3
    planning_mode = "segmented" if use_segmentation else "traditional"
    message = _build_planning_message(
        paper_dir=paper_dir,
        paper_content=paper_content,
        use_segmentation=use_segmentation,
        segmented_context=segmented_context,
    )

    max_retries = 3
    retry_count = 0
    best_invalid_result = ""
    best_invalid_score = -1.0
    best_invalid_validation: Dict[str, Any] | None = None
    final_planning_error: str | None = None
    request_timeout_s = _get_code_analyzer_timeout_s()
    logger.info(
        "Using single planner path "
        f"(segmentation={use_segmentation}, segmented_context={bool(segmented_context)})"
    )

    while retry_count < max_retries:
        attempt = retry_count + 1
        attempt_record: Dict[str, Any] = {
            "attempt": attempt,
            "max_retries": max_retries,
            "mode": planning_mode,
            "segmentation": use_segmentation,
            "segmented_context": bool(segmented_context),
            "max_iterations": max_iterations,
            "max_tokens": current_max_tokens,
            "temperature": current_temperature,
        }
        attempt_logged = False
        try:
            print(f"?? Attempting code analysis (attempt {attempt}/{max_retries})")
            logger.info(
                f"Code planning attempt {attempt}/{max_retries} started "
                f"(timeout={request_timeout_s}s, segmentation={use_segmentation}, "
                f"paper_content_loaded={bool(paper_content)})"
            )
            enhanced_params = RequestParams(
                maxTokens=current_max_tokens,
                temperature=current_temperature,
                max_iterations=max_iterations,
                llm_timeout_s=request_timeout_s,
                enforce_default_max_iterations=False,
                checkpoint_callback=build_planning_checkpoint_callback(
                    paper_dir,
                    attempt=attempt,
                    mode=planning_mode,
                ),
            )
            run_result = await _generate_plan_with_single_agent(
                code_planner_agent,
                message=message,
                request_params=enhanced_params,
                timeout_s=request_timeout_s,
                logger=logger,
            )
            result = (run_result.final_content or "").strip()
            attempt_record.update(
                {
                    "status": run_result.stop_reason,
                    "result_chars": len(result),
                    "tools_used": run_result.tools_used,
                    "usage": run_result.usage,
                    "runner_error": run_result.error,
                }
            )

            if not result:
                attempt_record["error"] = "Code planning agent returned empty output"
                append_planning_attempt(paper_dir, attempt_record)
                attempt_logged = True
                raise ValueError("Code planning agent returned empty output")

            normalized_result = result.strip()
            if normalized_result.lower().startswith("error calling llm:"):
                attempt_record["error"] = normalized_result
                append_planning_attempt(paper_dir, attempt_record)
                attempt_logged = True
                raise RuntimeError(normalized_result)
            if normalized_result.lower().startswith("error:"):
                attempt_record["error"] = normalized_result
                append_planning_attempt(paper_dir, attempt_record)
                attempt_logged = True
                raise RuntimeError(normalized_result)
            if run_result.stop_reason == "max_iterations":
                attempt_record["error"] = (
                    f"planner reached max_iterations={max_iterations}"
                )
                append_planning_attempt(paper_dir, attempt_record)
                attempt_logged = True
                raise RuntimeError(attempt_record["error"])

            print(f"?? Code analysis result:\n{result}")

            completeness_score = _assess_output_completeness(result)
            plan_validation = validate_plan_text(result)
            print(f"?? Output completeness score: {completeness_score:.2f}/1.0")
            attempt_record.update(
                {
                    "completeness_score": completeness_score,
                    "plan_validation": plan_validation,
                }
            )

            if completeness_score >= 0.8 and plan_validation.get("valid", False):
                print(
                    f"??Code analysis completed successfully (length: {len(result)} chars)"
                )
                attempt_record["status"] = "success"
                append_planning_attempt(paper_dir, attempt_record)
                write_planning_meta(
                    paper_dir,
                    {
                        "status": "success",
                        "source": "generated",
                        "mode": planning_mode,
                        "attempts": attempt,
                        "stop_reason": run_result.stop_reason,
                        "completeness_score": completeness_score,
                        "plan_validation": plan_validation,
                        "tools_used": run_result.tools_used,
                        "usage": run_result.usage,
                        "plan_chars": len(result),
                    },
                )
                clear_planning_checkpoint(paper_dir)
                return result

            if _is_deferred_planning_output(result):
                logger.warning(
                    "Code planner deferred to unavailable tools; using provided segmented context for fallback plan"
                )
                best_invalid_result = (
                    segmented_context or paper_content[:6000] or result
                ).strip()
                best_invalid_score = max(best_invalid_score, completeness_score)
                best_invalid_validation = plan_validation
                retry_count = max_retries
                break

            if len(result) > 200 and completeness_score > best_invalid_score:
                best_invalid_result = result
                best_invalid_score = completeness_score
                best_invalid_validation = plan_validation

            attempt_record["status"] = "incomplete"
            append_planning_attempt(paper_dir, attempt_record)
            attempt_logged = True
            print(
                f"??? Output appears truncated (score: {completeness_score:.2f}), retrying with enhanced parameters..."
            )
            missing = plan_validation.get("missing_sections") or []
            if missing:
                logger.warning(f"Code planning missing required sections: {missing}")
            new_max_tokens, new_temperature = _adjust_params_for_retry(
                enhanced_params, retry_count
            )
            current_max_tokens = new_max_tokens
            current_temperature = new_temperature
            retry_count += 1

        except asyncio.TimeoutError:
            timeout_msg = (
                f"Code planning attempt {attempt}/{max_retries} timed out "
                f"after {request_timeout_s}s while waiting for the LLM response"
            )
            logger.error(timeout_msg)
            print(f"Timeout: {timeout_msg}")
            if not attempt_logged:
                attempt_record.update({"status": "timeout", "error": timeout_msg})
                append_planning_attempt(paper_dir, attempt_record)
            retry_count += 1
            if retry_count >= max_retries:
                final_planning_error = timeout_msg
                break
        except Exception as e:
            logger.error(
                f"Code planning attempt {attempt}/{max_retries} failed: {type(e).__name__}: {e}"
            )
            print(f"??Error in code analysis attempt {attempt}: {e}")
            if not attempt_logged:
                attempt_record.update(
                    {
                        "status": "error",
                        "error": f"{type(e).__name__}: {e}",
                    }
                )
                append_planning_attempt(paper_dir, attempt_record)
            retry_count += 1
            if retry_count >= max_retries:
                final_planning_error = f"{type(e).__name__}: {e}"
                break

    if not strict_plan_validation:
        fallback_source = best_invalid_result
        if len(fallback_source.strip()) < 500:
            fallback_source = (
                segmented_context or paper_content[:6000] or fallback_source
            ).strip()
        if fallback_source:
            coerced_plan = coerce_text_to_minimal_plan(
                fallback_source,
                paper_dir=paper_dir,
            )
            coerced_validation = validate_plan_text(coerced_plan)
            if coerced_validation.get("valid", False):
                logger.warning(
                    "Code planning used the legacy minimal-plan compatibility "
                    "fallback after %d invalid attempts",
                    max_retries,
                )
                write_planning_meta(
                    paper_dir,
                    {
                        "status": "success",
                        "source": "coerced_from_freeform",
                        "mode": planning_mode,
                        "attempts": max_retries,
                        "completeness_score": best_invalid_score,
                        "plan_validation": coerced_validation,
                        "original_plan_validation": best_invalid_validation,
                        "final_error": final_planning_error,
                        "plan_chars": len(coerced_plan),
                    },
                )
                clear_planning_checkpoint(paper_dir)
                return coerced_plan

    print(f"??? Planning failed validation after {max_retries} attempts")
    write_planning_meta(
        paper_dir,
        {
            "status": "error",
            "source": "generated",
            "mode": planning_mode,
            "attempts": max_retries,
            "error": final_planning_error or "exhausted retries without usable plan",
            "best_invalid_score": best_invalid_score,
            "best_invalid_validation": best_invalid_validation,
        },
    )
    raise RuntimeError(
        final_planning_error
        or f"Code planning exhausted {max_retries} attempts without producing a usable plan"
    )


async def github_repo_download(search_result: str, paper_dir: str, logger) -> str:
    """
    Download GitHub repositories based on search results.

    Args:
        search_result: Result from GitHub repository search
        paper_dir: Directory where the paper and its code will be stored
        logger: Logger instance for logging information

    Returns:
        str: Download result
    """
    github_download_agent = Agent(
        name="GithubDownloadAgent",
        instruction="Download github repo to the directory {paper_dir}/code_base".format(
            paper_dir=paper_dir
        ),
        server_names=["filesystem", "github-downloader"],
    )

    async with github_download_agent:
        print("GitHub downloader: Downloading repositories...")
        downloader = await attach_workflow_llm(
            github_download_agent,
            phase="planning",
        )

        # Set higher token output for GitHub download
        github_params = RequestParams(
            maxTokens=4096,  # Using camelCase
            temperature=0.1,
        )

        return await downloader.generate_str(
            message=search_result, request_params=github_params
        )


async def paper_reference_analyzer(paper_dir: str, logger) -> str:
    """
    Run the paper reference analysis and GitHub repository workflow.

    Args:
        analysis_result: Result from the paper analyzer
        logger: Logger instance for logging information

    Returns:
        str: Reference analysis result
    """
    reference_analysis_agent = Agent(
        name="ReferenceAnalysisAgent",
        instruction=PAPER_REFERENCE_ANALYZER_PROMPT,
        server_names=["filesystem", "fetch"],
    )
    message = f"""Analyze the research paper in directory: {paper_dir}

Please locate and analyze the markdown (.md) file containing the research paper. **Focus specifically on the References/Bibliography section** to identify and analyze the 5 most relevant references that have GitHub repositories.

Goal: Find the most valuable GitHub repositories from the paper's reference list for code implementation reference."""

    async with reference_analysis_agent:
        print("Reference analyzer: Connected to server, analyzing references...")
        analyzer = await attach_workflow_llm(
            reference_analysis_agent,
            phase="planning",
        )

        # Filter tools to only essential ones for reference analysis
        reference_params = RequestParams(
            maxTokens=4096,
            temperature=0.2,
            tool_filter={
                "filesystem": {"read_text_file", "list_directory"},
                "fetch": {"fetch"},
            },
        )

        reference_result = await analyzer.generate_str(
            message=message, request_params=reference_params
        )
        return reference_result


async def synthesize_workspace_infrastructure_agent(
    ctx: WorkflowContext, logger
) -> Dict[str, str]:
    """
    Synthesize the per-task workspace by reading the converted markdown into ``ctx``.

    All directory allocation and path resolution is owned by
    :func:`workflows.environment.prepare_workflow_environment`; this function
    only loads the markdown body (Phase 2 wrote it to ``ctx.task_dir``) and
    fills ``ctx.paper_md_path`` / ``ctx.standardized_text``. The legacy
    ``dir_info`` dict is then derived from ``ctx`` for downstream phases.
    """
    md_path = FileProcessor.find_markdown_file(str(ctx.task_dir))
    if not md_path:
        raise ValueError(f"No markdown file found in task directory: {ctx.task_dir}")

    content = await FileProcessor.read_file_content(md_path)
    structured_content = FileProcessor.parse_markdown_sections(content)
    standardized_text = FileProcessor.standardize_output(structured_content)

    ctx.paper_md_path = Path(md_path)
    ctx.standardized_text = standardized_text
    if ctx.paper_path is None:
        ctx.paper_path = ctx.paper_md_path

    print("🏗️ Intelligent workspace infrastructure synthesized:")
    print(f"   Workspace root : {ctx.workspace_root}")
    print(f"   Task directory : {ctx.task_dir}")
    print(f"   Markdown source: {ctx.paper_md_path}")

    return ctx.to_dir_info()


async def orchestrate_reference_intelligence_agent(
    dir_info: Dict[str, str], logger, progress_callback: Optional[Callable] = None
) -> str:
    """
    Orchestrate intelligent reference analysis with automated research discovery.

    This agent autonomously processes research references and discovers
    related work using advanced AI-powered analysis algorithms.

    Args:
        dir_info: Workspace infrastructure metadata
        logger: Logger instance for intelligence tracking
        progress_callback: Progress callback function for monitoring

    Returns:
        str: Comprehensive reference intelligence analysis result
    """
    if progress_callback:
        progress_callback(50, "🧠 Orchestrating reference intelligence discovery...")

    reference_path = dir_info["reference_path"]

    # Check if reference analysis already exists
    if os.path.exists(reference_path):
        print(f"Found existing reference analysis at {reference_path}")
        with open(reference_path, "r", encoding="utf-8") as f:
            return f.read()

    # Execute reference analysis
    reference_result = await paper_reference_analyzer(dir_info["paper_dir"], logger)

    # Save reference analysis result
    with open(reference_path, "w", encoding="utf-8") as f:
        f.write(reference_result)
    print(f"Reference analysis saved to {reference_path}")

    return reference_result
















# Backward compatibility alias (deprecated)

import sys as _sys
for _mname, _mod in list(_sys.modules.items()):
    if _mname == __name__ or _mname.startswith(__name__ + "_part"):
        for _k, _v in list(globals().items()):
            if _k not in _mod.__dict__:
                _mod.__dict__[_k] = _v
