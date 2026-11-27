"""Built-ins are imported only when the selected edition actually installs them."""
from importlib import import_module
from xuloom.editions import profile

__all__ = ["default_tools", "LATENT_TOOL_NAMES"]

LATENT_TOOL_NAMES = frozenset({
    'brief_tool',
    'browser_tool',
    'chat_read_tool',
    'goal_report_tool',
    'notebook_edit_tool',
    'notebook_tool',
    'repl_tool',
    'sandbox_tool',
    'schedule_tool',
    'send_message_tool',
    'task_create_tool',
    'task_kill_tool',
    'task_list_tool',
    'task_read_tool',
    'task_status_tool',
    'team_create_tool',
    'team_delete_tool',
    'tool_sequence',
})

_TOOL_TYPES = [
    ('bash_tool', 'xuloom.tools.bash_tool', 'BashTool'),
    ('command_tool', 'xuloom.tools.command_tool', 'CommandTool'),
    ('chat_read_tool', 'xuloom.tools.chat_read_tool', 'ChatReadTool'),
    ('file_read_tool', 'xuloom.tools.file_read_tool', 'FileReadTool'),
    ('file_edit_tool', 'xuloom.tools.file_edit_tool', 'FileEditTool'),
    ('file_write_tool', 'xuloom.tools.file_write_tool', 'FileWriteTool'),
    ('grep_tool', 'xuloom.tools.grep_tool', 'GrepTool'),
    ('glob_tool', 'xuloom.tools.glob_tool', 'GlobTool'),
    ('sandbox_tool', 'xuloom.tools.sandbox_tool', 'SandboxTool'),
    ('task_create_tool', 'xuloom.tools.task_tools', 'TaskCreateTool'),
    ('task_status_tool', 'xuloom.tools.task_tools', 'TaskStatusTool'),
    ('task_read_tool', 'xuloom.tools.task_tools', 'TaskReadTool'),
    ('task_kill_tool', 'xuloom.tools.task_tools', 'TaskKillTool'),
    ('task_list_tool', 'xuloom.tools.task_tools', 'TaskListTool'),
    ('web_search_tool', 'xuloom.tools.web_tool', 'WebSearchTool'),
    ('web_fetch_tool', 'xuloom.tools.web_tool', 'WebFetchTool'),
    ('notebook_tool', 'xuloom.tools.notebook_tool', 'NotebookTool'),
    ('notebook_edit_tool', 'xuloom.tools.notebook_edit_tool', 'NotebookEditTool'),
    ('plan_tool', 'xuloom.tools.plan_tool', 'PlanTool'),
    ('todo_write_tool', 'xuloom.tools.todo_tool', 'TodoWriteTool'),
    ('agent_tool', 'xuloom.agents.agent_tool', 'AgentTool'),
    ('spawn_agent', 'xuloom.agents.agent_tool', 'SpawnAgentTool'),
    ('browser_tool', 'xuloom.tools.browser_tool', 'BrowserTool'),
    ('repl_tool', 'xuloom.tools.repl_tool', 'ReplTool'),
    ('skill_tool', 'xuloom.skills.skill_tool', 'SkillTool'),
    ('tool_search_tool', 'xuloom.tools.tool_search_tool', 'ToolSearchTool'),
    ('goal_report_tool', 'xuloom.tools.goal_tool', 'GoalReportTool'),
    ('schedule_tool', 'xuloom.tools.schedule_tool', 'ScheduleTool'),
    ('team_create_tool', 'xuloom.tools.team_tools', 'TeamCreateTool'),
    ('team_delete_tool', 'xuloom.tools.team_tools', 'TeamDeleteTool'),
    ('send_message_tool', 'xuloom.tools.send_message_tool', 'SendMessageTool'),
    ('ask_user_question_tool', 'xuloom.tools.ask_user_question_tool', 'AskUserQuestionTool'),
    ('brief_tool', 'xuloom.tools.brief_tool', 'BriefTool'),
    ('enter_plan_mode', 'xuloom.tools.plan_mode_tools', 'EnterPlanModeTool'),
    ('exit_plan_mode', 'xuloom.tools.plan_mode_tools', 'ExitPlanModeTool'),
    ('tool_sequence', 'xuloom.tools.tool_sequence', 'ToolSequenceTool'),
    ('ultra_answer', 'xuloom.agents.ultra_execution', 'UltraAnswerTool'),
    ('ultra_prepare', 'xuloom.agents.ultra_execution', 'UltraPrepareTool'),
]


def default_tools(*, edition=None) -> dict:
    """Return fresh tools. Explicit extension tools are installed separately."""
    allowed = profile(edition).get("tools")
    return {name: getattr(import_module(module), kind)() for name, module, kind in _TOOL_TYPES
            if allowed is None or name in allowed}
