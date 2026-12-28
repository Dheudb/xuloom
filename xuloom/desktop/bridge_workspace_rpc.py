"""Workspace files, sessions, goals, schedules, and mode RPC handlers for DesktopBridge."""
import asyncio
import copy
import os
import re
import sys
import time
from typing import Any
import uuid

from xuloom.core.model_catalog import connections, model_selection, session_config
from xuloom.core.session_journal import read_checkpoint
from xuloom.core.session_lock import session_identity
from xuloom.core.storage import artifact_directory, session_directory
from xuloom.desktop.activity import restore_activity
from xuloom.features.file_changes import legacy_changes, preview_file, preview_image_file
from xuloom.features.workspace_files import git_changes, git_file_diff, git_status, list_directory


async def dispatch_workspace_rpc(bridge, method: str, params: dict):
    """Handle session/workspace/goal/schedule/mode RPCs; return (True, result) or (False, None)."""
    from xuloom.desktop import bridge as _bridge_mod
    preview_cwd = (params.get("_preview_root") or bridge.cwd) if method.startswith("files.") else None

    if method in {"context.get", "context.compact"}:
        from xuloom.context.compaction import status
        if method == "context.compact":
            bridge.require_idle()
        engine = await bridge.ensure_engine(write=method == "context.compact")
        if method == "context.compact":
            engine.abort_event.clear()
            try:
                await engine._apply_layered_compaction_if_needed(
                    lambda _: None, force=True, focus=str(params.get("focus") or "")[:4000]
                )
            except asyncio.CancelledError:
                raise ValueError("上下文压缩已取消，原始记录已保留") from None
        return True, status(engine)

    if method == "runtime.info":
        import socket
        from xuloom import __version__
        from xuloom.editions import edition, profile
        return True, {
            "protocol": 1,
            "version": __version__,
            "edition": edition(),
            "product": profile()["name"],
            "hostname": socket.gethostname(),
            "platform": sys.platform,
            "cwd": str(bridge.cwd),
            "attachments": 1,
            "transport": "ssh" if os.environ.get("XULOOM_REMOTE") == "1" else "stdio",
        }

    if method.startswith("attachments."):
        from xuloom.desktop import attachment_transfer
        return True, await attachment_transfer.dispatch(bridge, method, params)

    if method == "sessions.list":
        return True, bridge.sessions()

    if method == "sessions.side.progress":
        from xuloom.desktop.side_chat import progress
        return True, progress(bridge)

    if method == "sessions.side.sync":
        from xuloom.desktop.side_chat import refresh
        return True, await refresh(bridge, params)

    if method == "sessions.side":
        if not bridge.resume_id or bridge.side_chat:
            raise ValueError("Side chat requires a parent conversation, not another side chat")
        draft = params.get("draft", "")
        if not isinstance(draft, str) or len(draft) > 20000:
            raise ValueError("Invalid side chat context")
        scope = params.get("scope", "project")
        if scope not in {"project", "standalone"}:
            raise ValueError("Invalid side chat scope")
        from xuloom.core.session import SessionManager
        from xuloom.core.session_mutation import mutate

        from xuloom.desktop.side_chat import capture, progress
        side, _ = await capture(bridge.cwd, progress(bridge))
        identity = str(uuid.uuid4())
        await asyncio.to_thread(
            mutate,
            {
                "action": "create",
                "project": str(bridge.cwd),
                "session_id": identity,
                "scope": scope,
                "created": int(time.time() * 1000),
            },
        )
        metadata = {
            "side_chat": side,
            "model_selection": copy.deepcopy(
                bridge.model_selection
                or model_selection(session_config(_bridge_mod.load_config(), bridge.model_selection))
            ),
            "collaboration_mode": "solo",
            "execution_mode": bridge.execution_mode,
        }
        with SessionManager(cwd=bridge.cwd) as manager:
            manager.acquire_writer(identity)
            manager.load_session_state(identity)
            if not manager.save_session_state(identity, [], metadata):
                raise OSError("Could not save the side conversation")
        return True, {"sessionId": identity, "project": str(bridge.cwd)}

    if method == "sessions.create":
        from xuloom.core.session import SessionManager
        identity = str(uuid.uuid4())
        with SessionManager(cwd=bridge.cwd) as manager:
            manager.acquire_writer(identity)
            if not manager.save_session_state(identity, [], {}):
                raise OSError("Could not save the new conversation")
        return True, {"sessionId": identity, "project": str(bridge.cwd)}

    if method == "preferences.seed":
        if not (_bridge_mod.load_config().get("new_session_preferences") or {}).get("model"):
            await bridge.remember_preferences()
        return True, True

    if method == "session.status":
        from xuloom.core.session import SessionManager
        from xuloom.core.session_lock import SessionBusyError, SessionLock

        session_id = session_identity(params.get("sessionId"))
        path = session_directory(bridge.cwd) / (session_id + ".json")
        raw = await asyncio.to_thread(read_checkpoint, path)
        owned = (
            bridge.engine is not None
            and bridge.engine.session_id == session_id
            and bridge.engine.session_manager.owns_writer(session_id)
        )
        writer = "current" if owned else "available"
        if not owned:
            with SessionManager(cwd=bridge.cwd) as manager:
                probe = SessionLock(manager.lock_directory, session_id)
                try:
                    probe.acquire()
                except SessionBusyError:
                    writer = "elsewhere"
                finally:
                    probe.close()
        metadata = raw.get("metadata", {}) if isinstance(raw, dict) else {}
        return True, {
            "sessionId": session_id,
            "writer": writer,
            "busy": bridge.busy() if owned else None,
            "lastResult": metadata.get("last_run_result"),
            "revision": raw.get("revision") if isinstance(raw, dict) else None,
        }

    if method == "browser.capture_result":
        future = bridge.capture_pending.get(params.get("requestId"))
        if future is None or future.done():
            return True, False
        future.set_result(params.get("result"))
        return True, True

    if method.startswith("goal."):
        from xuloom.features import goals
        if method == "goal.get":
            if bridge.engine and bridge.engine.session_manager.owns_writer(bridge.engine.session_id):
                return True, copy.deepcopy(bridge.engine.goal)
            from xuloom.core.session import SessionManager
            with SessionManager(cwd=bridge.cwd) as manager:
                sid = bridge.engine.session_id if bridge.engine else bridge.resume_id
                raw = manager.load_session_state(sid) if sid else {}
                return True, goals.snapshot(manager, sid, raw.get("metadata", {}).get("goal"))
        if method == "goal.control":
            engine = await bridge.ensure_engine(write=True)
            result = await goals.control(engine, params["action"], params.get("reason", ""))
            bridge.emit({"type": "goal_changed", "goal": result})
            return True, result
        if method == "goal.update":
            if not isinstance(params.get("objective"), str) or not params["objective"].strip():
                raise ValueError("请填写目标")
            if bridge.busy():
                await bridge.dispatch("stop", {})
            engine = await bridge.prepare_turn()
            result = goals.update_objective(engine, params["objective"])
            bridge.emit({"type": "goal_changed", "goal": result})
            if params.get("resume"):
                bridge.stop_requested = False
                bridge.turn_task = asyncio.create_task(bridge.goal_turn(engine))
            return True, result
        engine = await bridge.prepare_turn()
        if method == "goal.create":
            result = goals.create(
                engine,
                params["objective"],
                params["criteria"],
                checks=params.get("checks"),
                rounds=params.get("rounds", 20),
                seconds=params.get("seconds", 1800),
                output_tokens=params.get("output_tokens", 50000),
                skills=params.get("skills"),
                continuous=True,
                limits=params.get("limits"),
            )
            engine.set_mode("normal")
            if not engine.persist_session_state():
                raise OSError("目标已创建，但执行模式保存失败；请重新打开会话检查目标状态")
            bridge.emit({"type": "goal_changed", "goal": result})
            return True, result
        if method == "goal.run":
            if not engine.goal or not engine.goal.get("objective"):
                raise ValueError("This session has no goal")
            if not engine.goal.get("continuous"):
                engine.goal.update(continuous=True)
                goals.save(engine)
            bridge.stop_requested = False
            bridge.turn_task = asyncio.create_task(bridge.goal_turn(engine))
            return True, {"started": True}
        raise ValueError("Unknown goal operation")

    if method.startswith("schedule."):
        from xuloom.features import schedules
        if method == "schedule.list":
            return True, schedules.list_items()
        if method == "schedule.due":
            return True, schedules.list_items(due=True)
        if method == "schedule.control":
            return True, schedules.change(params["id"], params["action"])
        if method == "schedule.add":
            engine = await bridge.ensure_engine(write=True)
            return True, schedules.add(
                engine,
                params["prompt"],
                due_at=params.get("due_at", time.time()),
                interval=params.get("interval"),
                skills=params.get("skills"),
                trigger=params.get("trigger"),
                request_id=params.get("request_id"),
            )
        if method == "schedule.deliver":
            if bridge.busy() or bridge.mcp_testing:
                return True, {"status": "queued"}
            engine = await bridge.prepare_turn(idle=False)

            async def execute(text, skills):
                bridge.stop_requested = False
                bridge.emit({"type": "managed_turn_started", "text": text})
                return await bridge.turn(text, skills, "normal")

            async def delivery():
                try:
                    await schedules.deliver(engine, params["id"], execute)
                except Exception as error:
                    bridge.emit({"type": "turn_error", "message": str(error)})
                    bridge.emit({"type": "turn_finished"})

            bridge.turn_task = asyncio.create_task(delivery())
            return True, {"started": True}
        raise ValueError("Unknown schedule operation")

    if method == "storage.mutate":
        from xuloom.core.session_mutation import mutate
        return True, mutate(params)
    if method == "chat.resolve":
        from xuloom.features.chat_links import resolve_link
        return True, resolve_link(params.get("url"), require_openable=True)

    if method == "collaboration.get":
        return True, {"collaborationMode": bridge.collaboration_mode}
    if method == "execution.cleanup":
        bridge.require_idle()
        from xuloom.security.execution import ExecutionSandbox
        from xuloom.security.sandbox_cleanup import retry
        retry(str(bridge.cwd), params.get("id"))
        return True, ExecutionSandbox(str(bridge.cwd), bridge.execution_mode).status()

    if method in {"execution.get", "execution.set"}:
        from xuloom.security.execution import ExecutionSandbox
        if method == "execution.set":
            bridge.require_idle()
            mode = params.get("mode")
            candidate = ExecutionSandbox(str(bridge.cwd), mode)
            if candidate.enabled and not (await asyncio.to_thread(candidate.status, probe=True))["available"]:
                raise ValueError((await asyncio.to_thread(candidate.status, probe=True))["message"])
            if bridge.engine:
                bridge.engine.require_writer()
                if bridge.engine.sandbox_manager.active_sandbox:
                    raise ValueError("请先退出工作区副本隔离，再切换系统执行隔离")
                previous = bridge.engine.execution_sandbox.mode
                bridge.engine.execution_sandbox.mode = mode
                if not bridge.engine.persist_session_state():
                    bridge.engine.execution_sandbox.mode = previous
                    raise OSError("执行隔离设置保存失败")
                if candidate.enabled:
                    await asyncio.gather(
                        *(
                            server.stop()
                            for server in getattr(getattr(bridge.engine, "lsp_manager", None), "servers", {}).values()
                        )
                    )
                await bridge.reload_mcp()
            elif bridge.resume_id:
                from xuloom.core.session import SessionManager
                with SessionManager(cwd=str(bridge.cwd)) as manager:
                    manager.acquire_writer(bridge.resume_id)
                    raw = manager.load_session_state(bridge.resume_id)
                    if not raw.get("_valid"):
                        raise ValueError("Session could not be resumed")
                    raw["metadata"]["execution_mode"] = mode
                    if not manager.save_session_state(bridge.resume_id, raw["messages"], raw["metadata"]):
                        raise OSError("执行隔离设置保存失败")
            bridge.execution_mode = mode
        result = await asyncio.to_thread(ExecutionSandbox(str(bridge.cwd), bridge.execution_mode).status, probe=True, refresh=bool(params.get("refresh")))
        return True, {"executionMode": bridge.execution_mode, **result}

    if method == "collaboration.set":
        if bridge.side_chat and params.get("mode") != "solo":
            raise ValueError("侧聊仅支持独立执行")
        bridge.require_idle()
        from xuloom.agents.collaboration import policy
        mode = params.get("mode")
        limits = policy(mode, bridge.skills.settings())
        if bridge.engine:
            bridge.engine.set_collaboration_mode(mode)
        elif bridge.resume_id:
            from xuloom.core.session import SessionManager
            with SessionManager(cwd=str(bridge.cwd)) as manager:
                manager.acquire_writer(bridge.resume_id)
                raw = manager.load_session_state(bridge.resume_id)
                if not raw.get("_valid"):
                    raise ValueError("Session could not be resumed")
                raw["metadata"]["collaboration_mode"] = mode
                raw["metadata"].pop("collaboration_run", None)
                if not manager.save_session_state(bridge.resume_id, raw["messages"], raw["metadata"]):
                    raise OSError("协作档位保存失败: " + manager.last_save_error)
        bridge.collaboration_mode = mode
        await bridge.remember_preferences()
        value = {"collaborationMode": mode, "limits": limits}
        bridge.emit({"type": "collaboration_mode_changed", **value})
        return True, value

    if method == "permissions.get":
        return True, {"permissionMode": bridge.approval_policy.mode}
    if method == "permissions.set":
        if bridge.side_chat and params.get("mode") != "ask":
            raise ValueError("侧聊修改需要单次确认")
        bridge.approval_policy.set_mode(params.get("mode"))
        if bridge.engine and bridge.approval_policy.mode == "ask":
            bridge.engine.permission_manager.always_allow_tools.clear()
            if bridge.engine.session_manager.owns_writer(bridge.engine.session_id):
                bridge.engine.persist_session_state()
        if bridge.approval_policy.mode == "full":
            for request_id, future in list(bridge.pending.items()):
                if bridge.pending_kinds.get(request_id) in {"permission", "plan_approval"} and not future.done():
                    future.set_result("allow")
        await bridge.remember_preferences()
        bridge.emit({"type": "permission_mode_changed", "permissionMode": bridge.approval_policy.mode})
        return True, {"permissionMode": bridge.approval_policy.mode}

    if method == "initialize":
        if bridge.attachment_upload is not None:
            raise ValueError("Finish the attachment upload before switching sessions")
        sid = params.get("sessionId")
        if sid is not None:
            session_identity(sid)
        if bridge.engine is not None and sid != bridge.engine.session_id:
            raise ValueError("Open another bridge to switch an active engine to a different session")
        # Compute the view privately. A failed read must never change the live
        # policy, even temporarily, or expose a half-switched session.
        owner = bridge
        generation = owner._stop_generation
        bridge = copy.copy(owner)
        bridge.approval_policy = copy.copy(owner.approval_policy)
        bridge.approval_policy.set_mode(params.get("permissionMode", "ask"))
        bridge.resume_id = sid
        messages: list = []
        init_raw: Any = {"messages": []}
        if sid:
            init_raw = await asyncio.to_thread(read_checkpoint, session_directory(bridge.cwd) / (sid + ".json"))
            owner.check_start(generation)
            messages = init_raw if isinstance(init_raw, list) else init_raw.get("messages", [])
        metadata = init_raw.get("metadata", {}) if isinstance(init_raw, dict) else {}
        cfg = _bridge_mod.load_config()
        if sid and not messages and not metadata:
            preferences = cfg.get("new_session_preferences") or {}
            choice = preferences.get("model")
            try:
                chosen = session_config(cfg, choice, required=True) if choice else cfg
            except ValueError:
                chosen = cfg
            seeded = {
                "model_selection": model_selection(chosen, choice),
                "collaboration_mode": preferences.get("collaborationMode", "auto"),
            }
            if seeded["collaboration_mode"] not in {"solo", "auto", "ultra"}:
                seeded["collaboration_mode"] = "auto"
            from xuloom.core.session import SessionManager
            with SessionManager(cwd=str(bridge.cwd)) as manager:
                manager.acquire_writer(sid)
                current = manager.load_session_state(sid)
                if current.get("metadata") or current.get("messages"):
                    init_raw = current
                    messages = current.get("messages", [])
                    metadata = current.get("metadata", {})
                else:
                    if not manager.save_session_state(sid, [], seeded):
                        raise OSError("新会话偏好保存失败")
                    metadata = seeded
                    init_raw = {"messages": [], "metadata": seeded}
                    if params.get("inheritPreferences") is True or "permissionMode" not in params:
                        pref_mode = preferences.get("permissionMode", "ask")
                        bridge.approval_policy.set_mode(pref_mode if pref_mode in {"ask", "full"} else "ask")
        from xuloom.core.side_context import public_info
        bridge.side_chat = metadata.get("side_chat")
        if bridge.side_chat:
            bridge.approval_policy.set_mode("ask")
        bridge.model_selection = metadata.get("model_selection")
        if not bridge.model_selection:
            runtime = metadata.get("model_runtime", {})
            matching = next(
                (
                    item
                    for item in connections(cfg)
                    if item["provider"] == runtime.get("provider")
                    and item.get("base_url", "") == runtime.get("api_base_url", "")
                    and runtime.get("primary_model") in item.get("models", [])
                ),
                None,
            )
            chosen = (
                session_config(cfg, {"connectionId": matching["id"], "model": runtime["primary_model"]})
                if matching
                else cfg
            )
            bridge.model_selection = model_selection(chosen)
        activity, workers = restore_activity(init_raw, bridge.cwd)
        saved_changes = init_raw.get("metadata", {}).get("file_changes", []) if isinstance(init_raw, dict) else []
        saved_paths = {os.path.normcase(item["path"]) for item in saved_changes}
        bridge.file_changes = saved_changes + [
            item for item in legacy_changes(activity, bridge.cwd) if os.path.normcase(item["path"]) not in saved_paths
        ]
        traces = init_raw.get("metadata", {}).get("turn_traces", []) if isinstance(init_raw, dict) else []
        bridge.collaboration_mode = init_raw.get("metadata", {}).get("collaboration_mode", "auto") if isinstance(init_raw, dict) else "auto"
        bridge.execution_mode = init_raw.get("metadata", {}).get("execution_mode", "host") if isinstance(init_raw, dict) else "host"
        controlled = bool(init_raw.get("metadata", {}).get("delegation", {}).get("authority_required")) if isinstance(init_raw, dict) else False
        controlled_model = (
            init_raw.get("metadata", {}).get("delegation", {}).get("remote_worker", {}).get("model_binding", {}).get("model")
            if controlled
            else None
        )
        snapshot = {
            "sideChat": {"parentSessionId": bridge.side_chat["parentSessionId"]} if bridge.side_chat else None,
            "sideContext": public_info(bridge.side_chat),
            "steering": True,
            "pendingInputs": init_raw.get("metadata", {}).get("user_inbox", []) if isinstance(init_raw, dict) else [],
            "controlledExecution": controlled,
            "controlledModel": controlled_model,
            "project": str(bridge.cwd),
            "persistedId": sid,
            "executionMode": bridge.execution_mode,
            "collaborationMode": bridge.collaboration_mode,
            "permissionMode": bridge.approval_policy.mode,
            "config": bridge.config(),
            "capabilities": bridge.capabilities(),
            "sessions": bridge.sessions(),
            "history": bridge.history(messages, traces),
            "activity": activity,
            "workers": workers,
            "fileChanges": bridge.file_changes,
        }
        owner.approval_policy.set_mode(bridge.approval_policy.mode)
        owner.resume_id = sid
        owner.side_chat = bridge.side_chat
        owner.model_selection = bridge.model_selection
        owner.file_changes = bridge.file_changes
        owner.collaboration_mode = bridge.collaboration_mode
        owner.execution_mode = bridge.execution_mode
        return True, snapshot

    if method in {"files.documentInfo", "files.documentPage"}:
        from xuloom.features.document_preview import inspect
        return True, await asyncio.to_thread(
            inspect,
            preview_cwd,
            params.get("path"),
            bridge.file_changes,
            metadata=method == "files.documentInfo",
            expected_version=params.get("version"),
            section=params.get("section", 0),
            offset=params.get("offset", 0),
            width=params.get("width", 1200),
        )
    if method == "files.read":
        return True, preview_file(preview_cwd, params.get("path"), bridge.file_changes)
    if method == "files.reference":
        from xuloom.features.workspace_files import inspect_reference
        return True, inspect_reference(preview_cwd, params.get("path"), bridge.file_changes, params.get("basePath"))
    if method in {"files.htmlInfo", "files.htmlChunk"}:
        from xuloom.features import html_preview
        if method == "files.htmlInfo":
            return True, await asyncio.to_thread(
                html_preview.info, preview_cwd, params.get("path"), bridge.file_changes, params.get("asset")
            )
        return True, await asyncio.to_thread(
            html_preview.read,
            preview_cwd,
            params.get("path"),
            bridge.file_changes,
            params.get("asset"),
            params.get("version"),
            params.get("offset", 0),
            params.get("length", 262144),
        )
    if method in {"files.mediaInfo", "files.mediaChunk"}:
        from xuloom.features import media_preview as preview
        if method == "files.mediaInfo":
            return True, await asyncio.to_thread(preview.info, preview_cwd, params.get("path"), bridge.file_changes)
        return True, await asyncio.to_thread(
            preview.read,
            preview_cwd,
            params.get("path"),
            bridge.file_changes,
            params.get("version"),
            params.get("offset", 0),
            params.get("length", 262144),
        )
    if method in {"session.transcript", "session.transcriptImage"}:
        from xuloom.features.agent_history import inspect as inspect_transcript
        sid = params.get("sessionId", bridge.engine.session_id if bridge.engine else bridge.resume_id)
        if not sid:
            raise ValueError("请先打开已保存的会话")
        if method == "session.transcriptImage" and params.get("imageIndex") is None:
            raise ValueError("请选择历史记录中的图片")
        return True, await inspect_transcript(
            bridge.cwd,
            sid,
            agent_id=params.get("agentId"),
            cursor=params.get("cursor"),
            limit=params.get("limit", 40),
            image_index=params.get("imageIndex") if method.endswith("Image") else None,
            version=params.get("version"),
        )
    if method == "session.summary":
        from xuloom.features.session_summary import read_summary
        sid = bridge.engine.session_id if bridge.engine else bridge.resume_id
        if not sid:
            return True, {
                "version": 1,
                "scope": "turn",
                "turnId": None,
                "files": [],
                "sources": [],
                "tools": [],
                "warnings": [],
                "legacySourcesUnavailable": False,
            }
        return True, await asyncio.to_thread(
            read_summary, bridge.cwd, sid, turn_id=params.get("turnId"), all_turns=params.get("all") is True
        )
    if method == "files.image":
        return True, await asyncio.to_thread(
            preview_image_file, preview_cwd, params.get("path"), bridge.file_changes, params.get("basePath")
        )
    if method == "media.read":
        from xuloom.context.tool_media import image_preview
        sid = bridge.engine.session_id if bridge.engine else bridge.resume_id
        if not sid or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid):
            raise ValueError("请先打开保存此图像的会话")
        return True, await asyncio.to_thread(
            image_preview, artifact_directory(bridge.cwd) / sid, params.get("id"), thumbnail=params.get("thumbnail") is True
        )
    if method == "files.undo":
        bridge.require_idle()
        if params.get("confirm") is not True:
            raise ValueError("请确认撤销文件最近一次写入")
        engine = await bridge.ensure_engine(write=True)
        return True, await engine.undo_file(params.get("revisionId"))
    if method == "files.list":
        return True, list_directory(preview_cwd, params.get("path", ""))
    if method == "git.status":
        return True, await git_status(bridge.cwd)
    if method == "files.gitDiff":
        return True, await git_file_diff(bridge.cwd, params.get("path"))
    if method == "changes":
        return True, await git_changes(bridge.cwd)

    return False, None
