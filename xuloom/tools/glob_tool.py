import fnmatch
import os
import re
from pathlib import Path
from typing import Any, List, Optional, Tuple
from pydantic import BaseModel, Field
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.result import ToolErrorText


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


class _GlobMatcher:
    """Small wildcard automaton: O(pattern length * path length), without regex backtracking."""

    def __init__(self, pattern: str):
        self.tokens: List[Tuple[str, Any]] = []
        flags = re.IGNORECASE if os.name == "nt" else 0
        i = 0
        while i < len(pattern):
            if pattern.startswith("**/", i):
                # Either skip the entire directory prefix or match through its final slash.
                self.tokens.extend([("skip", len(self.tokens) + 3), ("star", True), ("char", re.compile("/"))])
                i += 3
                continue
            if pattern[i] == "*":
                double = pattern.startswith("**", i)
                self.tokens.append(("star", double))
                i += 2 if double else 1
                continue
            if pattern[i] == "?":
                self.tokens.append(("char", re.compile("[^/]")))
                i += 1
                continue
            end = -1
            if pattern[i] == "[":
                cursor = i + 1
                if cursor < len(pattern) and pattern[cursor] == "!": cursor += 1
                if cursor < len(pattern) and pattern[cursor] == "]": cursor += 1
                end = pattern.find("]", cursor)
            fragment = pattern[i:end + 1] if end >= 0 else pattern[i]
            regex = fnmatch.translate(fragment) if end >= 0 else re.escape(fragment)
            self.tokens.append(("char", re.compile(regex, flags)))
            i = end + 1 if end >= 0 else i + 1

    def _closure(self, states):
        # All epsilon edges point forward, so one ordered pass is sufficient.
        for index, (kind, value) in enumerate(self.tokens):
            if index in states:
                if kind in {"star", "skip"}: states.add(index + 1)
                if kind == "skip": states.add(value)
        return states

    def match(self, path: str) -> bool:
        states = self._closure({0})
        for char in path:
            next_states = set()
            for index in states:
                if index == len(self.tokens): continue
                kind, value = self.tokens[index]
                if kind == "star" and (value or char != "/"):
                    next_states.add(index)
                elif kind == "char" and value.fullmatch(char):
                    next_states.add(index + 1)
            if not next_states: return False
            states = self._closure(next_states)
        return len(self.tokens) in states


def _compile_glob_matchers(pattern: str) -> List[Tuple[_GlobMatcher, bool]]:
    compiled = []
    for candidate in _expand_braces(pattern.strip()):
        if candidate:
            norm = _normalize_glob_pattern(candidate)
            compiled.append((_GlobMatcher(norm), "/" in norm))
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
        cooperative = not self.context.get("confined_sync_worker")
        if cooperative:
            import asyncio
        base_path = Path(path or os.getcwd())

        if not base_path.exists() or not base_path.is_dir():
            return ToolErrorText(f"Error: '{base_path}' is not a valid directory path.", error_code="invalid_arguments", execution_status="not_executed")

        # Ignore noisy heavy vendor/compiled directories
        ignore_dirs = {".git", "node_modules", "venv", "env", "__pycache__", ".idea", ".vscode", "dist", "build"}

        try:
            if pattern and pattern.strip():
                matchers = _compile_glob_matchers(pattern)
                matched_files: List[Tuple[float, str]] = []
                for root, dirs, files in os.walk(base_path):
                    if cooperative: await asyncio.sleep(0)
                    dirs[:] = [d for d in dirs if d not in ignore_dirs]
                    rel_root = os.path.relpath(root, base_path)
                    if rel_root == ".":
                        rel_root = ""
                    for number, f in enumerate(files):
                        if cooperative and number % 256 == 0: await asyncio.sleep(0)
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
                if cooperative: await asyncio.sleep(0)
                dirs[:] = [d for d in dirs if d not in ignore_dirs]
                rel_root = os.path.relpath(root, base_path)
                if rel_root == ".":
                    rel_root = ""
                depth = rel_root.count(os.sep) if rel_root else 0
                if depth > 6:
                    dirs[:] = []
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
            return ToolErrorText(f"Error exploring local directory map: {str(e)}")
