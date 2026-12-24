try:
    from .agent_orchestration_engine import (
        get_chat_planning_server_names,
        github_repo_download,
        run_code_analyzer,
    )
except ImportError:
    from agent_orchestration_engine import (
        get_chat_planning_server_names,
        github_repo_download,
        run_code_analyzer,
    )

try:
    from .agent_orchestration_engine_part_part import execute_multi_agent_research_pipeline, paper_code_preparation, execute_chat_based_planning_pipeline
except ImportError:
    from agent_orchestration_engine_part_part import execute_multi_agent_research_pipeline, paper_code_preparation, execute_chat_based_planning_pipeline  # type: ignore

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


async def orchestrate_document_preprocessing_agent(
    dir_info: Dict[str, str], logger
) -> Dict[str, Any]:
    """
    Orchestrate adaptive document preprocessing with intelligent segmentation control.

    This agent autonomously determines whether to use document segmentation based on
    configuration settings and document size, then applies the appropriate processing strategy.

    Args:
        dir_info: Workspace infrastructure metadata
        logger: Logger instance for preprocessing tracking

    Returns:
        dict: Document preprocessing result with segmentation metadata
    """

    try:
        print("🔍 Starting adaptive document preprocessing...")
        print(f"   Paper directory: {dir_info['paper_dir']}")

        # Step 1: Check if any markdown files exist
        md_files = []
        try:
            md_files = [
                f for f in os.listdir(dir_info["paper_dir"]) if f.endswith(".md")
            ]
        except Exception as e:
            print(f"⚠️ Error reading paper directory: {e}")

        if not md_files:
            print("ℹ️ No markdown files found - skipping document preprocessing")
            dir_info["segments_ready"] = False
            dir_info["use_segmentation"] = False
            return {
                "status": "skipped",
                "reason": "no_markdown_files",
                "paper_dir": dir_info["paper_dir"],
                "segments_ready": False,
                "use_segmentation": False,
            }

        # Step 2: Read document content to determine size
        md_path = os.path.join(dir_info["paper_dir"], md_files[0])
        try:
            # Check if file is actually a PDF by reading the first few bytes
            with open(md_path, "rb") as f:
                header = f.read(8)
                if header.startswith(b"%PDF"):
                    # If we find a PDF file where we expected markdown, try to convert it
                    print(f"⚠️ Found PDF file instead of markdown: {md_path}")
                    print("🔄 Attempting to convert PDF to markdown...")

                    # Try to convert the PDF to markdown
                    try:
                        from tools.pdf_downloader import SimplePdfConverter

                        converter = SimplePdfConverter()
                        conversion_result = converter.convert_pdf_to_markdown(md_path)

                        if conversion_result["success"]:
                            print(
                                f"✅ PDF converted to markdown: {conversion_result['output_file']}"
                            )
                            # Use the converted markdown file instead
                            md_path = conversion_result["output_file"]
                        else:
                            raise IOError(
                                f"PDF conversion failed: {conversion_result['error']}"
                            )
                    except Exception as conv_error:
                        raise IOError(
                            f"File {md_path} is a PDF file, not a text file. PDF conversion failed: {str(conv_error)}"
                        )

            with open(md_path, "r", encoding="utf-8") as f:
                document_content = f.read()
        except Exception as e:
            print(f"⚠️ Error reading document content: {e}")
            dir_info["segments_ready"] = False
            dir_info["use_segmentation"] = False
            return {
                "status": "error",
                "error_message": f"Failed to read document: {str(e)}",
                "paper_dir": dir_info["paper_dir"],
                "segments_ready": False,
                "use_segmentation": False,
            }

        # Step 3: Determine if segmentation should be used
        should_segment, reason = should_use_document_segmentation(document_content)

        print(f"📊 Segmentation decision: {should_segment}")
        print(f"   Reason: {reason}")

        # Store decision in dir_info for downstream agents
        dir_info["use_segmentation"] = should_segment

        if should_segment:
            print("🔧 Using intelligent document segmentation workflow...")

            # Prepare document segments using the segmentation agent
            segmentation_result = await prepare_document_segments(
                paper_dir=dir_info["paper_dir"], logger=logger
            )

            if segmentation_result["status"] == "success":
                print("✅ Document segmentation completed successfully!")
                print(f"   Segments directory: {segmentation_result['segments_dir']}")
                print("   🧠 Intelligent segments ready for planning agents")

                # Add segment information to dir_info for downstream agents
                dir_info["segments_dir"] = segmentation_result["segments_dir"]
                dir_info["segments_ready"] = True

                return segmentation_result

            else:
                print(
                    f"⚠️ Document segmentation failed: {segmentation_result.get('error_message', 'Unknown error')}"
                )
                print("   Falling back to traditional full-document processing...")
                dir_info["segments_ready"] = False
                dir_info["use_segmentation"] = False

                return {
                    "status": "fallback_to_traditional",
                    "original_error": segmentation_result.get(
                        "error_message", "Unknown error"
                    ),
                    "paper_dir": dir_info["paper_dir"],
                    "segments_ready": False,
                    "use_segmentation": False,
                    "fallback_reason": "segmentation_failed",
                }
        else:
            print("📖 Using traditional full-document reading workflow...")
            dir_info["segments_ready"] = False

            return {
                "status": "traditional",
                "reason": reason,
                "paper_dir": dir_info["paper_dir"],
                "segments_ready": False,
                "use_segmentation": False,
                "document_size": len(document_content),
            }

    except Exception as e:
        print(f"❌ Error during document preprocessing: {e}")
        print("   Continuing with traditional full-document processing...")

        # Ensure fallback settings
        dir_info["segments_ready"] = False
        dir_info["use_segmentation"] = False

        return {
            "status": "error",
            "paper_dir": dir_info["paper_dir"],
            "segments_ready": False,
            "use_segmentation": False,
            "error_message": str(e),
        }


