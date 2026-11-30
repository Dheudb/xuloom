import os
import re
from pathlib import Path
from typing import List, Optional, Tuple
from pydantic import BaseModel, Field
from xuloom.tools.base import BaseAgenticTool


MAX_PATTERN_CHARACTERS = 4096
MAX_GLOB_ALTERNATIVES = 256


def _expand_braces(pattern: str) -> List[str]:
    if len(pattern) > MAX_PATTERN_CHARACTERS:
        raise ValueError("Glob pattern exceeds 4096 characters. Use a shorter pattern or narrower directory.")
    expanded: List[str] = []
    pending = [pattern]
    while pending:
        current = pending.pop()
        match = re.search(r"\{([^{}]+)\}", current)
        if not match:
            expanded.append(current)
            continue
        prefix, suffix = current[:match.start()], current[match.end():]
        options = match.group(1).split(",")
        if len(expanded) + len(pending) + len(options) > MAX_GLOB_ALTERNATIVES:
            raise ValueError("Glob pattern expands beyond 256 alternatives. Split the search or narrow the pattern.")
        pending.extend(prefix + option.strip() + suffix for option in reversed(options))
    return expanded


def _normalize_glob_pattern(pattern: str) -> str:
    normalized = pattern.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    normalized = _normalize_glob_pattern(pattern)
    parts: List[str] = ["^"]
    i = 0
    n = len(normalized)
    while i < n:
        ch = normalized[i]
        if ch == "*":
            if i + 1 < n and normalized[i + 1] == "*":
                if i + 2 < n and normalized[i + 2] == "/":
                    parts.append("(?:.+/)?")
                    i += 3
                    continue
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
        elif ch == "?":
            parts.append("[^/]")
        elif ch == "[":
            end = normalized.find("]", i + 1)
            if end != -1:
                inner = normalized[i + 1:end]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                parts.append("[" + inner + "]")
                i = end + 1
                continue
            parts.append(r"\[")
        else:
            parts.append(re.escape(ch))
        i += 1
    parts.append("$")
    return re.compile("".join(parts), re.IGNORECASE if os.name == "nt" else 0)


def _compile_glob_matchers(pattern: str) -> List[Tuple[re.Pattern[str], bool]]:
    compiled: List[Tuple[re.Pattern[str], bool]] = []
    for candidate in _expand_braces(pattern.strip()):
        if not candidate:
            continue
        norm = _normalize_glob_pattern(candidate)
        compiled.append((_glob_to_regex(norm), "/" in norm))
    return compiled


class GlobToolInput(BaseModel):
    path: str = Field(None, description="Directory to explore. Defaults to current directory.")  # type: ignore[assignment]
    pattern: str = Field(None, max_length=MAX_PATTERN_CHARACTERS, description="Optional glob pattern (e.g. '**/*.py', 'src/**/*.ts', '*.js') to filter results.")  # type: ignore[assignment]

class GlobTool(BaseAgenticTool):
    workspace_paths = {"path": True}
    name = "glob_tool"
    description = "Fast file pattern matching tool that works with any codebase size. Supports glob patterns like '**/*.js' or 'src/**/*.ts'. Returns matching file paths sorted by modification time. Use this tool when you need to find files by name patterns. When you are doing an open ended search that may require multiple rounds of globbing and grepping, use agent_tool instead."
    input_schema = GlobToolInput
    is_read_only = True
    risk_level = "low"

    def prompt(self) -> str:
        return (
            "Fast file pattern matching tool that works with any codebase size. "
            "Supports glob patterns like '**/*.js' or 'src/**/*.ts'. "
            "Returns matching file paths sorted by modification time. "
            "Use this tool when you need to find files by name patterns. "
            "When you are doing an open-ended search that may require multiple "
            "rounds of globbing and grepping, use agent_tool instead."
        )

    async def execute(self, path: Optional[str] = None, pattern: Optional[str] = None) -> str:
        base_path = Path(path or os.getcwd())

        if not base_path.exists() or not base_path.is_dir():
            return f"Error: '{base_path}' is not a valid directory path."

        # Ignore noisy heavy vendor/compiled directories
        ignore_dirs = {".git", "node_modules", "venv", "env", "__pycache__", ".idea", ".vscode", "dist", "build"}

        try:
            if pattern and pattern.strip():
                matchers = _compile_glob_matchers(pattern)
                matched_files: List[Tuple[float, str]] = []
                for root, dirs, files in os.walk(base_path):
                    dirs[:] = [d for d in dirs if d not in ignore_dirs]
                    rel_root = os.path.relpath(root, base_path)
                    if rel_root == ".":
                        rel_root = ""
                    for f in files:
                        rel_file = os.path.join(rel_root, f) if rel_root else f
                        rel_posix = rel_file.replace("\\", "/")
                        if any(regex.match(rel_posix if has_slash else f) or regex.match(rel_posix) for regex, has_slash in matchers):
                            full_file = os.path.join(root, f)
                            try:
                                mtime = os.path.getmtime(full_file)
                            except OSError:
                                mtime = 0.0
                            matched_files.append((mtime, rel_file))
                if not matched_files:
                    return "Directory is empty or no files matched the layout constraints."
                matched_files.sort(key=lambda item: (-item[0], item[1]))
                rendered = [f"   📄 {rel_file}" for _, rel_file in matched_files[:2000]]
                if len(matched_files) > 2000:
                    rendered.append("\n... [File list truncated at 2000 items. Narrow the glob pattern or sub-directory.] ...")
                return "\n".join(rendered)

            matches: List[str] = []
            for root, dirs, files in os.walk(base_path):
                dirs[:] = [d for d in dirs if d not in ignore_dirs]
                rel_root = os.path.relpath(root, base_path)
                if rel_root == ".":
                    rel_root = ""
                depth = rel_root.count(os.sep) if rel_root else 0
                if depth > 6:
                    continue
                if rel_root:
                    matches.append(f"📁 {rel_root}/")
                for f in files:
                    matches.append(f"   📄 {os.path.join(rel_root, f) if rel_root else f}")
                if len(matches) > 2000:
                    matches.append("\n... [Tree list truncated at 2000 items. Use a glob pattern or navigate to a specific sub-directory.] ...")
                    break

            if not matches:
                return "Directory is empty or no files matched the layout constraints."

            return "\n".join(matches)

        except Exception as e:
            return f"Error exploring local directory map: {str(e)}"
