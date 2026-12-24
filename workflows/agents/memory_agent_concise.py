from .memory_agent_concise_ops import ConciseMemoryAgentOps
"""
Concise Memory Agent for Code Implementation Workflow

This memory agent implements a focused approach:
1. Before first file: Normal conversation flow
2. After first file: Keep only system_prompt + initial_plan + current round tool results
3. Clean slate for each new code file generation

Key Features:
- Preserves system prompt and initial plan always
- After first file generation, discards previous conversation history
- Keeps only current round tool results from essential tools:
  * read_code_mem, read_file, write_file
  * execute_python, execute_bash
  * search_code, search_reference_code, get_file_structure
- Provides clean, focused input for next write_file operation
"""

import json
import logging
import os
import time
from datetime import datetime
from typing import Dict, Any, List, Optional


class ConciseMemoryAgent(ConciseMemoryAgentOps):
    """
    Concise Memory Agent - Focused Information Retention

    Core Philosophy:
    - Preserve essential context (system prompt + initial plan)
    - After first file generation, use clean slate approach
    - Keep only current round tool results from all essential MCP tools
    - Remove conversational clutter and previous tool calls

    Essential Tools Tracked:
    - File Operations: read_code_mem, read_file, write_file
    - Code Analysis: search_code, search_reference_code, get_file_structure
    - Execution: execute_python, execute_bash
    """

    def __init__(
        self,
        initial_plan_content: str,
        logger: Optional[logging.Logger] = None,
        target_directory: Optional[str] = None,
        default_models: Optional[Dict[str, str]] = None,
        code_directory: Optional[str] = None,
    ):
        """
        Initialize Concise Memory Agent

        Args:
            initial_plan_content: Content of initial_plan.txt
            logger: Logger instance
            target_directory: Target directory for saving summaries
            default_models: Default models configuration from workflow
            code_directory: Generated code directory path (e.g., target_directory/generate_code)
        """
        self.logger = logger or self._create_default_logger()
        self.initial_plan = initial_plan_content

        # Store default models configuration
        self.default_models = default_models or {
            "anthropic": "claude-sonnet-4-20250514",
            "openai": "o3-mini",
            "google": "gemini-2.0-flash",
        }

        # Memory state tracking - new logic: trigger after each write_file
        self.last_write_file_detected = (
            False  # Track if write_file was called in current iteration
        )
        self.should_clear_memory_next = False  # Flag to clear memory in next round
        self.current_round = 0

        # Parse phase structure from initial plan
        self.phase_structure = self._parse_phase_structure()

        # Memory configuration
        if target_directory:
            self.save_path = target_directory
        else:
            self.save_path = "./deepcode_lab/papers/1/"

        # Store code directory for file extraction
        self.code_directory = code_directory or os.path.join(
            self.save_path, "generate_code"
        )

        # Extract all files - prioritize generated directory over plan parsing
        self.all_files_list = self._dedupe_normalized_paths(self._extract_all_files())

        # Code summary file path
        self.code_summary_path = os.path.join(
            self.save_path, "implement_code_summary.md"
        )

        # Current round tool results storage
        self.current_round_tool_results = []

        # Track all implemented files
        self.implemented_files = []
        self._implemented_file_keys = set()

        # Store Next Steps information temporarily (not saved to file)
        self.current_next_steps = ""

        self.logger.info(
            f"Concise Memory Agent initialized with target directory: {self.save_path}"
        )
        self.logger.info(f"Code directory: {self.code_directory}")
        self.logger.info(f"Code summary will be saved to: {self.code_summary_path}")
        # self.logger.info(f"🤖 Using models - Anthropic: {self.default_models['anthropic']}, OpenAI: {self.default_models['openai']}")
        self.logger.info(
            "📝 NEW LOGIC: Memory clearing triggered after each write_file call"
        )

    def normalize_file_path(self, file_path: str) -> str:
        """Normalize a path to a stable, code-directory-relative key."""
        if not file_path:
            return ""
        raw_path = str(file_path).strip().strip('"').strip("'").strip("`")
        raw_path = raw_path.replace("\\", "/")
        code_root = os.path.abspath(self.code_directory).replace("\\", "/").rstrip("/")

        try:
            abs_path = os.path.abspath(raw_path).replace("\\", "/")
            if abs_path == code_root:
                raw_path = ""
            elif abs_path.startswith(code_root + "/"):
                raw_path = abs_path[len(code_root) + 1 :]
        except (OSError, ValueError):
            pass

        prefixes = ("./", "generate_code/", "/")
        changed = True
        while changed:
            changed = False
            for prefix in prefixes:
                if raw_path.startswith(prefix):
                    raw_path = raw_path[len(prefix) :]
                    changed = True

        normalized = os.path.normpath(raw_path).replace("\\", "/")
        if normalized == ".":
            return ""
        while normalized.startswith("../"):
            normalized = normalized[3:]
        return normalized.strip("/")

    def _dedupe_normalized_paths(self, files: List[str]) -> List[str]:
        """Normalize and de-duplicate paths while preserving first occurrence."""
        seen = set()
        normalized_files = []
        for file_path in files or []:
            normalized = self.normalize_file_path(file_path)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            normalized_files.append(normalized)
        return normalized_files

    def _create_default_logger(self) -> logging.Logger:
        """Create default logger"""
        logger = logging.getLogger(f"{__name__}.ConciseMemoryAgent")
        logger.setLevel(logging.INFO)
        return logger

    def _parse_phase_structure(self) -> Dict[str, List[str]]:
        """Parse implementation phases from initial plan"""
        try:
            phases = {}
            lines = self.initial_plan.split("\n")
            current_phase = None

            for line in lines:
                if "Phase" in line and ":" in line:
                    # Extract phase name
                    phase_parts = line.split(":")
                    if len(phase_parts) >= 2:
                        current_phase = phase_parts[0].strip()
                        phases[current_phase] = []
                elif current_phase and line.strip().startswith("-"):
                    # This is a file in the current phase
                    file_line = line.strip()[1:].strip()
                    if file_line.startswith("`") and file_line.endswith("`"):
                        file_name = file_line[1:-1]
                        phases[current_phase].append(file_name)
                elif current_phase and not line.strip():
                    # Empty line might indicate end of phase
                    continue
                elif current_phase and line.strip().startswith("###"):
                    # New section, end current phase
                    current_phase = None

            return phases

        except Exception as e:
            self.logger.warning(f"Failed to parse phase structure: {e}")
            return {}

    def _extract_all_files(self) -> List[str]:
        """
        Extract all code files - prioritizes generated directory over plan parsing

        Strategy:
        1. First try to extract from the generated code directory (reliable)
        2. Fall back to plan parsing if directory doesn't exist yet

        Returns:
            List of all file paths that should be implemented
        """
        # Try extracting from generated directory first (more reliable)
        if os.path.exists(self.code_directory):
            files_from_dir = self._extract_files_from_generated_directory()
            if files_from_dir:
                self.logger.info(
                    f"📁 Extracted {len(files_from_dir)} files from generated directory"
                )
                return files_from_dir

        # Fall back to plan parsing
        self.logger.info(
            "📁 Generated directory not found, extracting from plan (less reliable)"
        )
        return self._extract_all_files_from_plan()

    def _extract_files_from_generated_directory(self) -> List[str]:
        """
        Extract all code files from the generated code directory
        This is more reliable than parsing the LLM-generated plan

        Returns:
            List of relative file paths within the code directory
        """
        code_files = []

        # Define code file extensions to track
        code_extensions = {
            ".py",
            ".js",
            ".ts",
            ".jsx",
            ".tsx",
            ".vue",
            ".html",
            ".css",
            ".scss",
            ".sass",
            ".less",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
            ".xml",
            ".ini",
            ".cfg",
            ".md",
            ".rst",
            ".txt",
            ".sh",
            ".bash",
            ".zsh",
            ".bat",
            ".ps1",
            ".cmd",
            ".c",
            ".cpp",
            ".h",
            ".hpp",
            ".cc",
            ".cxx",
            ".java",
            ".kt",
            ".scala",
            ".go",
            ".rs",
            ".php",
            ".rb",
            ".pl",
            ".lua",
            ".r",
            ".sql",
        }

        # Files and directories to exclude
        exclude_patterns = {
            "__pycache__",
            ".pyc",
            "node_modules",
            ".git",
            ".vscode",
            ".idea",
            "dist",
            "build",
            "output",
            ".egg-info",
            "venv",
            ".venv",
            "env",
            ".env",
        }

        try:
            for root, dirs, files in os.walk(self.code_directory):
                # Filter out excluded directories
                dirs[:] = [
                    d
                    for d in dirs
                    if d not in exclude_patterns and not d.startswith(".")
                ]

                for file in files:
                    # Skip hidden files and excluded patterns
                    if file.startswith("."):
                        continue

                    # Check if file has a code extension
                    has_code_ext = any(
                        file.lower().endswith(ext) for ext in code_extensions
                    )
                    if not has_code_ext:
                        continue

                    # Get full path and convert to relative path
                    full_path = os.path.join(root, file)
                    relative_path = os.path.relpath(full_path, self.code_directory)

                    # Normalize path separators
                    relative_path = relative_path.replace(os.sep, "/")

                    code_files.append(relative_path)

            # Sort for consistency
            code_files = sorted(code_files)

            if code_files:
                self.logger.info(f"📄 Found {len(code_files)} code files in directory")
                self.logger.info(f"📄 Sample files: {code_files[:3]}...")

            return code_files

        except Exception as e:
            self.logger.error(f"Failed to extract files from directory: {e}")
            return []

    def _extract_all_files_from_plan(self) -> List[str]:
        """
        Extract all file paths from the file_structure section in initial plan
        Handles multiple formats: tree structure, YAML, and simple lists

        Returns:
            List of all file paths that should be implemented
        """
        try:
            lines = self.initial_plan.split("\n")
            files = []

            # Method 1: Try to extract from tree structure in file_structure section
            files.extend(self._extract_from_tree_structure(lines))

            # Method 2: If no files found, try to extract from simple list format
            if not files:
                files.extend(self._extract_from_simple_list(lines))

            # Method 3: If still no files, try to extract from anywhere in the plan
            if not files:
                files.extend(self._extract_from_plan_content(lines))

            # Clean and validate file paths
            cleaned_files = self._clean_and_validate_files(files)

            # Log the extracted files
            self.logger.info(
                f"📁 Extracted {len(cleaned_files)} files from initial plan"
            )
            if cleaned_files:
                self.logger.info(f"📁 Sample files: {cleaned_files[:3]}...")

            return cleaned_files

        except Exception as e:
            self.logger.error(f"Failed to extract files from initial plan: {e}")
            return []

    def _extract_from_tree_structure(self, lines: List[str]) -> List[str]:
        """
        Extract files from tree structure format - Advanced algorithm with multi-strategy approach

        Strategy:
        1. Precise indentation-based depth calculation
        2. Smart directory vs file detection using multiple heuristics
        3. Robust path stack management with depth tracking
        4. Fallback to regex pattern matching if tree parsing fails
        """
        files = []
        in_file_structure = False

        # Enhanced path tracking: store (depth, name) pairs
        path_stack = []  # [(depth, dir_name), ...]
        root_dir = None

        # Track the base indentation of tree structure
        base_indent = None

        for line_num, line in enumerate(lines):
            # === Section Boundary Detection ===
            if "file_structure:" in line or "file_structure |" in line:
                in_file_structure = True
                continue

            # End of file_structure section (next YAML key without indentation)
            if (
                in_file_structure
                and line.strip()
                and not line.startswith(" ")
                and ":" in line
            ):
                break

            if not in_file_structure:
                continue

            if not line.strip():
                continue

            # Skip YAML comments and keys that are clearly not files
            stripped = line.strip()
            if stripped.startswith("#") or (
                stripped.endswith(":") and "/" not in stripped
            ):
                continue

            # === Root Directory Detection ===
            # Pattern: "project-name/" at minimal indentation, no tree chars
            if stripped.endswith("/") and not any(
                c in line for c in ["├", "└", "│", "─"]
            ):
                indent = len(line) - len(line.lstrip())
                if indent <= 4:  # Root level
                    root_dir = stripped.rstrip("/")
                    path_stack = []
                    base_indent = None
                    self.logger.debug(f"🌳 Detected root directory: {root_dir}")
                    continue

            # === Tree Structure Line Detection ===
            has_tree_chars = any(c in line for c in ["├", "└", "│", "─"])
            if not has_tree_chars:
                continue

            # === Calculate Precise Depth ===
            # Method: Count the actual tree structure symbols to determine hierarchy
            indent = len(line) - len(line.lstrip())

            # Set base indent on first tree line
            if base_indent is None:
                base_indent = indent

            # Count tree depth indicators
            # Each "│   " or "    " block represents one level
            # "├── " or "└── " marks the current item
            tree_prefix = line[
                : line.find("├")
                if "├" in line
                else line.find("└")
                if "└" in line
                else len(line)
            ]

            # Count depth by analyzing tree prefix structure
            # Pattern: "    │   │   ├── filename" -> depth 3
            # Pattern: "    ├── filename" -> depth 1
            # Pattern: "    │   ├── filename" -> depth 2

            depth = 0
            i = 0
            while i < len(tree_prefix):
                # Look for pipe or tree junction
                if i + 4 <= len(tree_prefix):
                    chunk = tree_prefix[i : i + 4]
                    if "│" in chunk or all(c == " " for c in chunk):
                        depth += 1
                        i += 4
                    else:
                        i += 1
                else:
                    break

            # Fallback: use relative indentation
            if depth == 0:
                depth = max(1, (indent - base_indent) // 4 + 1)

            # === Clean and Extract Item Name ===
            item_name = line
            # Remove all tree characters
            for pattern in ["├──", "└──", "│", "├", "└", "─"]:
                item_name = item_name.replace(pattern, "")
            item_name = item_name.strip()

            # Remove inline comments
            if "#" in item_name:
                item_name = item_name.split("#")[0].strip()

            if not item_name or ":" in item_name:
                continue

            # === Smart Directory vs File Detection ===
            is_directory = self._is_directory(item_name)

            # === Update Path Stack ===
            # Remove items deeper than current depth
            path_stack = [(d, n) for d, n in path_stack if d < depth]

            if is_directory:
                dir_name = item_name.rstrip("/")
                path_stack.append((depth, dir_name))
                self.logger.debug(f"  {'  ' * depth}📁 {dir_name} (depth={depth})")
            else:
                # Construct full file path
                path_parts = [root_dir] if root_dir else []
                path_parts.extend([name for _, name in path_stack])
                path_parts.append(item_name)

                full_path = "/".join(path_parts)
                files.append(full_path)
                self.logger.debug(f"  {'  ' * depth}📄 {full_path}")

        return files

    def _is_directory(self, name: str) -> bool:
        """
        Advanced directory detection using multiple heuristics

        Returns True if the name represents a directory, False if it's a file
        """
        # Rule 1: Explicit directory marker
        if name.endswith("/"):
            return True

        # Rule 2: Has file extension -> definitely a file
        basename = name.split("/")[-1]
        if "." in basename:
            # Check if it's a known file extension
            known_extensions = [
                ".py",
                ".js",
                ".ts",
                ".jsx",
                ".tsx",
                ".vue",
                ".html",
                ".css",
                ".scss",
                ".sass",
                ".json",
                ".yaml",
                ".yml",
                ".xml",
                ".toml",
                ".md",
                ".txt",
                ".rst",
                ".sh",
                ".bat",
                ".ps1",
                ".c",
                ".cpp",
                ".h",
                ".hpp",
                ".java",
                ".go",
                ".rs",
                ".sql",
                ".db",
                ".env",
                ".gitignore",
                ".dockerignore",
                ".lock",
                ".sum",
                ".mod",
            ]
            if any(basename.lower().endswith(ext) for ext in known_extensions):
                return False

            # Has extension but not recognized -> might be config file, treat as file
            if basename.count(".") == 1:
                return False

        # Rule 3: Known special files without extensions
        special_files = [
            "README",
            "LICENSE",
            "CHANGELOG",
            "CONTRIBUTING",
            "Makefile",
            "Dockerfile",
            "Vagrantfile",
            "requirements.txt",
            "setup.py",
            "setup.cfg",
            "package.json",
            "package-lock.json",
            "Cargo.toml",
            "go.mod",
        ]
        if basename in special_files or basename.upper() in special_files:
            return False

        # Rule 4: Common directory names (even without trailing /)
        common_dirs = [
            "src",
            "lib",
            "app",
            "core",
            "api",
            "web",
            "client",
            "server",
            "config",
            "configs",
            "settings",
            "data",
            "datasets",
            "models",
            "model",
            "utils",
            "helpers",
            "common",
            "shared",
            "tests",
            "test",
            "testing",
            "__tests__",
            "docs",
            "documentation",
            "scripts",
            "bin",
            "tools",
            "assets",
            "static",
            "public",
            "resources",
            "components",
            "views",
            "pages",
            "routes",
            "services",
            "controllers",
            "handlers",
            "middleware",
            "middlewares",
            "types",
            "interfaces",
            "schemas",
            "experiments",
            "notebooks",
            "dist",
            "build",
            "output",
            "node_modules",
            "vendor",
            "packages",
            "__pycache__",
            ".git",
            ".vscode",
            "training",
            "evaluation",
            "inference",
        ]
        if basename.lower() in common_dirs:
            return True

        # Rule 5: Plural forms often indicate directories
        if basename.endswith("s") and len(basename) > 3:
            singular = basename[:-1]
            if singular in common_dirs:
                return True

        # Rule 6: Python package indicators
        if basename == "__init__.py":
            return False  # This is a file

        # Default: if no extension and not a known file, likely a directory
        return "." not in basename

    def _extract_from_simple_list(self, lines: List[str]) -> List[str]:
        """Extract files from simple list format (- filename)"""
        files = []

        for line in lines:
            line = line.strip()
            if line.startswith("- ") and not line.startswith('- "'):
                # Remove leading "- " and clean up
                filename = line[2:].strip()

                # Remove quotes if present
                if filename.startswith('"') and filename.endswith('"'):
                    filename = filename[1:-1]

                # Check if it looks like a file (has extension)
                if "." in filename and "/" in filename:
                    files.append(filename)

        return files

    def _extract_from_plan_content(self, lines: List[str]) -> List[str]:
        """
        Advanced fallback extraction: Extract files from anywhere in the plan content
        Uses multiple regex patterns and intelligent filtering
        """
        files = []
        import re

        # === Pattern 1: Standard file paths ===
        # Matches: path/to/file.py, src/model/apt_layer.py
        pattern1 = r"([a-zA-Z0-9_\-]+(?:/[a-zA-Z0-9_\-]+)+\.[a-zA-Z0-9]+)"

        # === Pattern 2: Quoted file paths ===
        # Matches: "path/to/file.py", 'src/utils.py'
        pattern2 = r'["\']([a-zA-Z0-9_\-]+(?:/[a-zA-Z0-9_\-]+)+\.[a-zA-Z0-9]+)["\']'

        # === Pattern 3: File paths with special characters ===
        # Matches: data/data_loader.py, __init__.py paths
        pattern3 = r"([a-zA-Z0-9_\-]+(?:/[a-zA-Z0-9_\-]+)*/__init__\.py)"
        pattern4 = r"([a-zA-Z0-9_\-]+(?:/[a-zA-Z0-9_\-]+)+\.(?:py|js|ts|jsx|tsx|html|css|md|txt|json|yaml|yml|xml|sql|sh|bat))"

        # === Pattern 5: Backtick-wrapped paths (in code blocks) ===
        pattern5 = r"`([a-zA-Z0-9_\-]+(?:/[a-zA-Z0-9_\-]+)+\.[a-zA-Z0-9]+)`"

        all_patterns = [pattern1, pattern2, pattern3, pattern4, pattern5]

        # Collect all potential matches
        potential_files = set()

        for line in lines:
            # Skip comment-only lines
            stripped = line.strip()
            if stripped.startswith("#") and not ("/" in stripped and "." in stripped):
                continue

            # Apply all patterns
            for pattern in all_patterns:
                matches = re.findall(pattern, line)
                potential_files.update(matches)

        # === Filter and validate matches ===
        code_extensions = {
            ".py",
            ".js",
            ".ts",
            ".jsx",
            ".tsx",
            ".vue",
            ".html",
            ".css",
            ".scss",
            ".sass",
            ".less",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
            ".xml",
            ".ini",
            ".cfg",
            ".md",
            ".rst",
            ".txt",
            ".sh",
            ".bash",
            ".zsh",
            ".bat",
            ".ps1",
            ".cmd",
            ".c",
            ".cpp",
            ".h",
            ".hpp",
            ".cc",
            ".cxx",
            ".java",
            ".kt",
            ".scala",
            ".go",
            ".rs",
            ".php",
            ".rb",
            ".pl",
            ".lua",
            ".r",
            ".sql",
            ".db",
            ".dockerfile",
            ".env",
            ".gitignore",
            ".lock",
            ".sum",
            ".mod",
        }

        for file_path in potential_files:
            # Must have path separator
            if "/" not in file_path:
                continue

            # Must have valid extension
            has_valid_ext = any(
                file_path.lower().endswith(ext) for ext in code_extensions
            )
            if not has_valid_ext:
                continue

            # Filter out obvious non-files
            if any(
                bad in file_path.lower()
                for bad in [
                    "http://",
                    "https://",
                    ".png",
                    ".jpg",
                    ".jpeg",
                    ".gif",
                    ".svg",
                    ".ico",
                ]
            ):
                continue

            # Must not be too short (avoid false positives)
            if len(file_path) < 5:
                continue

            # Path components should be reasonable
            parts = file_path.split("/")
            if any(len(part) == 0 for part in parts):
                continue

            files.append(file_path)

        # Sort for consistency
        files = sorted(list(set(files)))

        return files

    def _clean_and_validate_files(self, files: List[str]) -> List[str]:
        """
        Clean and validate extracted file paths - advanced filtering and deduplication

        Features:
        1. Remove duplicates while preserving order
        2. Normalize paths (handle ../,  ./, double slashes)
        3. Filter out non-code files
        4. Smart deduplication (recognize same file with different path prefixes)
        """
        cleaned_files = []
        seen_normalized = set()

        # Define code file extensions we want to track
        code_extensions = {
            ".py",
            ".js",
            ".ts",
            ".jsx",
            ".tsx",
            ".vue",
            ".html",
            ".css",
            ".scss",
            ".sass",
            ".less",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
            ".xml",
            ".ini",
            ".cfg",
            ".md",
            ".rst",
            ".txt",
            ".sh",
            ".bash",
            ".zsh",
            ".bat",
            ".ps1",
            ".cmd",
            ".c",
            ".cpp",
            ".h",
            ".hpp",
            ".cc",
            ".cxx",
            ".java",
            ".kt",
            ".scala",
            ".go",
            ".rs",
            ".php",
            ".rb",
            ".pl",
            ".lua",
            ".r",
            ".sql",
            ".db",
            ".dockerfile",
            ".env",
            ".gitignore",
            ".lock",
            ".sum",
            ".mod",
        }

        for file_path in files:
            # === Step 1: Basic Cleaning ===
            cleaned_path = file_path.strip().strip('"').strip("'").strip("`")

            if not cleaned_path:
                continue

            # Remove leading/trailing slashes
            cleaned_path = cleaned_path.strip("/")

            # === Step 2: Path Normalization ===
            # Remove double slashes
            while "//" in cleaned_path:
                cleaned_path = cleaned_path.replace("//", "/")

            # Handle relative paths (remove ./ prefix)
            if cleaned_path.startswith("./"):
                cleaned_path = cleaned_path[2:]

            # === Step 3: Validate File Structure ===
            # Must have filename (not just directory)
            if not cleaned_path or "/" not in cleaned_path:
                # Single file without path - only accept if it has extension
                if "." not in cleaned_path:
                    continue

            # Extract basename
            basename = cleaned_path.split("/")[-1]

            # Skip directories (no file extension in basename)
            if "." not in basename:
                continue

            # === Step 4: Extension Validation ===
            # Only include files with code extensions
            has_code_extension = any(
                cleaned_path.lower().endswith(ext) for ext in code_extensions
            )
            if not has_code_extension:
                continue

            # === Step 5: Filter Invalid Patterns ===
            # Skip files that look like YAML keys or config entries
            if ":" in cleaned_path and not any(
                cleaned_path.endswith(ext) for ext in [".yaml", ".yml"]
            ):
                continue

            # Skip paths with invalid characters
            if any(
                char in cleaned_path for char in ['"', "'", "|", "<", ">", "*", "?"]
            ):
                continue

            # Skip obvious build/temp artifacts
            if any(
                part in cleaned_path
                for part in [
                    "__pycache__",
                    ".pyc",
                    "node_modules",
                    ".git/",
                    "dist/build",
                ]
            ):
                continue

            # === Step 6: Smart Deduplication ===
            # Normalize for comparison (lowercase, remove common prefixes)
            normalized_for_comparison = cleaned_path.lower()

            # Check if we've already seen this file (exact match)
            if normalized_for_comparison in seen_normalized:
                continue

            # Check for duplicate with different path (e.g., "src/model/apt_layer.py" vs "model/apt_layer.py")
            # Keep the longer (more specific) path
            is_duplicate = False
            paths_to_remove = []

            for existing_normalized in seen_normalized:
                # If current path is suffix of existing, it's a shorter version - skip it
                if existing_normalized.endswith("/" + normalized_for_comparison):
                    is_duplicate = True
                    break

                # If existing path is suffix of current, current is longer - replace existing
                if normalized_for_comparison.endswith("/" + existing_normalized):
                    paths_to_remove.append(existing_normalized)

            if is_duplicate:
                continue

            # Remove shorter versions
            for path_to_remove in paths_to_remove:
                seen_normalized.discard(path_to_remove)
                # Also remove from cleaned_files list
                cleaned_files = [
                    f for f in cleaned_files if f.lower() != path_to_remove
                ]

            # === Step 7: Add to Results ===
            seen_normalized.add(normalized_for_comparison)
            cleaned_files.append(cleaned_path)

        return sorted(cleaned_files)

    def record_file_implementation(
        self, file_path: str, implementation_content: str = ""
    ):
        """
        Record a newly implemented file (simplified version)
        NEW LOGIC: File implementation is tracked via write_file tool detection

        Args:
            file_path: Path of the implemented file
            implementation_content: Content of the implemented file
        """
        normalized_path = self.normalize_file_path(file_path)
        if not normalized_path:
            return

        # Add file to implemented files list if not already present
        if normalized_path not in self._implemented_file_keys:
            self._implemented_file_keys.add(normalized_path)
            self.implemented_files.append(normalized_path)

        self.logger.info(f"📝 File implementation recorded: {normalized_path}")



    # TODO: The prompt is not good, need to be improved
    # **Implementation Progress**: List the code file completed in current round and core implementation ideas
    #   Format: {{file_path}}: {{core implementation ideas}}

    # **Dependencies**: According to the File Structure and initial plan, list functions that may be called by other files
    #   Format: {{file_path}}: Function {{function_name}}: core ideas--{{ideas}}; Required parameters--{{params}}; Return parameters--{{returns}}
    #   Required packages: {{packages}}






        # Note: Don't reset last_write_file_detected and should_clear_memory_next here
        # These flags persist across rounds until memory optimization is applied
        # self.logger.info(f"🔄 Round {self.current_round} - Tool results cleared, memory flags preserved")

            # self.logger.info(f"📊 Essential tool result recorded: {tool_name} ({len(self.current_round_tool_results)} total)")

# Late-bind module globals into the mixin module so inherited methods resolve
# helpers/constants defined anywhere in this module.
import sys as _sys
from . import memory_agent_concise_ops as _ops_mod
for _k, _v in list(globals().items()):
    if _k not in _ops_mod.__dict__:
        _ops_mod.__dict__[_k] = _v