async def orchestrate_code_planning_agent(
    dir_info: Dict[str, str],
    logger,
    progress_callback: Optional[Callable] = None,
    *,
    strict_plan_validation: bool = False,
):
    """
    Orchestrate intelligent code planning with automated design analysis.

    This agent autonomously generates optimal code reproduction plans and implementation
    strategies using AI-driven code analysis and planning principles.

    Args:
        dir_info: Workspace infrastructure metadata
        logger: Logger instance for planning tracking
        progress_callback: Progress callback function for monitoring
    """
    if progress_callback:
        progress_callback(65, "📋 Generating implementation plan and code structure...")

    initial_plan_path = dir_info["initial_plan_path"]
    reusable, reuse_info = is_existing_plan_usable(
        initial_plan_path,
        paper_dir=dir_info["paper_dir"],
    )
    if reusable:
        print(f"Found reusable initial plan at {initial_plan_path}")
        if not reuse_info.get("meta") or reuse_info["meta"].get("status") != "success":
            write_planning_meta(
                dir_info["paper_dir"],
                {
                    "status": "success",
                    "source": "existing",
                    "initial_plan_path": initial_plan_path,
                    "plan_chars": reuse_info.get("plan_chars", 0),
                    "plan_validation": reuse_info.get("plan_validation"),
                },
            )
        return

    if os.path.exists(initial_plan_path):
        print(
            f"Existing initial plan is not reusable; regenerating ({reuse_info.get('reason', 'unknown')})"
        )
    should_generate_plan = not reusable

    # Generate or regenerate the plan after resume validation.
    if should_generate_plan:
        # Use segmentation setting from preprocessing phase
        use_segmentation = dir_info.get("use_segmentation", True)
        print(f"📊 Planning mode: {'Segmented' if use_segmentation else 'Traditional'}")

        # First, verify there's a markdown file to analyze
        import glob

        md_files = glob.glob(os.path.join(dir_info["paper_dir"], "*.md"))
        md_files = [
            f for f in md_files if not f.endswith("implement_code_summary.md")
        ]  # Exclude summary

        if not md_files:
            error_msg = f"❌ No markdown file found in {dir_info['paper_dir']}. PDF conversion may have failed."
            print(error_msg)
            print(f"   Paper directory: {dir_info['paper_dir']}")
            print(f"   Directory exists: {os.path.exists(dir_info['paper_dir'])}")
            if os.path.exists(dir_info["paper_dir"]):
                all_files = os.listdir(dir_info["paper_dir"])
                print(f"   Available files ({len(all_files)}): {all_files}")

                # Check for PDF files that might need conversion
                pdf_files = [f for f in all_files if f.endswith(".pdf")]
                if pdf_files:
                    print(f"   Found PDF files that weren't converted: {pdf_files}")
            else:
                print("   ⚠️ Directory doesn't exist!")
            raise ValueError(error_msg)

        print(f"📄 Found markdown file for analysis: {os.path.basename(md_files[0])}")

        initial_plan_result = await run_code_analyzer(
            dir_info["paper_dir"],
            logger,
            use_segmentation=use_segmentation,
            strict_plan_validation=strict_plan_validation,
        )

        # Check if plan is empty or invalid
        if not initial_plan_result or len(initial_plan_result.strip()) < 100:
            error_msg = f"❌ Code planning failed: Generated plan is empty or too short ({len(initial_plan_result)} chars)"
            print(error_msg)
            raise ValueError(error_msg)

        plan_validation = validate_plan_text(initial_plan_result)
        if not plan_validation.get("valid", False):
            missing = plan_validation.get("missing_sections") or []
            raise ValueError(
                f"Code planning produced invalid plan; missing sections: {missing}"
            )

        with open(initial_plan_path, "w", encoding="utf-8") as f:
            f.write(initial_plan_result)
        current_meta = read_planning_meta(dir_info["paper_dir"]) or {}
        write_planning_meta(
            dir_info["paper_dir"],
            {
                **current_meta,
                "status": "success",
                "source": current_meta.get("source", "generated"),
                "initial_plan_path": initial_plan_path,
                "plan_saved": True,
                "plan_chars": len(initial_plan_result),
                "plan_validation": plan_validation,
            },
        )
        clear_planning_checkpoint(dir_info["paper_dir"])
        print(
            f"✅ Initial plan saved to {initial_plan_path} ({len(initial_plan_result)} chars)"
        )


