from pydantic import BaseModel, Field
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.result import ToolErrorText
from xuloom.context.tool_results import build_tool_result

class SandboxToolInput(BaseModel):
    action: str = Field(..., description="'create', 'merge', 'abort', or 'status'")
    branch_name: str = Field(None, description="Only required for 'create' action. A short descriptive branch name like 'refactor_utils'")

class SandboxTool(BaseAgenticTool):
    name = "sandbox_tool"
    description = "Create workspace isolation using a Git worktree or directory copy; merge or discard its file changes. This does not isolate processes, network access or host files and is not an OS security sandbox."
    input_schema = SandboxToolInput
    risk_level = "high"

    def build_permission_summary(self, action: str, branch_name: str = None) -> str:
        return (
            "Sandbox lifecycle action requested.\n"
            f"action: {action}\n"
            f"branch_name: {branch_name or '<none>'}"
        )
    
    async def execute(self, action: str, branch_name: str = None) -> dict:
        sandbox = self.context.get("sandbox_manager")
        metadata = {"action": action, "branch_name": branch_name or ""}
        if not sandbox:
            return build_tool_result(
                ok=False, is_error=True, content="Sandbox Engine is disabled.",
                metadata={**metadata, "code": "dependency_unavailable", "executed": False},
            )
        if action == "status":
            status = sandbox.get_status()
            return build_tool_result(
                ok=True, is_error=False,
                content="Sandbox status retrieved." if status.get("active") else "No active sandbox.",
                metadata={"action": action, "sandbox_status": status},
            )

        if action == "create":
            if not branch_name:
                return build_tool_result(
                    ok=False, is_error=True, content="branch_name is required to spawn a sandbox.",
                    metadata={"action": action, "code": "invalid_arguments", "executed": False},
                )
            result = sandbox.create_sandbox(branch_name)
        elif action == "merge":
            result = sandbox.merge_sandbox()
        elif action == "abort":
            result = sandbox.abort_sandbox()
        else:
            return build_tool_result(
                ok=False, is_error=True, content=f"Unknown action '{action}'",
                metadata={**metadata, "code": "invalid_arguments", "executed": False},
            )

        metadata = {"action": action, "active_sandbox": sandbox.export_state()}
        if action == "create":
            metadata["branch_name"] = branch_name
        if isinstance(result, ToolErrorText):
            receipt = result.outcome.as_legacy()
            receipt["metadata"].update(metadata)
            return receipt
        return build_tool_result(ok=True, is_error=False, content=result, metadata=metadata)
