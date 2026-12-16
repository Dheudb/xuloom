"""Desktop handoff for one-way side conversation snapshots."""
import asyncio

from xuloom.core.session import SessionManager
from xuloom.core.side_context import public_info, read_parent
from xuloom.core.storage import session_directory


def progress(parent):
    if not parent.resume_id or parent.side_chat:
        raise ValueError("请从主对话同步")
    result = {"parentSessionId": parent.resume_id}
    if parent.busy() and parent.recorder:
        trace = parent.recorder.record
        parts = [str(trace.get("runtimeStatus") or "running")[:80]]
        for step in trace.get("steps", [])[-4:]:
            tool = step.get("tool")
            if tool:
                parts.append(str(tool.get("name", ""))[:80] + " " + str(tool.get("status", ""))[:40])
        parts.append(trace.get("pendingText", "")[-3500:])
        result["progress"] = "\n".join(parts)[:4096]
    return result


async def capture(cwd, source):
    parent = source["parentSessionId"]
    live = source.get("progress", "")
    if not isinstance(live, str) or len(live) > 4096:
        raise ValueError("主对话进度无效")
    snapshot, rows = await asyncio.to_thread(read_parent, session_directory(cwd), parent)
    if live:
        snapshot["progress"] = live
    return {"parentSessionId": parent, "snapshot": snapshot}, rows


async def refresh(child, source):
    child.require_idle()
    previous = child.side_chat
    if not previous or source.get("parentSessionId") != previous["parentSessionId"]:
        raise ValueError("侧聊与主对话不匹配")
    side, rows = await capture(child.cwd, source)
    # While the parent was being read, a prompt, switch or another sync could have won.
    async with child.engine_initialization:
        child.require_idle()
        if child.side_chat is not previous:
            raise ValueError("侧聊已切换，请重试")
        if child.engine:
            engine = child.engine
            engine.require_writer()
            ctx = engine.tool_context
            old = ctx.get("side_chat")
            if not old or old["parentSessionId"] != side["parentSessionId"] or getattr(engine, '_context_compacting', False):
                raise ValueError("请等待侧聊完成后同步")
            ctx["side_chat"] = side
            try:
                if not engine.persist_session_state():
                    raise OSError("侧聊同步保存失败，已保留原上下文")
            except BaseException:
                ctx["side_chat"] = old
                raise
            ctx["side_reference"] = (side.copy(), rows)
            ctx.pop("side_prompt", None)
            ctx.pop("side_prompt_key", None)
        else:
            with SessionManager(cwd=child.cwd) as manager:
                manager.acquire_writer(child.resume_id)
                state = manager.load_session_state(child.resume_id)
                if state["metadata"].get("side_chat") != previous:
                    raise ValueError("侧聊已改变，请重新打开后同步")
                state["metadata"]["side_chat"] = side
                if not manager.save_session_state(child.resume_id, state["messages"], state["metadata"]):
                    raise OSError("侧聊同步保存失败，已保留原上下文")
        child.side_chat = side
    return public_info(side)