async def automate_repository_acquisition_agent(
    reference_result: str,
    dir_info: Dict[str, str],
    logger,
    progress_callback: Optional[Callable] = None,
):
    """
    Automate intelligent repository acquisition with AI-guided selection.

    This agent autonomously identifies, evaluates, and acquires relevant
    repositories using intelligent filtering and automated download protocols.

    Args:
        reference_result: Reference intelligence analysis result
        dir_info: Workspace infrastructure metadata
        logger: Logger instance for acquisition tracking
        progress_callback: Progress callback function for monitoring
    """
    if progress_callback:
        progress_callback(60, "🤖 Automating intelligent repository acquisition...")

    await asyncio.sleep(5)  # Brief pause for stability

    try:
        download_result = await github_repo_download(
            reference_result, dir_info["paper_dir"], logger
        )

        # Save download results
        with open(dir_info["download_path"], "w", encoding="utf-8") as f:
            f.write(download_result)
        print(f"GitHub download results saved to {dir_info['download_path']}")

        # Verify if any repositories were actually downloaded
        code_base_path = os.path.join(dir_info["paper_dir"], "code_base")
        if os.path.exists(code_base_path):
            downloaded_repos = [
                d
                for d in os.listdir(code_base_path)
                if os.path.isdir(os.path.join(code_base_path, d))
                and not d.startswith(".")
            ]

            if downloaded_repos:
                print(
                    f"Successfully downloaded {len(downloaded_repos)} repositories: {downloaded_repos}"
                )
            else:
                print(
                    "GitHub download phase completed, but no repositories were found in the code_base directory"
                )
                print("This might indicate:")
                print(
                    "1. No relevant repositories were identified in the reference analysis"
                )
                print(
                    "2. Repository downloads failed due to access permissions or network issues"
                )
                print(
                    "3. The download agent encountered errors during the download process"
                )
        else:
            print(f"Code base directory was not created: {code_base_path}")

    except Exception as e:
        print(f"Error during GitHub repository download: {e}")
        # Still save the error information
        error_message = f"GitHub download failed: {str(e)}"
        with open(dir_info["download_path"], "w", encoding="utf-8") as f:
            f.write(error_message)
        print(f"GitHub download error saved to {dir_info['download_path']}")
        raise e  # Re-raise to be handled by the main pipeline


