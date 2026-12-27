"""One request-scoped vocabulary. Only internal IDs cross the permission boundary."""
from __future__ import annotations

import copy
import hashlib
import re
import sys
from collections import defaultdict
from types import SimpleNamespace

from xuloom.core import command_contract as commands
from xuloom.core.tool_catalog import visible, worker_catalog

PREFERRED = {
    "file_read_tool": "Read", "file_write_tool": "Write", "file_edit_tool": "Edit",
    "grep_tool": "Grep", "glob_tool": "Glob", "web_search_tool": "WebSearch",
    "web_fetch_tool": "WebFetch", "tool_search_tool": "ToolSearch",
    "ask_user_question_tool": "AskUserQuestion", "spawn_agent": "Agent",
    "todo_write_tool": "TodoWrite", "skill_tool": "Skill", "send_message_tool": "SendMessage",
    "agent_tool": "ManageAgent", "bash_tool": "RunBash", "brief_tool": "Brief",
    "browser_tool": "Browser", "chat_read_tool": "ChatRead", "enter_plan_mode": "EnterPlan",
    "exit_plan_mode": "ExitPlan", "goal_report_tool": "GoalReport", "notebook_tool": "Notebook",
    "notebook_edit_tool": "NotebookEdit", "plan_tool": "Plan", "repl_tool": "REPL",
    "sandbox_tool": "Sandbox", "schedule_tool": "Schedule", "task_create_tool": "JobStart",
    "task_status_tool": "JobStatus", "task_read_tool": "JobRead", "task_kill_tool": "JobStop",
    "task_list_tool": "JobList", "team_create_tool": "TeamCreate", "team_delete_tool": "TeamDelete",
    "lsp_tool": "LSP", "media_tool": "Media", "computer_use_tool": "Computer",
    "tool_sequence": "Sequence", "ultra_answer": "UltraAnswer", "ultra_prepare": "UltraPrepare",
}
COMPAT = {
    "command_tool": ("commandTool", "CommandTool"),
    "file_read_tool": ("read", "read_file", "read_file_tool", "FileReadTool"),
    "file_write_tool": ("write", "write_file", "write_file_tool", "FileWriteTool"),
    "file_edit_tool": ("edit", "edit_file", "edit_file_tool", "FileEditTool"),
    "grep_tool": ("grep",), "glob_tool": ("glob",), "web_search_tool": ("web_search",),
    "web_fetch_tool": ("web_fetch",), "tool_search_tool": ("tool_search",),
    "ask_user_question_tool": ("ask_user_question",), "todo_write_tool": ("todo_write",),
    "send_message_tool": ("send_message",), "skill_tool": ("skill",),
}
_COMMAND = "command_tool"
# Optional modules can be absent in Core. Grant their names only to the
# shipped implementation already loaded by the host, without importing it.
_OPTIONAL = {
    "lsp_tool": ("xuloom.tools.lsp_tool", "LspTool"),
    "media_tool": ("xuloom.media.tool", "MediaTool"),
    "computer_use_tool": ("xuloom.computer_use.tool", "ComputerUseTool"),
}


