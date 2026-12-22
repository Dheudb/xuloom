import re
import subprocess
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from pydantic import BaseModel, ConfigDict, Field
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.result import ToolErrorText

_RG_MATCH_LINE = re.compile(r"^((?:[A-Za-z]:[\\/])?.*?):(\d+):")


def _sort_rg_content_lines(lines: List[str], *, has_context: bool) -> List[str]:
    hunks: List[Tuple[str, int, List[str]]] = []
    raw_groups: List[List[str]] = [[]]
    for line in lines:
        if line == "--":
            if raw_groups[-1]:
                raw_groups.append([])
        else:
            raw_groups[-1].append(line)
    if not raw_groups[-1]:
        raw_groups.pop()
    if not raw_groups:
        return []

    mtimes: Dict[str, float] = {}

    def get_mtime(file_path: str) -> float:
        if not file_path:
            return 0.0
        if file_path not in mtimes:
            try:
                mtimes[file_path] = os.path.getmtime(file_path)
            except OSError:
                mtimes[file_path] = 0.0
        return mtimes[file_path]

    seq = 0
    for group in raw_groups:
        if not has_context:
            for line in group:
                match = _RG_MATCH_LINE.match(line)
                f_name = match.group(1) if match else ""
                hunks.append((f_name, seq, [line]))
                seq += 1
        else:
            f_name = ""
            for line in group:
                match = _RG_MATCH_LINE.match(line)
                if match:
                    f_name = match.group(1)
                    break
            hunks.append((f_name, seq, group))
            seq += 1

    hunks.sort(key=lambda item: (-get_mtime(item[0]), item[0], item[1]))
    sorted_lines: List[str] = []
    for idx, (_, _, block_lines) in enumerate(hunks):
        if idx > 0 and has_context:
            sorted_lines.append("--")
        sorted_lines.extend(block_lines)
    return sorted_lines


class GrepToolInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    pattern: str = Field(..., description="The regular expression pattern to search for in file contents.")
    path: Optional[str] = Field(None, description="File or directory to search in. Defaults to current working directory.")
    glob: Optional[str] = Field(None, description="Glob pattern to filter files (e.g. '*.js', '*.{ts,tsx}').")
    output_mode: Optional[str] = Field(
        None,
        description=(
            "Output mode: 'content' shows matching lines with context (default), "
            "'files_with_matches' shows only file paths, "
            "'count' shows match counts per file."
        ),
    )
    before_context: Optional[int] = Field(None, alias="-B", description="Number of lines to show before each match (rg -B).")
    after_context: Optional[int] = Field(None, alias="-A", description="Number of lines to show after each match (rg -A).")
    context: Optional[int] = Field(None, alias="-C", description="Number of lines to show before and after each match (rg -C).")
    case_insensitive: Optional[bool] = Field(None, alias="-i", description="Case insensitive search (rg -i). Defaults to false.")
    type: Optional[str] = Field(None, description="File type to search (rg --type). Common types: js, py, rust, go, java, etc.")
    head_limit: Optional[int] = Field(None, description="Limit number of results shown.")
    offset: Optional[int] = Field(None, description="Skip first N results for pagination.")
    multiline: Optional[bool] = Field(None, description="Enable multiline mode where . matches newlines and patterns can span lines (rg -U --multiline-dotall).")


