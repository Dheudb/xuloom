"""Execution receipts describe harness termination, not domain-level acceptance."""
from dataclasses import asdict, dataclass, replace


class PersistenceError(OSError):
    """Execution cannot safely continue without its durable checkpoint."""


def checkpoint_for_continuation(engine):
    """A failed write must stop the next request, even when storage returns False."""
    detail = "Could not save the current task. Check storage and inspect existing results before resuming."
    try:
        saved = engine.persist_session_state()
    except OSError as error:
        raise PersistenceError(detail) from error
    if not saved:
        raise PersistenceError(detail)


def failure_help(reason, diagnostic=None):
    """A display projection of existing receipts, not another execution state."""
    if reason in {"api_error", "stream_interrupted"} and diagnostic:
        category = diagnostic.get("category")
        if category in {"service", "rate_limit", "network", "unknown"}:
            return {"category": "model_service", "message": "查看活动中的模型服务诊断；已有结果保留，确认后再继续。", "action": "activity"}
    rows = {
        "not_configured": ("configuration", "请在设置中填写模型连接，再继续当前会话。", "settings"),
        "api_error": ("model_service", "检查模型、接口协议、Key、代理及服务额度；已有记录保留。", "settings"),
        "empty_response": ("model_service", "模型未给出有效回复；核对已有结果后继续当前会话，不必重做已完成操作。", "activity"),
        "plan_incomplete": ("blocked", "计划尚未完成；查看已有内容后继续规划。", "activity"),
        "stop_hook_blocked": ("blocked", "结束检查未通过；查看 Hook 反馈，处理后继续。", "activity"),
        "structured_output_error": ("tool_input", "输出格式未通过校验；查看已保存回复，调整格式要求后再继续。", "activity"),
        "tool_input_error": ("tool_input", "查看被拒绝的工具参数；已完成操作保留，修正后继续。", "activity"),
        "tool_protocol_error": ("tool_input", "模型多次返回无效调用；查看 Retry 与工具详情，检查模型工具调用能力。", "activity"),
        "approval_required": ("permission", "操作尚未获得授权；回到交互会话处理权限请求。", "activity"),
        "input_required": ("input", "任务需要你的回答；回到交互会话处理问题。", "activity"),
        "persistence_error": ("storage", "检查磁盘空间和目录权限；操作可能已生效，核查已有结果后再继续。", "activity"),
        "unsupported_input": ("capability", "检查模型支持的图片、文档等输入类型。", "settings"),
        "session_busy": ("busy", "另一个任务或进程正在使用此会话；等待其结束或正常停止。", "activity"),
        "session_conflict": ("storage", "重新加载最新记录；不要用旧检查点覆盖或重放操作。", "activity"),
        "cancelled": ("cancelled", "执行已停止；已保存结果保留，未确认副作用不会自动重放。", "activity"),
        "blocked": ("blocked", "查看阻塞原因与待处理要求，再决定继续或调整任务。", "activity"),
        "cost_limit": ("budget", "已达到任务花费上限，或所用模型没有配置价格；调整上限或价格后再继续。", "settings"),
        "budget_exhausted": ("budget", "已达到已设置的执行预算；已有结果保留，调整对应任务或委派预算后再继续。", "activity"),
        "workflow_incomplete": ("blocked", "流程尚未完成；查看已有回执与未完成步骤后继续。", "activity"),
    }
    category, message, action = rows.get(reason, ("execution", "查看活动和已有回执；确认当前状态后再继续。", "activity"))
    return {"category": category, "message": message, "action": action}


@dataclass(frozen=True)
class RunResult:
    text: str
    reason: str
    persisted: bool = False
    execution_reason: str = ""
    session_id: str = ""
    agent_id: str = ""
    user_message_id: str = ""
    diagnostic: dict | None = None

    @property
    def status(self):
        return {
            "input_required": "waiting_input",
            "approval_required": "waiting_approval",
            "session_busy": "busy",
            "turn_limit": "budget_exhausted",
            "cost_limit": "budget_exhausted",
            "budget_exhausted": "budget_exhausted",
            "blocked": "blocked",
            "plan_incomplete": "blocked",
            "workflow_incomplete": "blocked",
            "stop_hook_blocked": "blocked",
        }.get(self.reason, self.legacy_status)

    @property
    def legacy_status(self):
        """Three terminal states used by existing worker registries."""
        if self.reason == "completed" and self.persisted:
            return "completed"
        if self.reason == "cancelled":
            return "cancelled"
        return "crashed"

    @property
    def ok(self):
        return self.reason == "completed" and self.persisted

    def to_dict(self):
        return {**{key: value for key, value in asdict(self).items() if key != "diagnostic" or value is not None}, "status": self.status, "legacy_status": self.legacy_status, "ok": self.ok}

    def __str__(self):
        return self.text


def _stage_result(engine, text, reason, diagnostic=None):
    from xuloom.core.tool_execution import tool_identity
    user_message_id, _ = tool_identity(engine, "", {})
    owner = engine.tool_context.get("delegation", {}).get("owner_session_id")
    result = RunResult(str(text), reason, persisted=True, execution_reason=reason,
        session_id=owner or engine.session_id, agent_id=engine.agent_id or "", user_message_id=user_message_id, diagnostic=diagnostic)
    engine.last_run_result = result.to_dict()
    return result


def _settle_result(engine, result, saved):
    if not saved:
        result = replace(result, reason="persistence_error", persisted=False)
        engine.last_run_result = result.to_dict()
    return result


def finish_run(engine, text, reason, *, diagnostic=None):
    result = _stage_result(engine, text, reason, diagnostic)
    try:
        saved = engine.persist_session_state()
    except Exception:
        saved = False
    return _settle_result(engine, result, saved)


async def finish_completed(engine, text):
    result = _stage_result(engine, text, "completed")
    try:
        saved = await engine._persist_checkpoint()
    except Exception:
        saved = False
    return _settle_result(engine, result, saved)