class Vocabulary:
    def __init__(self, engine, tools, *, catalog=False):
        self.engine = engine
        self.tools = tools
        self.names = {}
        self.lookup = {}
        self.signatures = []
        self.tasks = set()
        self.preferred = {**PREFERRED, _COMMAND: commands.shell_name(engine)}
        self.first_party = engine.builtin_tool_names.union(
            key for key, (module, cls) in _OPTIONAL.items()
            if key in tools and type(tools[key]) is getattr(sys.modules.get(module), cls, None)
        )
        # Reserve names even when a role hides a built-in. A plugin should never
        # silently inherit a familiar name after a permission or model change.
        owners = defaultdict(set)
        for key, label in self.preferred.items():
            for spelling in (key, label, *COMPAT.get(key, ())):
                owners[spelling.casefold()].add(key)
        # A restored session can move between hosts with different shells.
        for name in (*commands.TASK_NAMES, "PowerShell", "Bash", "Cmd", "Sh", "Shell"):
            owners[name.casefold()].add(_COMMAND)
        # A discoverable extension must have the same spelling before and
        # after activation. Reserve its name without adding it to lookup.
        candidates = tools
        if not catalog and "tool_search_tool" in tools:
            candidates = tools.keys() | _discoverable(engine).keys()
        for key in candidates:
            owners[key.casefold()].add(key)

        def unique(label):
            return len(owners[label.casefold()]) == 1

        for key in tools:
            builtin = key in self.first_party
            label = self.preferred.get(key, key) if builtin else key
            if not unique(label):
                label = key
            if not unique(label) or (not builtin and key in self.preferred):
                suffix = hashlib.sha256(key.encode()).hexdigest()[:12]
                label = f"ext_{key[:42]}_{suffix}"
                while label.casefold() in owners:
                    label = "ext_" + hashlib.sha256(label.encode()).hexdigest()[:32]
                owners[label.casefold()].add(key)
            self.names[key] = label
            self.lookup[label] = key
            if builtin:
                for alias in (key, *COMPAT.get(key, ())):
                    if unique(alias):
                        self.lookup[alias] = key
        if _COMMAND in tools and _COMMAND in self.first_party and self.names[_COMMAND] == self.preferred[_COMMAND]:
            for name in commands.task_names(engine):
                if unique(name):
                    self.lookup[name] = _COMMAND
                    self.tasks.add(name)

    def prose(self, text):
        """For harness-authored instructions only, never arbitrary outputs or user text."""
        def replace(match):
            name = match[0]
            return self.names.get(name, name) if name in self.first_party else name
        return re.sub(r"\b[a-z][a-z0-9_]*\b", replace, text)

    def translate(self, name, payload, *, outbound=False):
        if outbound:
            key = name
            label = self.names.get(key, key)
            if key == _COMMAND and key in self.names and key in self.engine.builtin_tool_names and label != key:
                candidate, args = commands.project(payload, self.engine)
                if candidate in self.tasks or candidate == label:
                    label, payload = candidate, args
        else:
            key = self.lookup.get(name)
            if key is None:
                raise LookupError(name)
            label = key
            if key == _COMMAND and key in self.engine.builtin_tool_names and name not in (_COMMAND, *COMPAT[_COMMAND]):
                payload = commands.normalize(name, payload, self.engine)
        # Translate only schema-defined call positions. Never rewrite strings,
        # arbitrary dictionaries, guards or argument values containing tool names.
        nodes = payload.get("__xuloom_continuation")
        groups = [nodes.get("nodes")] if isinstance(nodes, dict) else []
        if key == "tool_sequence":
            groups.append(payload.get("steps"))
        for group in groups:
            if not isinstance(group, list):
                continue
            for item in group:
                if not isinstance(item, dict) or not isinstance(item.get("tool"), str) or not isinstance(item.get("arguments"), dict):
                    continue
                nested = item["tool"] if outbound else self.lookup.get(item["tool"])
                if "__xuloom_continuation" in item["arguments"] or nested == "tool_sequence":
                    if not outbound:
                        raise ValueError("Recursive literal actions are unavailable.")
                    continue
                item["tool"], item["arguments"] = self.translate(item["tool"], item["arguments"], outbound=outbound)
        return label, payload


def current(engine):
    return engine.tool_context.get("_wire_tools") or Vocabulary(engine, visible(engine))


def resolve_name(engine, name):
    view = current(engine)
    target = view.lookup.get(name)
    if target is not None and engine._get_effective_tools().get(target) is view.tools[target]:
        return target
    return None


def normalize_call(engine, block):
    """Normalize before scheduling, preserving the raw request name for audit."""
    mapping = isinstance(block, dict)
    data = dict(block) if mapping else vars(block).copy()
    name = data["name"]
    view = current(engine)
    target = resolve_name(engine, name)
    if target is None:
        data["_unavailable"] = True
    else:
        if target != name:
            data["requested_name"] = name
        data["name"] = target
        if name != view.names[target] and name not in view.tasks:
            data["_alias_hit"] = True
        try:
            _, data["input"] = view.translate(name, copy.deepcopy(data.get("input") or {}))
        except LookupError:
            data["_contract_error"] = "A nested tool is unavailable. Use only declared tools."
        except ValueError as error:
            data["_contract_error"] = str(error)
    return data if mapping else SimpleNamespace(**data)


def correction(engine, requested):
    view = current(engine)
    choices = ", ".join(sig for label, sig in view.signatures if resolve_name(engine, label))
    return (f"Tool '{requested}' is unavailable or ambiguous. This call was not executed. "
            f"Correct only this call using an exact declared signature: {choices or 'none available'}.")


def _discoverable(engine):
    active = engine._get_effective_tools()
    latent = engine.latent_tools
    allowed = engine.tool_context.get("activate_tool_filter")
    tools = {key: tool for key, tool in {**active, **latent}.items() if key not in engine.config.disabled_tools}
    if allowed:
        tools = {key: tool for key, tool in tools.items() if allowed(key, tool)}
    if engine.get_mode() == "plan":
        tools = {key: tool for key, tool in tools.items() if key not in engine.PLAN_MODE_BLOCKED_TOOLS}
    if engine.execution_sandbox.enabled:
        from xuloom.security.execution import FILE_TOOLS, CONTROL_TOOLS, PROCESS_TOOLS
        allowed_names = FILE_TOOLS | CONTROL_TOOLS | PROCESS_TOOLS
        tools = {key: tool for key, tool in tools.items() if key in allowed_names}
    return worker_catalog(engine, tools)


def discovery(engine):
    return Vocabulary(engine, _discoverable(engine), catalog=True)
