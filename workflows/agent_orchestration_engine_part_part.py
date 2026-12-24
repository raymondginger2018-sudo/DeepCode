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


from .agent_orchestration_engine import (
    acquire_input_artifact,
    synthesize_workspace_infrastructure_agent,
    orchestrate_reference_intelligence_agent,
)
from .agent_orchestration_engine_part import (
    orchestrate_document_preprocessing_agent,
    orchestrate_code_planning_agent,
    automate_repository_acquisition_agent,
    orchestrate_codebase_intelligence_agent,
    synthesize_code_implementation_agent,
    run_chat_planning_agent,
)

import asyncio
import json
import os
import re
import textwrap
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from core.compat import Agent, RequestParams
from core.agent_runtime.runner import AgentRunResult
from core.llm_runtime import attach_workflow_llm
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


async def execute_multi_agent_research_pipeline(
    input_source: str,
    logger,
    progress_callback: Optional[Callable] = None,
    enable_indexing: bool = True,
    task_id: Optional[str] = None,
    plan_review_callback: Optional[PlanReviewCallback] = None,
    workflow_root: Path | str | None = None,
    strict_outcomes: bool = False,
) -> Dict[str, Any]:
    """
    Execute the complete intelligent multi-agent research orchestration pipeline.

    This is the main AI orchestration engine that coordinates autonomous research workflow agents:
    - Local workspace automation for seamless environment management
    - Intelligent research analysis with automated content processing
    - AI-driven code architecture synthesis and design automation
    - Reference intelligence discovery with automated knowledge extraction (optional)
    - Codebase intelligence orchestration with automated relationship analysis (optional)
    - Intelligent code implementation synthesis with AI-powered development

    Args:
        input_source: Research input source (file path, URL, or preprocessed analysis)
        logger: Logger instance for comprehensive workflow intelligence tracking
        progress_callback: Progress callback function for real-time monitoring
        enable_indexing: Whether to enable advanced intelligence analysis (default: True)

    Returns:
        str: The comprehensive pipeline execution result with status and outcomes
    """
    # Track the final status so the finally block can persist it back to the
    # session store regardless of which branch (return / except / cancel) we
    # take. Also remember the resolved task_id, since `ctx` may not exist if
    # prepare_workflow_environment raises before assignment.
    _resolved_task_id: Optional[str] = task_id
    _final_status: str = "running"

    try:
        # Phase 0+1: Unified workspace + input housekeeping (no LLM)
        print("🚀 Initializing intelligent multi-agent research orchestration system")
        if enable_indexing:
            print("🧠 Advanced intelligence analysis enabled - comprehensive workflow")
        else:
            print("⚡ Optimized mode - advanced intelligence analysis disabled")

        ctx = await prepare_workflow_environment(
            raw_input=input_source,
            enable_indexing=enable_indexing,
            task_kind="paper2code",
            task_id=task_id,
            progress_cb=progress_callback,
            logger=logger,
            workspace_root=workflow_root,
        )

        # Bind the resolved task_id into the async context so every loguru
        # call below routes to <task_dir>/logs/system.jsonl. Safe even when
        # an outer caller (UI WorkflowService) has already bound: ContextVar
        # tokens stack and we restore on exit.
        from core.observability import bind_task as _bind_task
        from core.observability import pop_task as _pop_task

        _task_token = _bind_task(ctx.task_id)
        _resolved_task_id = ctx.task_id

        print(f"📁 Workspace : {ctx.workspace_root}")
        print(f"📂 Task dir  : {ctx.task_dir}")
        print(f"🔖 Task ID   : {ctx.task_id}")

        # Phase 2: Input Acquisition (25%)
        if progress_callback:
            progress_callback(25, "📥 Acquiring input artifact...")
        print("📊 Progress: 25% - Input Acquisition")

        if ctx.skip_research_analysis:
            print(f"✅ Resume mode: reusing existing task directory {ctx.task_dir}")
        else:
            await acquire_input_artifact(ctx, logger)

        # Phase 3: Workspace Infrastructure Synthesis (40%)
        if progress_callback:
            progress_callback(
                40, "🏗️ Synthesizing intelligent workspace infrastructure..."
            )
        print("📊 Progress: 40% - Workspace Setup")

        dir_info = await synthesize_workspace_infrastructure_agent(ctx, logger)

        # Phase 4: Document Segmentation and Preprocessing (50%)
        if progress_callback:
            progress_callback(50, "📄 Processing and segmenting document content...")
        print("📊 Progress: 50% - Document Preprocessing")

        segmentation_result = await orchestrate_document_preprocessing_agent(
            dir_info, logger
        )

        # Handle segmentation result. Each known status has its own message;
        # the catch-all fallback now reports the actual status + every key in
        # the result dict so future surprises don't silently log "Unknown".
        seg_status = segmentation_result.get("status", "missing")
        if seg_status == "success":
            print("✅ Document preprocessing completed successfully!")
            print(
                f"   📊 Using segmentation: {dir_info.get('use_segmentation', False)}"
            )
            if dir_info.get("segments_ready", False):
                print(
                    f"   📁 Segments directory: {segmentation_result.get('segments_dir', 'N/A')}"
                )
        elif seg_status == "traditional":
            print("📖 Document preprocessing: using traditional full-document workflow")
            print(f"   Reason: {segmentation_result.get('reason', 'n/a')}")
            print(
                f"   Document size: {segmentation_result.get('document_size', 0)} chars"
            )
        elif seg_status == "skipped":
            print(
                f"ℹ️ Document preprocessing skipped — {segmentation_result.get('reason', 'n/a')}"
            )
        elif seg_status == "fallback_to_traditional":
            print(
                "⚠️ Document segmentation failed, falling back to traditional processing"
            )
            print(
                f"   Original error: {segmentation_result.get('original_error', 'n/a')}"
            )
            print(
                f"   Fallback reason: {segmentation_result.get('fallback_reason', 'n/a')}"
            )
        elif seg_status == "error":
            print(
                f"⚠️ Document preprocessing failed: {segmentation_result.get('error_message', 'no error_message provided')}"
            )
        else:
            # Unknown status — dump the entire result so we can diagnose later.
            print(
                f"⚠️ Document preprocessing returned unrecognised status='{seg_status}'."
            )
            print(f"   Full result: {segmentation_result}")

        # Phase 5: Code Planning Orchestration (65%)
        if progress_callback:
            progress_callback(
                65, "📋 Generating implementation plan and code structure..."
            )
        print("📊 Progress: 65% - Code Planning")

        await orchestrate_code_planning_agent(
            dir_info,
            logger,
            progress_callback,
            strict_plan_validation=strict_outcomes,
        )
        if not os.path.exists(dir_info["initial_plan_path"]):
            raise RuntimeError(
                "Code planning did not produce initial_plan.txt; aborting the pipeline before any subsequent phase"
            )

        if plan_review_callback:
            if progress_callback:
                progress_callback(66, "Reviewing implementation plan...")
            print("Progress: 66% - Plan Review")
            review_result = await run_plan_review_gate(
                initial_plan_path=dir_info["initial_plan_path"],
                paper_dir=dir_info["paper_dir"],
                callback=plan_review_callback,
                logger=logger,
            )
            print(f"Plan review completed: {review_result.get('status')}")

        # Phase 6: Reference Intelligence (only when indexing is enabled) (70%)
        if progress_callback:
            progress_callback(70, "🔍 Analyzing references and related work...")
        print("📊 Progress: 70% - Reference Analysis")

        if enable_indexing:
            reference_result = await orchestrate_reference_intelligence_agent(
                dir_info, logger, progress_callback
            )
        else:
            print("🔶 Skipping reference intelligence analysis (fast mode enabled)")
            # Create empty reference analysis result to maintain file structure consistency
            reference_result = "Reference intelligence analysis skipped - fast mode enabled for optimized processing"
            with open(dir_info["reference_path"], "w", encoding="utf-8") as f:
                f.write(reference_result)

        # Phase 7: Repository Acquisition Automation (optional) (75%)
        if progress_callback:
            progress_callback(75, "📦 Acquiring related repositories and codebases...")
        print("📊 Progress: 75% - Repository Acquisition")

        if enable_indexing:
            await automate_repository_acquisition_agent(
                reference_result, dir_info, logger, progress_callback
            )
        else:
            print("🔶 Skipping automated repository acquisition (fast mode enabled)")
            # Create empty download result file to maintain file structure consistency
            with open(dir_info["download_path"], "w", encoding="utf-8") as f:
                f.write(
                    "Automated repository acquisition skipped - fast mode enabled for optimized processing"
                )

        # Phase 8: Codebase Intelligence Orchestration (optional) (80%)
        if progress_callback:
            progress_callback(80, "🧠 Analyzing codebase intelligence and indexing...")
        print("📊 Progress: 80% - Codebase Intelligence")

        # Diagnostic stop-probe: lets developers halt the pipeline right at the
        # phase 8 entry to inspect intermediate state. Inactive unless the
        # environment variable is explicitly set to "8". Safe to leave in place.
        if os.getenv("DEEPCODE_STOP_AT_PHASE") == "8":
            print("🛑 [STOP_AT_PHASE_8] halt requested via DEEPCODE_STOP_AT_PHASE")
            raise RuntimeError(
                "[STOP_AT_PHASE_8] Pipeline halted at phase 8 entry as requested "
                "(DEEPCODE_STOP_AT_PHASE=8). Phase 1-7 outputs are preserved in the task dir."
            )

        if enable_indexing:
            index_result = await orchestrate_codebase_intelligence_agent(
                dir_info, logger, progress_callback
            )
        else:
            print("🔶 Skipping codebase intelligence orchestration (fast mode enabled)")
            # Create a skipped indexing result
            index_result = {
                "status": "skipped",
                "reason": "fast_mode_enabled",
                "message": "Codebase intelligence orchestration skipped for optimized processing",
            }
            with open(dir_info["index_report_path"], "w", encoding="utf-8") as f:
                f.write(str(index_result))

        # Phase 9: Code Implementation Synthesis (85%)
        if progress_callback:
            progress_callback(
                85, "💻 Implementing code based on analysis and planning..."
            )
        print("📊 Progress: 85% - Code Implementation")

        implementation_result = await synthesize_code_implementation_agent(
            dir_info,
            logger,
            progress_callback,
            enable_indexing,
            require_verification=strict_outcomes,
        )

        # Phase 10: Finalization (100%)
        if progress_callback:
            progress_callback(100, "🎉 Finalizing results and generating summary...")
        print("📊 Progress: 100% - Finalization")

        # Final Status Report
        if enable_indexing:
            pipeline_summary = (
                f"Multi-agent research pipeline completed for {dir_info['paper_dir']}"
            )
        else:
            pipeline_summary = f"Multi-agent research pipeline completed (fast mode) for {dir_info['paper_dir']}"

        # Add indexing status to summary
        if not enable_indexing:
            pipeline_summary += (
                "\n⚡ Fast mode: GitHub download and codebase indexing skipped"
            )
        elif index_result["status"] == "skipped":
            pipeline_summary += f"\n🔶 Codebase indexing: {index_result['message']}"
        elif index_result["status"] == "error":
            pipeline_summary += (
                f"\n❌ Codebase indexing failed: {index_result['message']}"
            )
        elif index_result["status"] == "success":
            pipeline_summary += "\n✅ Codebase indexing completed successfully"

        # Add implementation status to summary — distinguish "all done" from
        # "stopped early but partial output exists".
        impl_status = implementation_result["status"]
        impl_inner = implementation_result.get("inner_status", impl_status)
        implementation_metadata = {
            "status": impl_status,
            "inner_status": impl_inner,
            "generation_status": implementation_result.get("generation_status"),
            "abort_reason": implementation_result.get("abort_reason"),
            "files_completed": implementation_result.get("files_completed", 0),
            "total_files": implementation_result.get("total_files", 0),
            "unimplemented_files": implementation_result.get("unimplemented_files", [])
            or [],
            "code_directory": implementation_result.get("code_directory"),
            "verification": implementation_result.get("verification", []),
        }
        if impl_inner == "completed":
            pipeline_summary += "\n🎉 Code implementation completed successfully!"
            pipeline_summary += (
                f"\n📁 Code generated in: {implementation_result['code_directory']}"
            )
            pipeline_status = "completed"
        elif impl_status == "incomplete":
            files_done = implementation_result.get("files_completed", 0)
            unimpl = implementation_result.get("unimplemented_files", []) or []
            pipeline_summary += (
                f"\n⚠️ Code implementation finished EARLY — wrote {files_done} files, "
                f"{len(unimpl)} unimplemented (status={impl_inner}, "
                f"reason={implementation_result.get('abort_reason', 'unknown')})"
            )
            pipeline_summary += (
                f"\n📁 Partial code in: {implementation_result['code_directory']}"
            )
            pipeline_status = "incomplete"
        elif impl_status == "warning":
            pipeline_summary += f"\n⚠️ Code implementation: {implementation_result.get('message', 'see logs')}"
            pipeline_status = (
                "incomplete" if strict_outcomes else "completed_with_warnings"
            )
        else:
            pipeline_summary += f"\n❌ Code implementation failed: {implementation_result.get('message', 'see logs')}"
            pipeline_status = "error"
        _final_status = pipeline_status
        return {
            "status": pipeline_status,
            "summary": pipeline_summary,
            "implementation": implementation_metadata,
            "paper_dir": dir_info["paper_dir"],
        }

    except PlanReviewCancelled:
        _final_status = "cancelled"
        raise
    except Exception as e:
        _final_status = "error"
        error_msg = f"Error in execute_multi_agent_research_pipeline: {e}"
        print(f"❌ {error_msg}")
        print(f"   Error type: {type(e).__name__}")
        print(f"   Error details: {str(e)}")

        # Display error in UI if progress callback available
        if progress_callback:
            progress_callback(0, "Pipeline failed", error_msg)

        # Ensure all resources are cleaned up on error
        import gc

        gc.collect()
        raise e
    finally:
        # Persist final task status into the session store so the on-disk
        # tasks.jsonl reflects reality (CLI/Backend share this codepath, so
        # both surfaces benefit). Best-effort — never let it mask the real
        # error.
        if _resolved_task_id and _final_status != "running":
            try:
                from core.observability import current_session_id as _cur_sid
                from core.sessions import get_default_store as _get_session_store

                _sid = _cur_sid()
                if _sid:
                    _metadata = None
                    if "implementation_metadata" in locals():
                        _metadata = {"implementation": implementation_metadata}
                    _get_session_store().update_task_status(
                        _sid, _resolved_task_id, _final_status, metadata=_metadata
                    )
            except Exception:
                pass

        # Always release the task contextvar so subsequent runs in the same
        # process (CLI loop, background job pool) start with a clean slate.
        # The token may not exist if prepare_workflow_environment failed.
        try:
            _pop_task(_task_token)  # type: ignore[name-defined]
        except (NameError, ValueError):
            pass


