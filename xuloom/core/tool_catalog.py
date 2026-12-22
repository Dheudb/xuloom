"""Small model-facing projections; execution keeps the full native contracts."""
import copy

CORE_TOOLS = frozenset({"command_tool", "file_read_tool", "file_edit_tool", "file_write_tool", "tool_search_tool"})
DEFAULT_TOOLS = CORE_TOOLS | {"ask_user_question_tool", "grep_tool", "glob_tool"}
BRIEFS = {
    "command_tool": "Run shell text or literal argv. Wait for foreground exit by default; poll the same ID if running. Require completed + exit_code=0.",
    "file_read_tool": "Read files/images/PDFs. Text defaults to 2000 lines; follow returned pagination cursors.",
    "file_edit_tool": "Replace unique text in an already-read file.",
    "file_write_tool": "Create or overwrite a file; preserve existing work.",
    "tool_search_tool": "Find and activate tools for web search, skills, agents, plans, media or other tasks.",
    "grep_tool": "Search file contents with ripgrep regex; prefer this to shell grep/rg.",
    "glob_tool": "Find files by glob, newest first; omit pattern for a directory tree.",
    "ask_user_question_tool": "Ask the user for missing information or choices. Wait for their answer; never invent it.",
    "web_search_tool": "Search web; cite source URLs using [title](url).",
    "web_fetch_tool": "Read a web page; optionally focus extraction with prompt.",
    "spawn_agent": "Start a background subagent for an independent task; continue your work. Returns worker IDs.",
    "skill_tool": "Find and read enabled Skills or their text resources.",
}


# Short, complete descriptions for known built-in fields. None removes wording
# already conveyed by the name/schema. Keep native contracts and custom tools intact.
FIELD_BRIEFS = {
    "agent_tool": {"request_id": "Reuse for identical spawn retries. Changed arguments are rejected."},
    "ultra_prepare": {
        "task_type": "research for evidence, multi_path for distinct approaches, sequential for dependent steps.",
        "rationale": "Explain the approach in the user's language. For sequential work, explain dependencies.",
    },
    "notebook_tool": {"title": "Notebook title or filename. Saved as Markdown."},
    "browser_tool": {"action": "Use render for an image of a URL or a local HTML file."},
    "send_message_tool": {"to": "Team member name or '*' to broadcast to all active members."},
    "brief_tool": {
        "attachments": "Files to show the user. Paths may be absolute or relative to cwd.",
        "status": "Use normal for replies and proactive for unsolicited updates.",
    },
    "grep_tool": {
        "pattern": "Ripgrep regular expression.",
        "path": "File/directory; defaults to cwd.",
        "glob": "File glob, e.g. '*.{py,ts}'.",
        "output_mode": "content: lines (default); files_with_matches: paths; count: matches per file.",
        "-B": "Context lines before matches.", "-A": "Context lines after matches.",
        "-C": "Context lines on both sides; overrides -A/-B.",
        "-i": "Ignore case (default false).",
        "type": "Ripgrep file type, e.g. py, js, rust.",
        "head_limit": "Max output items (default 500).", "offset": "Skip N output items for pagination.",
        "multiline": "Match across lines; dot also matches newlines.",
    },
    "glob_tool": {"path": "Directory; defaults to cwd.", "pattern": "Glob, e.g. '**/*.py'; omit for tree."},
    "ask_user_question_tool": {
        "questions": "One object per question; put its answer choices in options.",
        "question": "Full question text; unique within this request.",
        "options": "Answer choices. Custom text is built in; omit an Other option.",
        "label": "Short answer label; unique within this question.",
        "description": None, "multiSelect": "Allow multiple answers.",
    },
    "web_search_tool": {"query": None, "max_results": None},
    "web_fetch_tool": {"url": None, "prompt": "Information to extract; omit for general content."},
    "spawn_agent": {
        "prompt": "Self-contained task, constraints and expected output.",
        "request_id": "Reuse this ID on retries to avoid duplicate workers.",
        "description": "Short task label.",
        "subagent_type": "Registered role; defaults to general-purpose.",
        "inherit_context": "Include parent history; otherwise supply context in prompt.",
        "count": "Only increase for explicitly requested independent repeats of the same task.",
    },
    "skill_tool": {
        "action": "list, search, read, resource.", "skill_name": "Exact enabled Skill name.",
        "query": "Search names/descriptions.", "resource_path": "For resource: path relative to the Skill directory.",
        "max_chars": "Inline threshold; larger text is archived for later reading.",
    },
}


def worker_catalog(engine, tools):
    """Apply the current delegation policy to both activated and discoverable tools."""
    if getattr(engine, "collaboration_mode", "") != "solo":
        return tools
    hidden = {"spawn_agent"}
    requested = engine.tool_context.get("_solo_management_session")
    if not getattr(engine, "subagent_registry", None) and not (requested and requested == engine.session_id):
        hidden.add("agent_tool")
    hidden.intersection_update(getattr(engine, "builtin_tool_names", ()))
    return {name: tool for name, tool in tools.items() if name not in hidden}