async def orchestrate_codebase_intelligence_agent(
    dir_info: Dict[str, str], logger, progress_callback: Optional[Callable] = None
) -> Dict:
    """
    Orchestrate intelligent codebase analysis with automated knowledge extraction.

    This agent autonomously processes and indexes codebases using advanced
    AI algorithms for intelligent relationship mapping and knowledge synthesis.

    Args:
        dir_info: Workspace infrastructure metadata
        logger: Logger instance for intelligence tracking
        progress_callback: Progress callback function for monitoring

    Returns:
        dict: Comprehensive codebase intelligence analysis result
    """
    if progress_callback:
        progress_callback(70, "🧮 Orchestrating codebase intelligence analysis...")

    print(
        "Initiating intelligent codebase analysis with AI-powered relationship mapping..."
    )
    await asyncio.sleep(2)  # Brief pause before starting indexing

    # Check if code_base directory exists and has content
    code_base_path = os.path.join(dir_info["paper_dir"], "code_base")
    if not os.path.exists(code_base_path):
        print(f"Code base directory not found: {code_base_path}")
        return {
            "status": "skipped",
            "message": "No code base directory found - skipping indexing",
        }

    # Check if there are any repositories in the code_base directory
    try:
        repo_dirs = [
            d
            for d in os.listdir(code_base_path)
            if os.path.isdir(os.path.join(code_base_path, d)) and not d.startswith(".")
        ]

        if not repo_dirs:
            print(f"No repositories found in {code_base_path}")
            print("This might be because:")
            print("1. GitHub download phase didn't complete successfully")
            print("2. No relevant repositories were identified for download")
            print("3. Repository download failed due to access issues")
            print("Continuing with code implementation without codebase indexing...")

            # Save a report about the skipped indexing
            skip_report = {
                "status": "skipped",
                "reason": "no_repositories_found",
                "message": f"No repositories found in {code_base_path}",
                "suggestions": [
                    "Check if GitHub download phase completed successfully",
                    "Verify if relevant repositories were identified in reference analysis",
                    "Check network connectivity and GitHub access permissions",
                ],
            }

            with open(dir_info["index_report_path"], "w", encoding="utf-8") as f:
                f.write(str(skip_report))
            print(f"Indexing skip report saved to {dir_info['index_report_path']}")

            return skip_report

    except Exception as e:
        print(f"Error checking code base directory: {e}")
        return {
            "status": "error",
            "message": f"Error checking code base directory: {str(e)}",
        }

    try:
        from workflows.codebase_index_workflow import run_codebase_indexing

        print(f"Found {len(repo_dirs)} repositories to index: {repo_dirs}")

        # Run codebase index workflow
        index_result = await run_codebase_indexing(
            paper_dir=dir_info["paper_dir"],
            initial_plan_path=dir_info["initial_plan_path"],
            logger=logger,
        )

        # Log indexing results
        if index_result["status"] == "success":
            print("Code indexing completed successfully!")
            print(
                f"Indexed {index_result['statistics']['total_repositories'] if index_result.get('statistics') else len(index_result['output_files'])} repositories"
            )
            print(f"Generated {len(index_result['output_files'])} index files")

            # Save indexing results to file
            with open(dir_info["index_report_path"], "w", encoding="utf-8") as f:
                f.write(str(index_result))
            print(f"Indexing report saved to {dir_info['index_report_path']}")

        elif index_result["status"] == "warning":
            print(f"Code indexing completed with warnings: {index_result['message']}")
        else:
            print(f"Code indexing failed: {index_result['message']}")

        return index_result

    except Exception as e:
        print(f"Error during codebase indexing workflow: {e}")
        print("Continuing with code implementation despite indexing failure...")

        # Save error report
        error_report = {
            "status": "error",
            "message": str(e),
            "phase": "codebase_indexing",
            "recovery_action": "continuing_with_code_implementation",
        }

        with open(dir_info["index_report_path"], "w", encoding="utf-8") as f:
            f.write(str(error_report))
        print(f"Indexing error report saved to {dir_info['index_report_path']}")

        return error_report