async def paper_code_preparation(
    input_source: str, logger, progress_callback: Optional[Callable] = None
) -> str:
    """
    Deprecated: Use execute_multi_agent_research_pipeline instead.

    Args:
        input_source: Input source
        logger: Logger instance
        progress_callback: Progress callback function

    Returns:
        str: Pipeline result
    """
    print(
        "paper_code_preparation is deprecated. Use execute_multi_agent_research_pipeline instead."
    )
    return await execute_multi_agent_research_pipeline(
        input_source, logger, progress_callback
    )


async def execute_chat_based_planning_pipeline(
    user_input: str,
    logger,
    progress_callback: Optional[Callable] = None,
    enable_indexing: bool = True,
    task_id: Optional[str] = None,
    plan_review_callback: Optional[PlanReviewCallback] = None,
    workflow_root: Path | str | None = None,
    return_details: bool = False,
    strict_outcomes: bool = False,
) -> str | Dict[str, Any]:
    """
    Execute the chat-based planning and implementation pipeline.

    This pipeline is designed for users who provide coding requirements directly through chat,
    bypassing the traditional paper analysis phases (Phase 0-7) and jumping directly to
    planning and code implementation.

    Pipeline Flow:
    - Chat Planning: Transform user input into implementation plan
    - Workspace Setup: Create necessary directory structure
    - Code Implementation: Generate code based on the plan

    Args:
        user_input: User's coding requirements and description
        logger: Logger instance for comprehensive workflow tracking
        progress_callback: Progress callback function for real-time monitoring
        enable_indexing: Whether to enable code reference indexing for enhanced implementation

    Returns:
        str: The pipeline execution result with status and outcomes
    """
    try:
        print("🚀 Initializing chat-based planning and implementation pipeline")
        print("💬 Chat mode: Direct user requirements to code implementation")

        # Phase 0: Workspace Setup
        if progress_callback:
            progress_callback(5, "🔄 Setting up workspace for file processing...")

        # Setup local workspace directory
        workspace_path = (
            Path(workflow_root).expanduser().resolve()
            if workflow_root is not None
            else (Path.cwd() / "deepcode_lab").resolve()
        )
        workspace_path.mkdir(parents=True, exist_ok=True)
        workspace_dir = str(workspace_path)

        print("📁 Working environment: local")
        print(f"📂 Workspace directory: {workspace_dir}")
        print("✅ Workspace status: ready")

        # Phase 1: Chat-Based Planning
        if progress_callback:
            progress_callback(
                30,
                "💬 Generating comprehensive implementation plan from user requirements...",
            )

        print("🧠 Running chat-based planning agent...")
        planning_result = await run_chat_planning_agent(user_input, logger)

        # Phase 2: Workspace Infrastructure Synthesis
        if progress_callback:
            progress_callback(
                50, "🏗️ Synthesizing intelligent workspace infrastructure..."
            )

        # Create workspace directory structure for chat mode using the same
        # ``tasks/<prefix>_<uuid>/`` naming as paper2code, but with the
        # ``chat_`` prefix so the directory's modality is obvious at a glance.
        import time
        import uuid as _uuid

        from workflows.workflow_context import TASKS_DIRNAME, TASK_KIND_PREFIX

        timestamp = str(int(time.time()))
        chat_id = task_id or _uuid.uuid4().hex[:8]
        prefix = TASK_KIND_PREFIX["chat2code"]  # "chat"
        task_dirname = f"{prefix}_{chat_id}"

        chat_paper_dir = os.path.join(workspace_dir, TASKS_DIRNAME, task_dirname)
        os.makedirs(chat_paper_dir, exist_ok=True)

        # Use the same ``paper.md`` filename the paper2code flow standardised
        # on, so downstream dir_info / Phase 4-10 code can stay unaware of
        # which modality produced the markdown.
        markdown_content = f"""# User Coding Requirements

## Project Description
This is a coding project generated from user requirements via chat interface.

## User Requirements
{user_input}

## Generated Implementation Plan
The following implementation plan was generated by the AI chat planning agent:

```yaml
{planning_result}
```

## Project Metadata
- **Input Type**: Chat Input
- **Generation Method**: AI Chat Planning Agent
- **Timestamp**: {timestamp}
- **Task ID**: {chat_id}
"""

        markdown_file_path = os.path.join(chat_paper_dir, "paper.md")
        with open(markdown_file_path, "w", encoding="utf-8") as f:
            f.write(markdown_content)

        print(f"💾 Created chat project workspace: {chat_paper_dir}")
        print(f"📄 Saved requirements to: {markdown_file_path}")

        # Build a synthetic WorkflowContext so the chat pipeline can reuse
        # the same Phase 3 path-derivation logic the file pipeline uses.
        chat_ctx = WorkflowContext(
            task_id=chat_id,
            input_source=markdown_file_path,
            input_kind="md",
            workspace_root=Path(workspace_dir).resolve(),
            task_dir=Path(chat_paper_dir).resolve(),
            enable_indexing=enable_indexing,
            task_kind="chat2code",
            paper_path=Path(markdown_file_path),
            paper_md_path=Path(markdown_file_path),
        )
        dir_info = await synthesize_workspace_infrastructure_agent(chat_ctx, logger)

        # Phase 3: Save Planning Result
        if progress_callback:
            progress_callback(70, "📝 Saving implementation plan...")

        # Save the planning result to the initial_plan.txt file (same location as Phase 4 in original pipeline)
        initial_plan_path = dir_info["initial_plan_path"]
        with open(initial_plan_path, "w", encoding="utf-8") as f:
            f.write(planning_result)
        print(f"💾 Implementation plan saved to {initial_plan_path}")

        if plan_review_callback:
            if progress_callback:
                progress_callback(75, "Reviewing implementation plan...")
            print("Progress: 75% - Plan Review")
            review_result = await run_plan_review_gate(
                initial_plan_path=initial_plan_path,
                paper_dir=dir_info["paper_dir"],
                callback=plan_review_callback,
                logger=logger,
            )
            print(f"Plan review completed: {review_result.get('status')}")

        # Phase 4: Code Implementation Synthesis (same as Phase 8 in original pipeline)
        if progress_callback:
            progress_callback(85, "🔬 Synthesizing intelligent code implementation...")

        implementation_result = await synthesize_code_implementation_agent(
            dir_info,
            logger,
            progress_callback,
            enable_indexing,
            require_verification=strict_outcomes,
        )

        # Final Status Report
        pipeline_summary = f"Chat-based planning and implementation pipeline completed for {dir_info['paper_dir']}"

        # Add implementation status to summary — distinguish full completion
        # from an early termination (loop_detector abort, max_iterations, etc.).
        impl_status = implementation_result["status"]
        impl_inner = implementation_result.get("inner_status", impl_status)
        if impl_inner == "completed":
            pipeline_summary += "\n🎉 Code implementation completed successfully!"
            pipeline_summary += (
                f"\n📁 Code generated in: {implementation_result['code_directory']}"
            )
            pipeline_summary += (
                "\n💬 Generated from user requirements via chat interface"
            )
            pipeline_status = "completed"
        elif impl_status == "incomplete":
            files_done = implementation_result.get("files_completed", 0)
            unimpl = implementation_result.get("unimplemented_files", []) or []
            pipeline_summary += (
                f"\n⚠️ Code implementation finished EARLY — wrote {files_done} files, "
                f"{len(unimpl)} unimplemented (status={impl_inner}, "
                f"reason={implementation_result.get('abort_reason', 'unknown')})"
            )
            pipeline_summary += (
                f"\n📁 Partial code in: {implementation_result['code_directory']}"
            )
            pipeline_status = "incomplete"
        elif impl_status == "warning":
            pipeline_summary += f"\n⚠️ Code implementation: {implementation_result.get('message', 'see logs')}"
            pipeline_status = "incomplete"
        else:
            pipeline_summary += f"\n❌ Code implementation failed: {implementation_result.get('message', 'see logs')}"
            pipeline_status = "error"
        if return_details:
            return {
                "status": pipeline_status,
                "summary": pipeline_summary,
                "implementation": {
                    "status": impl_status,
                    "inner_status": impl_inner,
                    "generation_status": implementation_result.get("generation_status"),
                    "abort_reason": implementation_result.get("abort_reason"),
                    "files_completed": implementation_result.get("files_completed", 0),
                    "total_files": implementation_result.get("total_files", 0),
                    "unimplemented_files": implementation_result.get(
                        "unimplemented_files", []
                    )
                    or [],
                    "verification": implementation_result.get("verification", []),
                    "code_directory": implementation_result.get("code_directory"),
                },
                "paper_dir": dir_info["paper_dir"],
                "code_directory": implementation_result.get("code_directory"),
            }
        return pipeline_summary

    except PlanReviewCancelled:
        raise
    except Exception as e:
        print(f"Error in execute_chat_based_planning_pipeline: {e}")
        raise e