def visible(engine):
    effective = worker_catalog(engine, engine._get_effective_tools())
    if engine.tool_context.get("review_scope"):
        return effective
    builtin = getattr(engine, "builtin_tool_names", set())
    selected = DEFAULT_TOOLS | engine.activated_tools | engine.tool_context.get('role_declared_tools', frozenset())
    if engine.config.edition != 'core':
        selected = selected | {'web_search_tool', 'web_fetch_tool'}
    if getattr(engine, 'collaboration_mode', '') in {'auto', 'ultra'}:
        selected = selected | {'spawn_agent'}
    registry = engine.tool_context.get('skill_registry')
    if 'skill_tool' in effective and registry is not None and registry.active():
        selected = selected | {'skill_tool'}
    if getattr(engine, 'subagent_registry', None):
        selected = selected | {'agent_tool'}
    if getattr(engine, 'coordinator_mode', False):
        selected = selected | {'spawn_agent', 'agent_tool', 'plan_tool', 'todo_write_tool'}
    if engine.tool_context.get('team_member_name'):
        selected = selected | {'send_message_tool'}
    if getattr(engine, 'plan_manager', None) and engine.plan_manager.get_mode() == 'plan':
        selected = selected | {'plan_tool', 'exit_plan_mode'}
    from xuloom.agents.ultra_execution import available
    hidden = set() if available(engine) else {'ultra_answer', 'ultra_prepare'}
    return {name: tool for name, tool in effective.items() if name not in hidden and (name in selected or name not in builtin)}


# Only these built-ins have a static input model and no environment/role lookup.
# Never cache a plugin, MCP server, command interpreter, worker role or visibility.
_STATIC = frozenset({"file_read_tool", "file_write_tool", "file_edit_tool", "grep_tool",
                     "glob_tool", "tool_search_tool", "ask_user_question_tool", "web_search_tool",
                     "web_fetch_tool", "skill_tool"})


def model_definition(engine, key, tool):
    if key not in _STATIC or key not in engine.builtin_tool_names:
        return compact_definition(tool.get_tool_definition(), edition=engine.config.edition)
    cache = engine.tool_context.setdefault("_static_definitions", {})
    identity = (type(tool), tool.input_schema, engine.config.edition)
    if key not in cache or cache[key][0] != identity:
        cache[key] = identity, compact_definition(tool.get_tool_definition(), edition=engine.config.edition)
    # Adapters are allowed to adjust their copy of a request.
    return copy.deepcopy(cache[key][1])


def compact_definition(definition, *, edition=None):
    """Keep JSON types, references, required fields and all validation bounds."""
    field_briefs = FIELD_BRIEFS.get(definition.get("name"), {})

    def project(value, names=False):
        if isinstance(value, list):
            return [project(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            if not names and key in {"title", "examples"}:
                continue
            if not names and key == "description" and isinstance(item, str):
                text = " ".join(item.split())
                result[key] = text if len(text) <= 100 else text[:97].rstrip() + "..."
            elif names or key in {'properties', '$defs', 'definitions', 'patternProperties', 'items',
                    'additionalProperties', 'unevaluatedProperties', 'contains', 'propertyNames',
                    'not', 'if', 'then', 'else', 'allOf', 'anyOf', 'oneOf', 'prefixItems'}:
                result[key] = project(item, key in {'properties', '$defs', 'definitions', 'patternProperties'})
            else:
                result[key] = copy.deepcopy(item)
            if names and key in field_briefs and isinstance(result[key], dict):
                hint = field_briefs[key]
                if hint is None:
                    result[key].pop("description", None)
                else:
                    result[key]["description"] = hint
        return result
    result = copy.deepcopy(definition)
    result["input_schema"] = project(result.get("input_schema", {}))
    result["description"] = BRIEFS.get(result.get("name"), " ".join(result.get("description", "").split())[:160])
    if result.get("name") == "command_tool":
        from xuloom.utils.shell import shell_guidance
        result["description"] = shell_guidance(compact=True) + result["description"]
    if edition == "core" and result.get("name") == "tool_search_tool":
        result["description"] = "Find and activate local search, skills, ordinary subagents and explicit extension tools."
    if result.get("name") in CORE_TOOLS:
        hints = {"argv": "Literal executable/arguments; no shell interpolation.",
            "command": "Native shell text for pipelines/redirects/globs; use argv or stdin for multiline programs.",
            "action": "start runs a command; write sends stdin; poll/read/write/cancel require command_id.",
            "command_id": "ID returned by start; required for poll/read/write/cancel, never a subagent ID.",
            "wait_ms": "Omit/null: await foreground exit; 0: background; positive: wait capped at 120000ms per response.",
            "timeout_ms": "Total runtime deadline in ms; omit/null for none. Independent of wait_ms.",
            "stdin": "Exact UTF-8 input.",
            "pages": "PDF pages, e.g. 1-5; text offset/limit is within this selection. Keep pages when paging.", "limit": "Number of text lines, including extracted PDF text.",
            "offset": "Byte cursor." if result["name"] == "command_tool" else "1-based line; negative counts from end.",
            "char_offset": "0-based char cursor; excludes offset/limit.",
            "encoding": "Explicit text codec; default UTF-8. Does not rewrite the file.",
            "force": "Re-deliver already-read evidence, including after compaction.",
            "pdf_mode": "auto: native PDF or text; text: extraction; image: selected page images (max 10).",
            "activate": "Tool names to activate, optionally with search."}
        for field, spec in result["input_schema"].get("properties", {}).items():
            if field in hints:
                spec["description"] = hints[field]
            else:
                spec.pop("description", None)
    return result
