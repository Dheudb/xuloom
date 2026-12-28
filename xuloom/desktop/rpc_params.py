"""Validate control fields before RPC dispatch can open a writer or stop a turn."""

_REQUIRED_TEXT = {
    "agents.cancel": ("agentId",),
    "agents.read": ("name",),
    "skills.read": ("name",),
    "goal.control": ("action",),
    "goal.create": ("objective",),
    "schedule.add": ("prompt",),
    "schedule.control": ("id", "action"),
    "schedule.deliver": ("id",),
    "respond": ("requestId",),
    "browser.capture_result": ("requestId",),
    "mcp.install": ("id",),
    "mcp.remove": ("name",),
    "mcp.test": ("name",),
    "mcp.oauth.login": ("name",),
    "mcp.oauth.logout": ("name",),
    "permissions.set": ("mode",),
    "execution.set": ("mode",),
    "storage.mutate": ("action",),
}

_OPTIONAL_TEXT = {
    "prompt": ("text", "mode"),
    "initialize": ("permissionMode",),
    "mcp.market": ("query", "source", "cursor"),
    "goal.control": ("reason",),
}


def validate_controls(method: str, params: dict) -> None:
    for key in _REQUIRED_TEXT.get(method, ()):
        value = params.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{method} requires a nonempty {key}")
    for key in _OPTIONAL_TEXT.get(method, ()):
        if key in params and not isinstance(params[key], str):
            raise ValueError(f"{method} requires text for {key}")
    if method == "prompt":
        for key in ("skills", "attachments"):
            items = params.get(key, [])
            if not isinstance(items, list) or any(not isinstance(i, str) or not i for i in items):
                raise ValueError(f"Invalid {key} list")
    elif method == "goal.create":
        criteria = params.get("criteria")
        if not isinstance(criteria, list) or not criteria or any(
            not isinstance(c, str) or not c.strip() for c in criteria
        ):
            raise ValueError("A goal needs nonempty acceptance criteria")
    elif method == "goal.update" and not isinstance(params.get("resume", False), bool):
        raise ValueError("Goal resume must be a boolean")
