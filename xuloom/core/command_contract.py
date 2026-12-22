"""Wire projections for one command executor. No dispatch, ownership or permission state here."""

from __future__ import annotations

from xuloom.utils.shell import shell_guidance, shell_kind

_TASKS = {
    "TaskOutput": (
        "poll",
        ("command_id", "wait_ms", "stream", "offset", "max_bytes"),
        "Wait for an owned command or page its output. Success requires completed and exit_code=0.",
    ),
    "TaskInput": ("write", ("command_id", "stdin", "eof", "wait_ms"), "Send UTF-8 stdin to an owned command with open input. Set eof to close."),
    "TaskStop": ("cancel", ("command_id",), "Stop only the specified owned command tree."),
    "TaskList": ("list", (), "List this agent's command IDs and status."),
}
TASK_NAMES = tuple(_TASKS)
_ACTIONS = {action: name for name, (action, _, _) in _TASKS.items()}
_ACTIONS["read"] = "TaskOutput"


def _isolated(engine):
    return bool(getattr(getattr(engine, "execution_sandbox", None), "enabled", False))


def shell_name(engine=None) -> str:
    return shell_kind(isolated=_isolated(engine))


def _advanced(engine):
    # A command-only role must not depend on a hidden discovery tool.
    return "command_tool" in engine.activated_tools or "tool_search_tool" not in engine._get_effective_tools()


def task_names(engine) -> tuple[str, ...]:
    """A single owner-bound receipt makes follow-up calls available until session change."""
    if _advanced(engine):
        return TASK_NAMES
    context = engine.tool_context
    manager = context.get("command_sessions")
    if context.get("agent_id") in getattr(manager, "restored_owners", ()):
        return TASK_NAMES
    row = manager and manager.records.get(context.get("_command_task_receipt"))
    return TASK_NAMES if row and row["owner"] == context["agent_id"] else ()


def _definition(name, description, fields, required):
    return {
        "name": name,
        "description": description,
        "input_schema": {"type": "object", "properties": fields, "additionalProperties": False, "required": required},
    }


def definitions(engine, definition: dict) -> list[dict]:
    """Build small shell/task views from the compact native schema, without changing it."""
    native = definition["input_schema"]["properties"]
    name = shell_name(engine)
    advanced = _advanced(engine)
    fields = {
        "command": {"type": "string", "minLength": 1, "description": "Shell text. Use argv or stdin for literal multiline programs."},
        "timeout": {"type": "integer", "minimum": 1, "description": "Process deadline in milliseconds. Omit for no deadline."},
        "run_in_background": {"type": "boolean", "default": False},
    }
    description = (
        shell_guidance(compact=True, isolated=_isolated(engine))
        + "Wait for foreground exit by default. If running, reuse id as command_id. Never restart to wait. "
    )
    if advanced:
        for key in ("argv", "cwd", "stdin", "keep_stdin_open", "wait_ms", "stream", "offset", "max_bytes"):
            fields[key] = native[key]
        fields["action"] = {"type": "string", "enum": ["start", "capabilities"], "default": "start"}
        description += "Start with exactly one of command or argv. Omit run_in_background when setting wait_ms."
    else:
        description += "Activate this tool for argv, stdin and advanced options."
    views = [_definition(name, description, fields, [] if advanced else ["command"])]
    for alias in task_names(engine):
        _, keys, hint = _TASKS[alias]
        props = {key: native[key] for key in keys}
        if "command_id" in props:
            props["command_id"] = {"type": "string", "minLength": 1, "description": "Owned command id, never a PID or agent ID."}
        if "wait_ms" in props:
            props["wait_ms"] = {**props["wait_ms"], "description": "Response wait only (ms). 0 checks now. Omit to await exit unless stdin is open."}
        if "max_bytes" in props:
            props["max_bytes"] = {**props["max_bytes"], "description": "Output page in bytes, not tokens."}
        views.append(_definition(alias, hint, props, ["command_id"] if keys else []))
    return views


def normalize(name: str, payload: dict, engine=None) -> dict:
    """Translate an already resolved model call. CommandInput still validates before approval."""
    args = dict(payload)
    if name in _TASKS:
        action, keys, _ = _TASKS[name]
        if args.keys() - set(keys) - {"__xuloom_continuation"}:
            raise ValueError(f"{name} accepts only: {', '.join(keys) or 'no arguments'}.")
        if name == "TaskInput" and not args.get("stdin") and args.get("eof") is not True:
            raise ValueError("TaskInput requires stdin or eof=true.")
        return {"action": action, **args}
    if name != "command_tool":
        if name != shell_name(engine):
            raise ValueError("Unrecognized shell name.")
        if args.get("action") == "capabilities" and args.keys() - {"action", "__xuloom_continuation"}:
            raise ValueError("The capabilities action does not run a command or accept extra arguments.")
        if "command_id" in args or "eof" in args or args.get("action", "start") not in ("start", "capabilities"):
            raise ValueError("Use the declared task tools for an existing command.")
    if "timeout" in args:
        if type(args["timeout"]) is not int or "timeout_ms" in args or args.get("action", "start") != "start":
            raise ValueError("Specify one process deadline only when starting a command.")
        args["timeout_ms"] = args.pop("timeout")
    if "run_in_background" in args:
        background = args.pop("run_in_background")
        if type(background) is not bool or args.get("action", "start") != "start" or args.get("wait_ms") is not None:
            raise ValueError("Use boolean run_in_background only on start, independently of wait_ms.")
        if background:
            args["wait_ms"] = 0
    return args


def project(payload: dict, engine=None) -> tuple[str, dict]:
    """Convert only the outbound history view. A read is an immediate poll."""
    args = dict(payload)
    action = args.pop("action", "start")
    if isinstance(action, str) and action in _ACTIONS:
        name = _ACTIONS[action]
        if action == "read":
            args["wait_ms"] = 0
        return name, args
    if action == "capabilities":
        return shell_name(engine), dict(payload)
    if action != "start" or "timeout" in args or "run_in_background" in args:
        return "command_tool", dict(payload)
    if "timeout_ms" in args:
        deadline = args.pop("timeout_ms")
        if deadline is not None:
            args["timeout"] = deadline
    if type(args.get("wait_ms")) is int and args["wait_ms"] == 0:
        args.pop("wait_ms")
        args["run_in_background"] = True
    return shell_name(engine), args