async def synthesize_code_implementation_agent(
    dir_info: Dict[str, str],
    logger,
    progress_callback: Optional[Callable] = None,
    enable_indexing: bool = True,
    *,
    require_verification: bool = False,
) -> Dict:
    """
    Synthesize intelligent code implementation with automated development.

    This agent autonomously generates high-quality code implementations using
    AI-powered development strategies and intelligent code synthesis algorithms.

    Args:
        dir_info: Workspace infrastructure metadata
        logger: Logger instance for implementation tracking
        progress_callback: Progress callback function for monitoring
        enable_indexing: Whether to enable code reference indexing for enhanced implementation

    Returns:
        dict: Comprehensive code implementation synthesis result
    """
    if progress_callback:
        progress_callback(85, "🔬 Synthesizing intelligent code implementation...")

    print(
        "Launching intelligent code synthesis with AI-driven implementation strategies..."
    )
    await asyncio.sleep(3)  # Brief pause before starting implementation

    try:
        # One unified workflow class; indexing is a mode flag (P0 unification)
        if enable_indexing:
            print(
                "🔍 Using enhanced code implementation workflow with reference indexing..."
            )
        else:
            print("⚡ Using standard code implementation workflow (fast mode)...")
        code_workflow = CodeImplementationWorkflow(
            enable_indexing=enable_indexing,
            require_verification=require_verification,
        )

        # Check if initial plan file exists
        if os.path.exists(dir_info["initial_plan_path"]):
            print(f"Using initial plan from {dir_info['initial_plan_path']}")

            # Run code implementation workflow with pure code mode
            # Pass segmentation information to help with token management
            use_segmentation = dir_info.get("use_segmentation", False)
            print(f"🔧 Code implementation using segmentation: {use_segmentation}")

            implementation_result = await code_workflow.run_workflow(
                plan_file_path=dir_info["initial_plan_path"],
                target_directory=dir_info["paper_dir"],
                pure_code_mode=True,  # Focus on code implementation, skip testing
                progress_callback=progress_callback,
            )

            # Log implementation results truthfully — distinguish full
            # completion from an early termination (loop_detector abort,
            # max_iterations, max_time, etc.). The legacy code unconditionally
            # printed "completed successfully!" which masked partial output.
            inner_status = implementation_result.get(
                "inner_status"
            ) or implementation_result.get("status")
            files_done = implementation_result.get("files_completed", 0)
            unimpl = implementation_result.get("unimplemented_files", []) or []
            if inner_status == "completed":
                print(
                    "✅ Code implementation completed successfully (all planned files written)!"
                )
                print(f"   Code directory : {implementation_result['code_directory']}")
                print(f"   Files written  : {files_done}")
            else:
                reason = implementation_result.get("abort_reason") or "unknown"
                print(
                    f"⚠️  Code implementation finished EARLY — status={inner_status}, "
                    f"files_written={files_done}, unimplemented={len(unimpl)}"
                )
                print(f"   Reason         : {reason}")
                print(f"   Code directory : {implementation_result['code_directory']}")
                if unimpl:
                    sample = ", ".join(unimpl[:5])
                    if len(unimpl) > 5:
                        sample += f", ... (+{len(unimpl) - 5} more)"
                    print(f"   Missing files  : {sample}")

            with open(
                dir_info["implementation_report_path"], "w", encoding="utf-8"
            ) as f:
                f.write(str(implementation_result))
            print(
                f"Implementation report saved to {dir_info['implementation_report_path']}"
            )

            return implementation_result
        else:
            print(
                f"Initial plan file not found at {dir_info['initial_plan_path']}, skipping code implementation"
            )
            return {
                "status": "warning",
                "message": "Initial plan not found - code implementation skipped",
            }

    except Exception as e:
        print(f"Error during code implementation workflow: {e}")
        return {"status": "error", "message": str(e)}