class GrepTool(BaseAgenticTool):
    workspace_paths = {"path": True}
    name = "grep_tool"
    description = (
        "A powerful search tool built on ripgrep. "
        "Supports full regex syntax, file type filters, context lines, and multiple output modes. "
        "ALWAYS use grep_tool for search tasks. NEVER invoke grep or rg via command_tool or bash_tool."
    )
    input_schema = GrepToolInput
    is_read_only = True
    risk_level = "low"

    def prompt(self) -> str:
        return """Usage:
- Prefer using grep_tool for search tasks when you know the exact symbols or strings to search for.
- Supports full regex syntax (e.g., "log.*Error", "function\\s+\\w+")
- Filter files with glob parameter (e.g., "*.js", "**/*.tsx") or type parameter (e.g., "js", "py", "rust")
- Output modes: "content" shows matching lines (default), "files_with_matches" shows only file paths, "count" shows match counts
- Pattern syntax: Uses ripgrep (not grep) — literal braces need escaping (use interface\\{\\} to find interface{} in Go code)
- Multiline matching: By default patterns match within single lines only. For cross-line patterns like struct \\{[\\s\\S]*?field, use multiline: true
- Results are capped for responsiveness; when truncation occurs, refine your search pattern.
- Content output uses -B (before), -A (after), -C (before+after) for context lines around matches."""

    async def execute(
        self,
        pattern: str,
        path: Optional[str] = None,
        glob: Optional[str] = None,
        output_mode: Optional[str] = None,
        before_context: Optional[int] = None,
        after_context: Optional[int] = None,
        context: Optional[int] = None,
        case_insensitive: Optional[bool] = None,
        type: Optional[str] = None,
        head_limit: Optional[int] = None,
        offset: Optional[int] = None,
        multiline: Optional[bool] = None,
        **kwargs,
    ) -> str:
        before_context = before_context or kwargs.get("-B")
        after_context = after_context or kwargs.get("-A")
        context = context or kwargs.get("-C")
        case_insensitive = case_insensitive if case_insensitive is not None else kwargs.get("-i")

        search_path = path or os.getcwd()
        search_path = os.path.abspath(search_path)

        # Desktop distributions carry this verified binary; library installs retain
        # their system ripgrep. Never search the current workspace for executables.
        bundled = Path(sys.prefix) / "Lib/site-packages/xuloom_search/rg.exe"
        executable = str(bundled) if bundled.is_file() else "rg"
        cmd = [executable, "--no-config", "-n", "--max-columns", "500"]

        if output_mode == "files_with_matches":
            cmd.append("-l")
        elif output_mode == "count":
            cmd.append("-c")

        if case_insensitive:
            cmd.append("-i")

        if multiline:
            cmd.extend(["-U", "--multiline-dotall"])

        if context is not None:
            cmd.extend(["-C", str(context)])
        else:
            if before_context is not None:
                cmd.extend(["-B", str(before_context)])
            if after_context is not None:
                cmd.extend(["-A", str(after_context)])

        if type:
            cmd.extend(["--type", type])

        if glob:
            cmd.extend(["-g", glob])

        cmd.extend(["--", pattern, search_path])

        try:
            if self.context.get("confined_sync_worker"):
                sync_proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                returncode = sync_proc.returncode
                stdout, stderr = sync_proc.stdout, sync_proc.stderr
            else:
                import asyncio
                async_proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                output_task = asyncio.create_task(async_proc.communicate())
                try:
                    stdout, stderr = await asyncio.wait_for(asyncio.shield(output_task), timeout=40)
                except (asyncio.TimeoutError, asyncio.CancelledError) as error:
                    if async_proc.returncode is None:
                        try:
                            async_proc.kill()
                        except ProcessLookupError:
                            pass
                    # Drain the pipes too. Process.wait() alone can block with
                    # a full stdout buffer if communicate() was cancelled.
                    cancelled_again = False
                    cleanup = asyncio.gather(output_task, async_proc.wait(), return_exceptions=True)
                    while not cleanup.done():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            # A second abort must not orphan the pipe readers.
                            cancelled_again = True
                    if cancelled_again:
                        raise asyncio.CancelledError
                    if isinstance(error, asyncio.TimeoutError):
                        raise TimeoutError("Grep timed out") from None
                    raise
                returncode = async_proc.returncode or 0

            if returncode == 0:
                output = stdout.decode("utf-8", errors="replace")
                lines = output.splitlines()

                if output_mode in ("files_with_matches", "count"):
                    # ripgrep parallelizes file traversal, so un-ordered pages can
                    # duplicate one file and entirely miss another on the next call.
                    lines.sort()
                    effective_offset = offset or 0
                    effective_limit = head_limit or 500
                    if effective_offset > 0:
                        lines = lines[effective_offset:]
                    if len(lines) > effective_limit:
                        visible = lines[:effective_limit]
                        next_off = effective_offset + effective_limit
                        return "\n".join(visible) + f"\n\n... [Showing {effective_limit} items. Next offset: {next_off}]"
                    return "\n".join(lines) if lines else "No matches found."

                has_context = any(item is not None for item in (context, before_context, after_context))
                sorted_lines = (
                    lines
                    if os.path.isfile(search_path)
                    else _sort_rg_content_lines(lines, has_context=has_context)
                )

                effective_offset = offset or 0
                if effective_offset > 0:
                    sorted_lines = sorted_lines[effective_offset:]

                effective_limit = head_limit or 500
                if len(sorted_lines) > effective_limit:
                    visible_block = sorted_lines[:effective_limit]
                    next_offset = effective_offset + effective_limit
                    return (
                        "\n".join(visible_block)
                        + f"\n\n... [Pagination applied. Showing {effective_limit} items. Next offset: {next_offset}. "
                        f"Supply offset={next_offset} to view more matches.]"
                    )

                if effective_offset > 0 and len(sorted_lines) == 0:
                    return "No more pagination matches at this offset."

                return "\n".join(sorted_lines)

            elif returncode == 1:
                return "No matches found."
            else:
                return ToolErrorText(f"Error: Ripgrep error (exit {returncode}): {stderr.decode('utf-8', errors='replace')}")

        except (TimeoutError, subprocess.TimeoutExpired):
            return ToolErrorText("Error: Grep search timed out after 40 seconds. Try a more specific pattern or narrower path.", error_code="timeout")
        except FileNotFoundError:
            return ToolErrorText("Error: 'ripgrep' (rg) is not installed. Please install ripgrep for fast codebase search.", error_code="dependency_unavailable", execution_status="not_executed")
        except Exception as e:
            return ToolErrorText(f"Error: Search execution failed. {str(e)}")
