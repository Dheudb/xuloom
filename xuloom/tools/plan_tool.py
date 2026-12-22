from pydantic import BaseModel, Field
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.result import ToolErrorText


class PlanToolInput(BaseModel):
    action: str = Field(..., description="One of: read, write, append, clear.")
    content: str = Field(None, description="Plan content for write or append.")


class PlanTool(BaseAgenticTool):
    name = "plan_tool"
    description = (
        "Reads or updates the session plan file on disk. "
        "The plan file is a .md file that persists across turns. "
        "You can also use file_write_tool / file_edit_tool to edit the plan file directly."
    )
    input_schema = PlanToolInput
    risk_level = "medium"

    def is_read_only_call(self, action: str, content: str = None) -> bool:
        return action == "read"

    def build_permission_summary(self, action: str, content: str = None) -> str:
        preview = (content or "")[:160] + ("..." if content and len(content) > 160 else "")
        return (
            "Plan operation requested.\n"
            f"action: {action}\n"
            f"content_preview: {preview or '<empty>'}"
        )

    async def execute(self, action: str, content: str = None) -> str:
        plan_manager = self.context.get("plan_manager")
        if not plan_manager:
            return ToolErrorText("Error: Plan Manager is unavailable.", error_code="dependency_unavailable", execution_status="not_executed")

        if action == "read":
            current = plan_manager.get_plan()
            if not current:
                return f"Plan file is empty. Plan file path: {plan_manager.plan_file_path}"
            return f"Plan file path: {plan_manager.plan_file_path}\n\n{current}"
        if action == "write":
            if content is None:
                return ToolErrorText("Error: content is required for write.", error_code="invalid_arguments", execution_status="not_executed")
            plan_manager.write_plan(content)
            return f"Plan written to {plan_manager.plan_file_path}"
        if action == "append":
            if content is None:
                return ToolErrorText("Error: content is required for append.", error_code="invalid_arguments", execution_status="not_executed")
            plan_manager.append_plan(content)
            return f"Plan appended to {plan_manager.plan_file_path}"
        if action == "clear":
            plan_manager.clear_plan()
            return "Plan file cleared."
        return ToolErrorText(f"Error: Unsupported plan action '{action}'.", error_code="invalid_arguments", execution_status="not_executed")
