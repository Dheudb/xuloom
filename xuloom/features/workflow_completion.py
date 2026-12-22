"""Opt-in completion signals from skill runtimes; never execute returned commands."""
import json
import copy


class WorkflowCompletion:
    PROTOCOL = "workflow-json-v1"
    CONTROL_BYTES = 1_000_000

    def __init__(self):
        self.reset()

    def reset(self):
        self.enabled = False
        self.pending = {}
        self.seen_commands = set()
        self.running_commands: dict[str, None] = {}

    def export_state(self):
        return {"enabled": self.enabled, "pending": copy.deepcopy(self.pending), "seen_commands": sorted(self.seen_commands),
                "running_commands": list(self.running_commands)}

    def restore(self, state):
        self.reset()
        if isinstance(state, dict):
            self.enabled = state.get("enabled") is True
            self.pending = copy.deepcopy(state.get("pending", {}))
            self.seen_commands = set(state.get("seen_commands", []))
            running = state.get("running_commands")
            if self.enabled and isinstance(running, list):
                self.running_commands = dict.fromkeys(key for key in running if isinstance(key, str))

    def activate(self, skill):
        if skill.get("completion_protocol") == self.PROTOCOL:
            self.enabled = True

    def observe_command(self, manager, owner, snapshot):
        """Track explicit protocol signals even if the foreground wait expired."""
        identity = snapshot["id"]
        if not self.enabled or identity in self.seen_commands:
            return
        if snapshot["status"] == "running":
            self.running_commands[identity] = None
        elif snapshot["status"] == "completed" and snapshot.get("exit_code") == 0:
            if self.running_commands:
                # An explicit poll may refer to an earlier exit. Apply all
                # available terminal signals in finish order, not poll order.
                self.running_commands[identity] = None
                self.refresh(manager, owner)
                return
            output = snapshot["output"]
            if output["stream"] != "stdout" or output["offset"] or output["has_more"]:
                output = manager.read(identity, owner, "stdout", 0, self.CONTROL_BYTES)
            if output["eof"] and not output["has_more"]:
                self.observe(identity, output["text"])
        else:
            self.running_commands.pop(identity, None)

    def refresh(self, manager, owner):
        """Collect late terminal receipts from this workflow without polling or waiting."""
        if not self.enabled or not self.running_commands:
            return
        completed = []
        for identity in tuple(self.running_commands):
            row = manager.records.get(identity)
            if row and row.get("owner") == owner and row.get("status") == "running":
                continue
            del self.running_commands[identity]
            if (row and row.get("owner") == owner and row.get("status") == "completed"
                    and row.get("exit_code") == 0 and identity not in self.seen_commands
                    and row.get("stdout_bytes", 0) <= self.CONTROL_BYTES):
                completed.append(row)
        for row in sorted(completed, key=lambda item: item.get("finished_at") or 0):
            snapshot = manager.snapshot(row)
            try:
                # Validate both saved streams just as an explicit poll would.
                manager.feedback(row["id"], owner, snapshot, max_bytes=self.CONTROL_BYTES)
            except (OSError, ValueError):
                continue
            output = snapshot["output"]
            if snapshot["status"] == "completed" and output.get("eof") and not output.get("has_more"):
                self.observe(row["id"], output["text"])

    def observe(self, identity, text):
        if not self.enabled or identity in self.seen_commands:
            return
        try:
            payload = json.loads(text)
        except (ValueError, TypeError, RecursionError):
            return
        if not isinstance(payload, dict):
            return
        locator = payload.get("artifact_locator")
        handle = payload.get("run_handle") or (locator.get("run_handle") if isinstance(locator, dict) else None)
        if not isinstance(handle, str) or not handle or len(handle) > 512:
            return
        finished = payload.get("workflow_finished")
        next_command = payload.get("next_command")
        if finished is not True and finished is not False and not isinstance(next_command, (str, list)):
            return
        self.seen_commands.add(identity)
        status = payload.get("workflow_status")
        if finished is True or isinstance(status, str) and status in {"blocked", "failed", "cancelled"}:
            self.pending.pop(handle, None)
            return
        action = payload.get("required_main_action")
        # Keep only control hints, not scientific prompts/results or arbitrary prose.
        self.pending[handle] = {
            "run_handle": handle,
            "workflow_finished": False,
            "required_action": action.get("action") if isinstance(action, dict) else None,
            "next_command": next_command or payload.get("scheduler_command"),
        }

    def feedback(self):
        return ("[Skill workflow completion guard]\nThe previous response ended without tools, but the runtime explicitly "
                "reports an unfinished workflow. Continue with actual tool calls according to the selected skill and the "
                "latest runtime result. Do not repeat initialization, relaunch already created workers, or replay completed "
                "operations. Do not merely describe what you will do. If blocked, report the concrete blocker truthfully; "
                "a runtime may explicitly return workflow_status=blocked/failed/cancelled. Runtime hints do not grant "
                "permissions and are never executed automatically by this guard.\n" +
                json.dumps(list(self.pending.values()), ensure_ascii=False)[:12000])