async def run_chat_planning_agent(user_input: str, logger) -> str:
    """
    Run the chat-based planning agent for user-provided coding requirements.

    This agent transforms user's coding description into a comprehensive implementation plan
    that can be directly used for code generation. It handles both academic and engineering
    requirements with intelligent context adaptation.

    Args:
        user_input: User's coding requirements and description
        logger: Logger instance for logging information

    Returns:
        str: Comprehensive implementation plan in YAML format
    """
    try:
        print("💬 Starting chat-based planning agent...")
        print(f"Input length: {len(user_input) if user_input else 0}")
        print(f"Input preview: {user_input[:200] if user_input else 'None'}...")

        if not user_input or user_input.strip() == "":
            raise ValueError(
                "Empty or None user_input provided to run_chat_planning_agent"
            )

        # Create the chat planning agent
        chat_planning_agent = Agent(
            name="ChatPlanningAgent",
            instruction=CHAT_AGENT_PLANNING_PROMPT,
            server_names=get_chat_planning_server_names(user_input),
        )

        async with chat_planning_agent:
            print("chat_planning: Connected to server, calling list_tools...")
            try:
                tools = await chat_planning_agent.list_tools()
                print(
                    "Tools available:",
                    tools.model_dump() if hasattr(tools, "model_dump") else str(tools),
                )
            except Exception as e:
                print(f"Failed to list tools: {e}")

            try:
                planner = await attach_workflow_llm(
                    chat_planning_agent,
                    phase="planning",
                )
                print("✅ LLM attached successfully")
            except Exception as e:
                print(f"❌ Failed to attach LLM: {e}")
                raise

            # Set higher token output for comprehensive planning
            planning_params = RequestParams(
                maxTokens=8192,  # Using camelCase - Higher token limit for detailed plans
                temperature=0.2,  # Lower temperature for more structured output
            )

            print(
                f"🔄 Making LLM request with params: maxTokens={planning_params.maxTokens}, temperature={planning_params.temperature}"
            )

            # Format the input message for the agent
            formatted_message = f"""Please analyze the following coding requirements and generate a comprehensive implementation plan:

User Requirements:
{user_input}

Please provide a detailed implementation plan that covers all aspects needed for successful development."""

            try:
                raw_result = await planner.generate_str(
                    message=formatted_message, request_params=planning_params
                )

                print("✅ Planning request completed")
                print(f"Raw result type: {type(raw_result)}")
                print(f"Raw result length: {len(raw_result) if raw_result else 0}")

                if not raw_result:
                    print("❌ CRITICAL: raw_result is empty or None!")
                    raise ValueError("Chat planning agent returned empty result")

            except Exception as e:
                print(f"❌ Planning generation failed: {e}")
                print(f"Exception type: {type(e)}")
                raise

            # NOTE: Per-call structured logging is handled centrally by
            # core.observability (see core/providers/openai_compat.py and
            # anthropic.py — every chat() call writes a record to the
            # task-scoped llm.jsonl).

            if not raw_result or raw_result.strip() == "":
                print("❌ CRITICAL: Planning result is empty!")
                raise ValueError("Chat planning agent produced empty output")

            print("🎯 Chat planning completed successfully")
            print(f"Planning result preview: {raw_result[:500]}...")

            return raw_result

    except Exception as e:
        print(f"❌ run_chat_planning_agent failed: {e}")
        print(f"Exception details: {type(e).__name__}: {str(e)}")
        raise

