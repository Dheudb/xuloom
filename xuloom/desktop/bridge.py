"""JSON-lines RPC over stdio. One process owns one project session."""
import asyncio
import copy
import dataclasses
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from xuloom.branding import configuration_file

from xuloom.core.config import load_config, load_config_into_env, update_config
from xuloom.core.model_catalog import public_config, active_connection, apply_connection_env, apply_catalog_env
from xuloom.core.model_catalog import session_config
from xuloom.security.permissions import ApprovalPolicy
from xuloom.desktop.turns import TurnRecorder, conversation_history
from xuloom.core.session_journal import FORMAT
from xuloom.core.storage import session_directory
from xuloom.skills.registry import SkillRegistry
from xuloom.agents.registry import AgentRegistry
from xuloom.protocols.mcp_config import MCPConfigStore
from xuloom.protocols.mcp_market import MCPMarket
from xuloom.protocols.mcp_bridge import MCPBridge, runtime_info


def pipe_reader(fd):
    if os.name != "nt":
        return lambda: os.read(fd, 65536)
    # A blocking CRT _read can hold descriptor locks needed by native DLL
    # initialization. ReadFile keeps the idle reader outside those CRT locks.
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    read_file = kernel.ReadFile
    read_file.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    read_file.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(fd)
    def read():
        buffer = ctypes.create_string_buffer(65536)
        count = wintypes.DWORD()
        if not read_file(handle, buffer, len(buffer), ctypes.byref(count), None):
            error = ctypes.get_last_error()
            if error in {109, 232}:
                return b""
            raise ctypes.WinError(error)
        return buffer.raw[:count.value]
    return read


class _PluginRpcContext:
    """The desktop bridge as seen by a plugin RPC handler (see xuloom.plugins.RpcContext)."""

    def __init__(self, bridge):
        self._bridge = bridge
        self._generation = bridge._stop_generation
        self.cwd = str(bridge.cwd)
        self.session_id = bridge.engine.session_id if bridge.engine else bridge.resume_id

    def require_idle(self):
        self._bridge.require_idle()

    async def engine(self, *, write=False):
        return await self._bridge.ensure_engine(write=write)

    def emit(self, event):
        self._bridge.emit(event)

    def start_operation(self, name, work):
        # Preparation may await; claim the slot only after checking its current owner.
        self._bridge.check_start(self._generation)
        self._bridge.turn_task = asyncio.create_task(work())


class DesktopBridge:
    def __init__(self, emit, cwd=None):
        self.output = emit
        self.recorder = None
        self.cwd = Path(cwd or os.getcwd()).resolve()
        self.skills = SkillRegistry(self.cwd)
        self.agents = AgentRegistry(self.cwd)
        self.engine = None
        self.engine_initialization = asyncio.Lock()
        self._stop_generation = 0
        self._stopping = 0
        self._initializing = False
        self.turn_task = None
        self.stop_requested = False
        self.pending = {}
        self.pending_kinds = {}
        self.capture_pending = {}
        self.approval_policy = ApprovalPolicy()
        self.collaboration_mode = "auto"
        self.execution_mode = "host"
        self.resume_id = None
        self.side_chat = None
        self._taking_over = False
        self.loaded_skills = []
        self.protocol_task = None
        self.protocol_ready = None
        self.protocol_shutdown = asyncio.Event()
        self.mcp_store = MCPConfigStore(configuration_file(self.cwd, "mcp_servers.json"))
        self.mcp_market = MCPMarket()
        self.mcp_requests = asyncio.Queue()
        self.mcp_names = set()
        self.mcp_stamp = None
        self.mcp_testing = False
        self.oauth_task = None
        self.oauth_callback = None
        self.oauth_name = None
        self.model_signature = None
        self.model_selection = None
        self.file_changes = []
        self.attachment_upload = None
        self.attachment_guard = asyncio.Lock()

    def emit(self, event):
        if event.get('type') == 'user_input_applied' and self.recorder and event.get('inputs'):
            previous = self.recorder
            if previous.record.get('outputChannel') == 'commentary': previous.flush()
            previous.record['answer'] = previous.record.get('pendingText','')
            previous.record['pendingText'] = ''
            previous.accept({'type':'turn_finished'})
            self.output({'type':'turn_trace','trace':copy.deepcopy(previous.record)})
            self.recorder = TurnRecorder()
            self.recorder.record['userMessageId'] = event['inputs'][-1]['id']
            self.engine.turn_traces.append(self.recorder.record)
            self.engine.active_turn_trace = self.recorder.record
            if not self.engine.persist_session_state():
                from xuloom.core.run_result import PersistenceError
                raise PersistenceError('Supplemental input trace could not be saved')
            event = {**event,'trace':copy.deepcopy(self.recorder.record)}
        if self.recorder and self.recorder.accept(event):
            if event.get("type") == "subagents_waiting" and self.engine:
                # Model events reach this consumer through an async queue. The
                # producer's earlier checkpoint cannot include this projection.
                if not self.engine.persist_session_state():
                    from xuloom.core.run_result import PersistenceError
                    raise PersistenceError("Could not persist the visible subagent waiting state")
            # Deliver the settled trace before turn_finished clears the UI's
            # active response index. Snapshots never enter model messages.
            self.output({"type": "turn_trace", "trace": copy.deepcopy(self.recorder.record)})
        if self.recorder and event.get("type") == "final":
            event = {**event, "text": self.recorder.record["answer"]}
        if event.get("type") == "file_changed":
            change = event["change"]
            if self.recorder:
                change = next(item for item in self.recorder.record["files"] if os.path.normcase(item["path"]) == os.path.normcase(change["path"]))
            self.file_changes = ([change] + [item for item in self.file_changes if os.path.normcase(item["path"]) != os.path.normcase(change["path"])])[:100]
            if self.engine:
                self.engine.tool_context["file_changes"] = self.file_changes
                self.engine.persist_session_state()
            event = {"type": "file_changed", "change": change}
        self.output(event)

    def config_stamp(self):
        try:
            stat = self.mcp_store.path.stat()
            document = json.loads(self.mcp_store.path.read_text(encoding="utf-8"))
            base = (stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            document = {}
            base = None
        except (OSError, ValueError):
            return None
        # Include only the public file identity of this project's OAuth receipts.
        # CLI/another process can authorize a previously disconnected service;
        # its next turn must reconnect without touching model credentials.
        from xuloom.protocols.oauth_store import OAuthStore
        manifests = []
        servers = self.mcp_store.skill_servers(manifests=manifests)
        if isinstance(document, dict) and isinstance(document.get("mcpServers", {}), dict):
            servers.update(document.get("mcpServers", {}))
        receipts = []
        for name, server in sorted(servers.items()):
            if not isinstance(server, dict) or not isinstance(server.get("auth"), dict) or server["auth"].get("type") != "oauth":
                continue
            path = OAuthStore(self.mcp_store, name, {}).path
            try:
                stat = path.stat()
                identity = (stat.st_mtime_ns, stat.st_size)
            except FileNotFoundError:
                identity = None
            receipts.append((name, identity))
        return base, tuple(receipts), tuple(manifests)

    def mcp_snapshot(self):
        statuses = getattr(getattr(self.engine, "mcp_bridge", None), "statuses", {})
        changed = self.engine is not None and self.config_stamp() != self.mcp_stamp
        servers = []
        issues = []
        for server in self.mcp_store.snapshot(issues=issues):
            state = statuses.get(server["name"], {}) if not changed else {}
            if self.execution_mode == "workspace":
                state = {"status": "blocked", "error": "系统隔离模式不启动未受限的 MCP 服务"}
            servers.append({**server, "connection": state, "status": "invalid" if server.get("error") else "disabled" if server.get("enabled") is False else state.get("status", "pending")})
        return {"servers": servers, "configurationIssues": issues, "runtime": runtime_info(), "needsReload": changed, "builtinSearch": "DDGS 多搜索源", "project": str(self.cwd)}

    def _check_open(self):
        if self.protocol_shutdown.is_set():
            raise ValueError("Session is closing or closed")

    async def reload_mcp(self):
        self._check_open()
        if self.protocol_task is None:
            return
        if self.protocol_task.done():
            raise ValueError("MCP owner stopped; reopen this session")
        ready = asyncio.get_running_loop().create_future()
        self.mcp_testing = True
        try:
            await self.mcp_requests.put(ready)
            await asyncio.shield(ready)
        finally:
            self.mcp_testing = False

    def busy(self):
        return self.turn_task is not None and not self.turn_task.done() or bool(self.engine and self.engine.has_active_turn())

    def require_idle(self):
        if self.attachment_upload is not None: raise ValueError("Wait for the attachment upload to finish or abort it")
        workers = self.engine and self.engine.tool_context["subagent_tasks"].tasks.values()
        commands = self.engine and self.engine.tool_context["command_sessions"].records.values()
        if self.busy() or (workers and any(not task.done() for task in workers)) or (commands and any(row["status"] == "running" for row in commands)):
            raise ValueError("Wait for running tasks or stop them before changing this session")

    def config(self):
        return public_config(session_config(load_config(), self.model_selection))

    async def remember_preferences(self):
        """Only explicit user changes seed new chats; existing chats keep their checkpoint."""
        if self.side_chat:
            return
        values = {'model':copy.deepcopy(self.model_selection), 'permissionMode':self.approval_policy.mode,
            'collaborationMode':self.collaboration_mode}
        await asyncio.to_thread(update_config, lambda cfg:{**cfg,'new_session_preferences':values})

    def save_model_selection(self, selection):
        """Use the existing session lease; choosing a model needs no engine/MCP startup."""
        if self.engine:
            self.engine.require_writer()
            previous = getattr(self.engine, "model_selection", None)
            self.engine.model_selection = selection
            if not self.engine.persist_session_state():
                self.engine.model_selection = previous
                raise OSError("会话模型选择保存失败，原选择已保留")
        elif self.resume_id:
            from xuloom.core.session import SessionManager
            with SessionManager(cwd=str(self.cwd)) as manager:
                manager.acquire_writer(self.resume_id)
                state = manager.load_session_state(self.resume_id)
                if state.get("metadata", {}).get("delegation", {}).get("authority_required"):
                    raise ValueError("请通过原主代理调整受控子任务")
                metadata = {**state.get("metadata", {}), "model_selection": selection}
                if not manager.save_session_state(self.resume_id, state["messages"], metadata):
                    raise OSError("会话模型选择保存失败，原选择已保留")
        self.model_selection = selection

    async def sync_model(self, engine, force=False):
        cfg = session_config(load_config(), self.model_selection, required=True)
        config = public_config(cfg)
        provider = config["provider"]
        key = active_connection(cfg).get("api_key", "")
        signature = (config["connectionId"], provider, config["model"], config["baseUrl"], key, config["networkMode"],
            json.dumps(config.get("modelReasoning", {}).get(config["model"]), sort_keys=True),
            json.dumps(config.get("nativeSearch"), sort_keys=True))
        if not force and signature == self.model_signature:
            return
        if not config["connections"]:
            apply_catalog_env(cfg)
        else:
            apply_connection_env(active_connection(cfg))
        previous_client, previous_compactor = engine.client, engine.compactor
        engine.switch_model_runtime(provider=provider, model=config["model"], api_base_url=config["baseUrl"], api_key=key, network_mode=config["networkMode"], persist=False)
        engine.config = engine.config.replace(model_connection_id=config["connectionId"])
        engine.reasoning_profile = copy.deepcopy(config.get("modelReasoning", {}).get(config["model"]))
        engine._sync_model_runtime_context()
        if previous_client is not None:
            await previous_client.close()
        if previous_compactor.client:
            await previous_compactor.client.close()
        self.model_signature = signature
        engine.model_selection = copy.deepcopy(self.model_selection)

    def capabilities(self):
        from xuloom.editions import profile
        configuration_directory = profile(self.skills.edition)["configurationDirectory"]
        definitions = self.agents.definitions()
        builtins = [{"name": name, "description": item.get("when_to_use", ""), "scope": "builtin", "valid": True, "shadowed": False} for name, item in definitions.items() if "path" not in item]
        return {"skills": self.skills.discover(), "agents": builtins + [{k: v for k, v in item.items() if k != "disallowed_tools"} for item in self.agents.discover()], "settings": {**self.skills.settings(), "projectSkillsRoot": str(self.cwd / configuration_directory / "skills"), "projectAgentsRoot": str(self.cwd / configuration_directory / "agents"), "globalSkillsRoot": str(self.skills.home / configuration_directory / "skills"), "globalAgentsRoot": str(self.skills.home / configuration_directory / "agents")}}

    def sessions(self):
        root = session_directory(self.cwd)
        items = []
        if not root.exists():
            return items
        def recent():
            for path in root.glob("*.json"):
                try:
                    yield path.stat().st_mtime, path
                except OSError:
                    # Another tab can move or delete a session after enumeration.
                    continue

        from heapq import nlargest
        for updated, path in nlargest(50, recent(), key=lambda row: row[0]):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                messages = raw if isinstance(raw, list) else raw.get("messages", [])
                if isinstance(messages, dict) and messages.get("format") == FORMAT:
                    title = messages.get("title", "")[:65] or "Untitled session"
                else:
                    history = self.history(messages)
                    title = next((m["text"][:65] for m in history if m["role"] == "user"), "Untitled session")
                if not isinstance(title, str):
                    continue
                title.encode("utf-8")
                items.append({"id": path.stem, "title": title, "updated": updated})
            except (OSError, ValueError, AttributeError, TypeError, LookupError, RecursionError):
                continue
        return items

    @staticmethod
    def history(messages, traces=()):
        return conversation_history(messages, traces)

    async def ask(self, kind, payload, *, explicit=False):
        if kind in {"permission", "plan_approval"} and self.approval_policy.mode == "full" and not explicit:
            return "allow"
        request_id = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        self.pending_kinds[request_id] = "explicit_permission" if explicit else kind
        self.emit({"type": kind, "requestId": request_id, **payload})
        try:
            return await future
        finally:
            self.pending.pop(request_id, None)
            self.pending_kinds.pop(request_id, None)
            self.emit({"type": "interaction_resolved", "requestId": request_id})

    async def permission(self, request):
        return await self.ask("permission", {"request": dataclasses.asdict(request)},
            explicit=bool(request.classifier_input.get("forced_prompt_reasons")))

    async def capture(self, input):
        if os.environ.get("XULOOM_REMOTE") == "1":
            return {"ok": False, "error": "SSH screenshots must render on the execution host; no local browser fallback is allowed"}
        request_id = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self.capture_pending[request_id] = future
        self.output({"type": "browser_capture", "requestId": request_id, "input": input})
        try:
            return await asyncio.wait_for(future, 45)
        finally:
            self.capture_pending.pop(request_id, None)
            self.output({"type": "browser_capture_cancel", "requestId": request_id})

    def check_start(self, generation, *, idle=True):
        if generation != self._stop_generation or self._stopping or self.protocol_shutdown.is_set():
            raise ValueError("Task stopped before startup completed")
        if self.attachment_guard.locked() or self.attachment_upload is not None or self.mcp_testing or self.busy():
            raise ValueError("A turn, attachment transfer or MCP operation is already running")
        if idle:
            self.require_idle()

    async def prepare_turn(self, *, idle=True):
        # Opening a session or connecting MCP may yield for seconds. A stop
        # invalidates every outstanding start, even if it had no turn_task yet.
        generation = self._stop_generation
        self.check_start(generation, idle=idle)
        engine = await self.ensure_engine(write=True)
        self.check_start(generation, idle=idle)
        return engine

    async def ensure_engine(self, write=False):
        async with self.engine_initialization:
            self._check_open()
            prepared = None
            if write and not getattr(self, "owned_worker_controller", False) and self.resume_id:
                if self.engine is not None:
                    # require_writer still checks the loaded revision before execution.
                    delegation = self.engine.tool_context.get("delegation", {})
                else:
                    from xuloom.core.session import SessionManager
                    from xuloom.core.session_lock import session_identity
                    path = session_directory(self.cwd) / (session_identity(self.resume_id) + ".json")
                    prepared = await asyncio.to_thread(SessionManager.read_snapshot, path)
                    delegation = prepared.state["metadata"].get("delegation", {})
                if delegation.get("authority_required"):
                    raise ValueError("此会话由原主代理控制，只能查看或创建独立分支；请返回主会话继续执行。")
            self._check_open()
            return await self._ensure_engine(write, prepared)

    def _create_engine(self):
        from xuloom.core.engine import QueryEngine
        return QueryEngine(cwd=str(self.cwd), permission_handler=self.permission, approval_policy=self.approval_policy,
                           collaboration_mode=self.collaboration_mode, execution_mode=self.execution_mode,
                           load_enabled_plugins=True)

    def _configure_engine(self, engine):
        """Execution hosts may constrain their role before any model request."""

    async def _connect_mcp(self, engine):
        return {} if self.side_chat or engine.execution_sandbox.enabled else await engine.mcp_bridge.load_and_connect()

    async def _ensure_engine(self, write=False, prepared=None):
        if self.engine is not None:
            if write:
                self.engine.require_writer()
            await self.sync_model(self.engine)
            self._check_open()
            if self.protocol_ready is not None:
                await asyncio.shield(self.protocol_ready)
            self._check_open()
            if self.config_stamp() != self.mcp_stamp:
                await self.reload_mcp()
            self._configure_engine(self.engine)
            return self.engine
        load_config_into_env()
        from xuloom.tools.lsp_tool import LspTool
        from xuloom.protocols.lsp_manager import LSPManager
        engine = self._create_engine()
        try:
            if self.resume_id:
                loaded = engine._load_session(self.resume_id, prepared) if prepared else engine.load_session(self.resume_id)
                if not loaded:
                    raise ValueError("Session could not be resumed")
            if write:
                if not getattr(self, "owned_worker_controller", False) and engine.tool_context.get("delegation", {}).get("authority_required"):
                    raise ValueError("此会话由原主代理控制，只能查看或创建独立分支；请返回主会话继续执行。")
                engine.require_writer()
            # Resolve this conversation's choice against the current credential
            # catalog. Another tab's selected model must not change this one.
            await self.sync_model(engine, force=True)
            self._check_open()
            for record in engine.subagent_registry:
                if record.get("status") == "running":
                    record["status"] = "interrupted"
            for member in engine.team_manager.get_non_lead_members():
                member.is_active = False
            engine.set_permission_handler(self.permission)
            engine.browser_manager.capture_callback = None if os.environ.get("XULOOM_REMOTE") == "1" else self.capture
            engine.tool_context.update(skill_registry=self.skills, agent_registry=self.agents, capability_event=self.emit, ask_user_callback=lambda questions: self.ask("questions", {"questions": questions}), plan_approval_callback=lambda content: self.ask("plan_approval", {"content": content}))
            lsp = LspTool()
            engine.lsp_manager = LSPManager(engine.session_cwd)
            engine.tool_context["lsp_manager"] = engine.lsp_manager
            lsp.context = engine.tool_context
            engine.latent_tools[lsp.name] = lsp
            self._configure_engine(engine)
        except BaseException:
            await engine.aclose()
            raise
        self.engine = engine
        self.protocol_ready = asyncio.get_running_loop().create_future()
        self.protocol_task = asyncio.create_task(self.protocol_lifetime(engine))
        await asyncio.shield(self.protocol_ready)
        self._check_open()
        self._configure_engine(engine)
        self.emit({"type": "session_started", "sessionId": engine.session_id, "model": engine.primary_model})
        return engine

    async def protocol_lifetime(self, engine):
        # MCP's context managers must be entered and exited by the same task.
        ready = self.protocol_ready
        try:
            while True:
                try:
                    active_mcp = self.mcp_names.intersection(engine.available_tools)
                    for name in self.mcp_names:
                        engine.available_tools.pop(name, None)
                        engine.latent_tools.pop(name, None)
                    self.mcp_names.clear()
                    if getattr(engine, "mcp_bridge", None):
                        await engine.mcp_bridge.cleanup()
                    engine.mcp_bridge = MCPBridge(str(self.mcp_store.path))
                    self.mcp_stamp = self.config_stamp()
                    tools = await self._connect_mcp(engine)
                    self.mcp_names = engine.register_mcp_tools(tools)
                    engine.activate_tools(active_mcp.intersection(self.mcp_names))
                    self.emit({"type": "mcp_changed", "snapshot": await asyncio.to_thread(self.mcp_snapshot)})
                    if not ready.done():
                        ready.set_result(True)
                except Exception:
                    self.emit({"type": "log", "text": "MCP configuration or connection failed; check the MCP panel"})
                    if not ready.done():
                        if ready is self.protocol_ready:
                            ready.set_result(True)
                        else:
                            ready.set_exception(ValueError("MCP configuration or connection failed; check the MCP panel"))
                ready = await self.mcp_requests.get()
                if ready is None:
                    break
        finally:
            if ready is not None and not ready.done():
                ready.cancel()
            while not self.mcp_requests.empty():
                queued = self.mcp_requests.get_nowait()
                if queued is not None:
                    queued.cancel()
            if getattr(engine, "mcp_bridge", None):
                await engine.mcp_bridge.cleanup()

    async def turn(self, text, selected_skills, mode, attachment_ids=None, prepared=None, resume_trace=None, takeover=False):
        receipt = None
        self.recorder = TurnRecorder(resume_trace)
        if resume_trace:
            self.emit({"type": "turn_resumed", "trace": copy.deepcopy(self.recorder.record)})
        self.emit({"type": "turn_started"})
        try:
            # Validate all selections before creating a turn or emitting loaded events.
            if prepared is None:
                for name in selected_skills:
                    self.skills.read(name)
            engine = await self.ensure_engine(write=True)
            from xuloom.desktop.attachments import prepare_attachments
            attachment_blocks, attachment_items = prepared[1] if prepared is not None else prepare_attachments(self.cwd, getattr(engine, "session_id", ""), attachment_ids or [])
            display_text = text
            if resume_trace:
                position = next(i for i, trace in enumerate(engine.turn_traces) if trace["id"] == resume_trace["id"])
                engine.turn_traces[position] = self.recorder.record
            else:
                engine.turn_traces.append(self.recorder.record)
            engine.active_turn_trace = self.recorder.record
            engine.set_mode(mode)
            options = {"input_blocks": [{"type": "text", "text": text}] + attachment_blocks, "attachments": attachment_items, "display_text": display_text} if attachment_items else {}
            if resume_trace: options["resume"] = True
            if takeover: options["takeover"] = True
            async for event in engine.submit_message(text, sys_print_callback=lambda text: self.emit({"type": "log", "text": str(text)}), selected_skills=selected_skills, **options):
                if event.get("type") == "final": receipt = event.get("result")
                if self.stop_requested and event.get("type") == "final":
                    continue
                if event.get("type") == "final" and not event.get("result", {}).get("ok", False):
                    from xuloom.core.run_result import failure_help
                    receipt = event.get("result", {})
                    help = failure_help(receipt.get("reason", "unknown"), receipt.get("diagnostic"))
                    self.emit({"type": "turn_error", "message": re.sub(r"\[/?bold red\]", "", event["text"]) + " " + help["message"], "result": receipt, "help": help})
                    continue
                self.emit(event)
            self.emit({"type": "sessions_changed", "sessions": self.sessions()})
        except asyncio.CancelledError:
            self.stop_requested = True
        except Exception as exc:
            self.emit({"type": "turn_error", "message": str(exc)})
        finally:
            if self.stop_requested:
                if self.engine and self.recorder.record["pendingText"].strip():
                    from xuloom.core.messages import create_assistant_message
                    partial = self.recorder.record["pendingText"]
                    # The prefix is already in the model transcript from the
                    # earlier stop. Persist only newly received text this time.
                    if self.recorder.answer_prefix and partial.startswith(self.recorder.answer_prefix):
                        partial = partial[len(self.recorder.answer_prefix):]
                    from xuloom.desktop.turns import visible_text
                    if partial.strip() and (not self.engine.messages or visible_text(self.engine.messages[-1]) != partial):
                        self.engine.messages.append(create_assistant_message(partial, stop_reason="interrupted"))
                        self.engine._sync_message_context()
                self.emit({"type": "turn_cancelled"})
            owner = self.engine if self.engine and self.engine.session_manager.owns_writer(self.engine.session_id) else None
            receipt = self._finish_turn(owner) or receipt
        return receipt or {"ok": False, "reason": "cancelled" if self.stop_requested else "error"}

    def _finish_turn(self, owner):
        """Publish completion only once the final trace has been checkpointed."""
        finished = {"type": "turn_finished"}
        failure = None
        try:
            self.recorder.accept(finished)
            if owner is not None:
                owner.active_turn_trace = None
                try:
                    saved = owner.persist_session_state()
                except Exception:
                    saved = False
                if not saved:
                    failure = {"ok": False, "reason": "persistence_error"}
                    self.emit({"type": "turn_error", "message": "本轮过程记录保存失败；请检查存储空间和权限。", "result": failure})
            self.output({"type": "turn_trace", "trace": copy.deepcopy(self.recorder.record)})
            self.output(finished)
            return failure
        finally:
            self.recorder = None

    def pricing(self, method, params):
        """Model prices and the task cost cap kept in ~/.xuloom/pricing.json (shared with the CLI)."""
        from xuloom.observability.cost import load_pricing_snapshot, pricing_path, save_pricing_settings, price_dict
        if method == "pricing.save":
            models = params.get("models") or {}
            if not isinstance(models, dict):
                raise ValueError("models must be an object of model -> prices")
            cap = params.get("maxCostUsd")
            if isinstance(cap, bool) or isinstance(params.get("maxCostCny"), bool):
                raise ValueError("Cost limits must be non-negative numbers, not booleans")
            options = {}
            if "maxCostCny" in params:
                cny = params["maxCostCny"]
                options["max_cost_cny"] = None if cny in (None, "") else float(cny)
            save_pricing_settings(models, None if cap in (None, "") else float(cap), **options)
        prices, cap, cny_cap = load_pricing_snapshot()
        engine = self.engine
        if method in {"pricing.save", "pricing.reload"} and engine is not None:
            # The open conversation uses the new prices and cap from its next request
            # (prices passed explicitly in EngineConfig still win, as at construction).
            from xuloom.observability.cost import ModelPrice
            merged = dict(prices)
            merged.update({str(name): ModelPrice.coerce(value) for name, value in (engine.config.model_prices or {}).items()})
            engine.cost_meter.prices = merged
            if engine.config.max_cost_usd is None:
                engine.cost_meter.limit_usd = cap
            if getattr(engine.config, "max_cost_cny", None) is None:
                engine.cost_meter.limit_cny = cny_cap
        return {"models": {name: price_dict(price) for name, price in prices.items()},
                "maxCostUsd": cap, "maxCostCny": cny_cap, "path": str(pricing_path()),
                "capFromEnvironment": bool(os.environ.get("XULOOM_MAX_COST_USD")),
                "cnyCapFromEnvironment": bool(os.environ.get("XULOOM_MAX_COST_CNY"))}

    async def dispatch(self, method, params):
        from xuloom.editions import edition, require_method
        from xuloom.desktop.bridge_protocol_rpc import dispatch_protocol_rpc
        from xuloom.desktop.bridge_workspace_rpc import dispatch_workspace_rpc
        from xuloom.desktop.rpc_params import validate_controls

        require_method(method)
        validate_controls(method, params)
        if self._initializing and method not in {"stop", "shutdown", "respond", "browser.capture_result"}:
            raise ValueError("Wait for the current session to finish opening")
        if method == "initialize":
            if self.engine_initialization.locked() or self.attachment_guard.locked() or self.pending:
                raise ValueError("Session operation already in progress")
            self.check_start(self._stop_generation)
            self._initializing = True
            try:
                _, value = await dispatch_workspace_rpc(self, method, params)
                return value
            finally:
                self._initializing = False
        if edition() == "core" and method in {"computerUse.get", "computerUse.set", "agents.pipeline", "task.readiness"}:
            raise ValueError("This capability is not included in Xuloom Core")

        handled, value = await dispatch_protocol_rpc(self, method, params)
        if handled:
            return value

        handled, value = await dispatch_workspace_rpc(self, method, params)
        if handled:
            return value

        if method == "prompt.takeover":
            return await self.takeover(params)
        if method in {"prompt.append", "prompt.withdraw"}:
            if self._taking_over:
                raise ValueError("正在切换指令，请稍候")
            if method == "prompt.append":
                if not self.busy() or self.engine is None:
                    raise ValueError("任务已结束，请直接发送新消息；补充内容仍保留在输入框中")
                return self.engine.queue_input(params.get("text"), params.get("requestId"))
            engine = await self.ensure_engine(write=True)
            from xuloom.core.steering import withdraw
            return withdraw(engine, params.get("requestId"))
        if method == "prompt.resume":
            engine = await self.prepare_turn()
            if getattr(engine, "goal", None) and engine.goal["status"] not in {"completed", "cancelled", "budget_exhausted"}:
                raise ValueError("请使用目标条的恢复操作继续当前目标")
            from xuloom.core.messages import original_user_message
            human = original_user_message(engine.messages)
            previous = next((trace for trace in reversed(engine.turn_traces)
                if trace.get("userMessageId") == (human or {}).get("_uuid")), None)
            from xuloom.desktop.turns import resumable_stream
            if not human or not previous or (previous.get("status") not in {"cancelled", "interrupted", "running"}
                                             and not resumable_stream(previous)):
                raise ValueError("当前没有可继续的已停止任务")
            self.stop_requested = False
            self.turn_task = asyncio.create_task(self.turn("", [], engine.get_mode(), resume_trace=copy.deepcopy(previous)))
            return {"started": True}
        if method == "prompt":
            if self.attachment_upload is not None:
                raise ValueError("Attachment upload has not finished; task was not submitted")
            if self.busy() or self.mcp_testing:
                raise ValueError("A turn or MCP connection operation is already running")
            attachment_ids = params.get("attachments", [])
            text = params.get("text", "").strip() or ("请查看这些附件。" if attachment_ids else "")
            if not text:
                raise ValueError("Message is empty")
            if params.get("mode", "normal") not in {"normal", "plan"}:
                raise ValueError("Invalid mode")
            selections = [(name, self.skills.read(name)) for name in params.get("skills", [])]
            from xuloom.desktop.attachments import prepare_attachments
            prepared_attachments = prepare_attachments(self.cwd, self.resume_id or (self.engine.session_id if self.engine else ""), attachment_ids)
            engine = await self.prepare_turn(idle=bool(params.get("replaceMessageId")))
            if params.get("replaceMessageId"):
                from xuloom.desktop.prompt_edit import replace_latest_turn
                replace_latest_turn(engine, params["replaceMessageId"])
                self.emit({"type": "turn_restarted", "history": self.history(engine.messages, engine.turn_traces), "text": text, "attachments": prepared_attachments[1]})
            self.stop_requested = False
            self.turn_task = asyncio.create_task(self.turn(text, params.get("skills", []), params.get("mode", "normal"), attachment_ids, (selections, prepared_attachments)))
            return {"started": True}
        if method == "respond":
            future = self.pending.get(params["requestId"])
            if future is None or future.done():
                raise ValueError("This interaction has already ended")
            future.set_result(params.get("answer"))
            return True
        if method == "shutdown":
            await self.close()
            return {"closed": True}
        if method == "stop":
            self._taking_over = False
            return await self.stop_turn()
        if method == "plugins.rpc":
            return {"methods": [{"name": name, **options} for name, (_, options) in sorted(self.plugin_rpc_methods().items())]}
        entry = self.plugin_rpc_methods().get(method)
        if entry is not None:
            return await entry[0](params, _PluginRpcContext(self))
        raise ValueError("Unknown method: " + method)

    async def takeover(self, params):
        engine, previous = self.engine, self.turn_task
        if self._taking_over or self.stop_requested or not engine or not previous or previous.done() or not self.recorder:
            raise ValueError("没有可接管的运行中任务")
        if getattr(engine, "goal", None) and engine.goal["status"] == "active":
            raise ValueError("请先暂停当前目标")
        # Save before touching the stream. The same request ID can promote an already
        # queued input without dispatching it twice after a lost acknowledgement.
        receipt = engine.queue_input(params.get("text"), params.get("requestId"))
        if receipt["status"] == "applied":
            return {**receipt, "started": False}
        self._taking_over = True
        engine.abort_event.set()
        try:
            await self.stop_turn()
            if not self._taking_over or self.turn_task is not previous or self.engine is not engine:
                return {**receipt, "started": False}
            self.require_idle()
            result = previous.result() if not previous.cancelled() else None
            if ((result or {}).get("reason") == "persistence_error" or not engine.last_persist_ok
                    or not engine.turn_traces or engine.turn_traces[-1].get("status") != "cancelled"):
                raise ValueError("无法确认上个任务已安全停止，新指令已保留，请检查后继续")
            if not any(item["id"] == receipt["id"] for item in engine.user_inbox):
                raise ValueError("未找到待接管的指令，请核对会话")
            self.stop_requested = False
            self.turn_task = asyncio.create_task(self.turn("", [], engine.get_mode(),
                resume_trace=copy.deepcopy(engine.turn_traces[-1]), takeover=True))
            return {**receipt, "started": True}
        finally:
            self._taking_over = False

    async def stop_turn(self):
        self._stop_generation += 1
        self._stopping += 1
        try:
            return await self._stop_turn()
        finally:
            self._stopping -= 1

    async def _stop_turn(self):
        from xuloom.desktop import attachment_transfer
        await attachment_transfer.cancel(self)
        self.stop_requested = self.busy()
        if self.engine and getattr(self.engine, "goal", None) and self.engine.goal["status"] == "active":
            self.engine.goal["status"], self.engine.goal["reason"] = "paused", "Stopped by user"
        for future in self.pending.values():
            future.cancel()
        for future in list(self.capture_pending.values()):
            future.cancel()
        self.emit({"type": "stop_state", "status": "running"})
        cleanup = []
        if self.engine:
            cleanup.append(asyncio.create_task(self.engine.request_abort()))
        if self.turn_task is not None and not self.turn_task.done():
            self.turn_task.cancel()
            cleanup.append(self.turn_task)
        results = await asyncio.gather(*cleanup, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                self.emit({"type": "stop_state", "status": "failed", "message": str(result)})
                raise result
        self.emit({"type": "stop_state", "status": "completed"})
        return True

    def plugin_rpc_methods(self):
        """RPC methods contributed by bundled and enabled plugins (built-in methods always win)."""
        if getattr(self, "_plugin_rpc", None) is None:
            from xuloom.plugins import default_plugin_names, load_plugins
            methods = {}
            try:
                for plugin in load_plugins(default_plugin_names(), strict=False):
                    if plugin.ok:
                        for name, handler in plugin.api.rpc_methods.items():
                            methods.setdefault(name, (handler, plugin.api.rpc_options[name]))
                        plugin.rollback_adapters()  # the bridge only needs RPC methods; engines register adapters
            except Exception as error:
                self.emit({"type": "operation_error", "message": f"插件配置无法读取：{error}"})
            self._plugin_rpc = methods
        return self._plugin_rpc

    async def pipeline_control(self, engine, params):
        self.emit({"type": "operation_started", "operation": "pipeline"})
        try:
            receipt = await engine.agents("pipeline", run_id=params.get("runId"), **params.get("spec", {}))
            if not receipt["ok"] or receipt["data"]["runs"][0]["status"] != "completed":
                self.emit({"type": "operation_error", "message": "流水线未完成，请查看运行树及子代理回执；中断操作不会自动重放。"})
        except asyncio.CancelledError:
            self.emit({"type": "operation_error", "message": "流水线已停止，已保存结果保留。"})
        except Exception as error:
            self.emit({"type": "operation_error", "message": str(error)})
        finally:
            self.emit({"type": "operation_finished", "operation": "pipeline"})

    async def goal_turn(self, engine):
        from xuloom.features import goals
        previous = engine.turn_traces[-1] if getattr(engine,'user_inbox',[]) and engine.turn_traces and engine.turn_traces[-1].get('status') in {'cancelled','error','interrupted'} else None
        self.recorder = TurnRecorder(previous)
        if previous: engine.turn_traces[-1] = self.recorder.record
        else: engine.turn_traces.append(self.recorder.record)
        engine.active_turn_trace = self.recorder.record
        self.emit({'type':'turn_resumed','trace':copy.deepcopy(self.recorder.record)} if previous else {"type": "managed_turn_started", "text": engine.goal["objective"]})
        async def emit(event): self.emit(event)
        try:
            goal = await goals.run(engine, emit)
            result = goal.get("last_result") or {}
            self.emit({"type": "final", "text": result.get("text", ""), "result": result})
            if goal["status"] in {"paused", "cancelled", "interrupted"}:
                self.emit({"type": "turn_cancelled"})
            elif goal["status"] not in {"completed", "awaiting_review"}:
                self.emit({"type": "turn_error", "message": goal["reason"]})
        except asyncio.CancelledError:
            self.emit({"type": "turn_cancelled"})
        except Exception as error:
            self.emit({"type": "turn_error", "message": str(error)})
        finally:
            self.emit({"type": "goal_changed", "goal": copy.deepcopy(engine.goal)})
            self._finish_turn(engine)

    async def close(self):
        self.protocol_shutdown.set()
        if self.oauth_task and not self.oauth_task.done():
            self.oauth_task.cancel()
            await asyncio.gather(self.oauth_task,return_exceptions=True)
        try:
            await self.dispatch("stop", {})
        finally:
            try:
                if self.protocol_task:
                    starting = self.protocol_ready is not None and not self.protocol_ready.done()
                    if starting or self.mcp_testing:
                        # Cancellation may arrive before the owner coroutine has
                        # even entered its try/finally. Wake its first waiter too.
                        if starting:
                            self.protocol_ready.cancel()
                        self.protocol_task.cancel()
                    elif not self.protocol_task.done():
                        self.mcp_requests.put_nowait(None)
                    results = await asyncio.gather(self.protocol_task, return_exceptions=True)
                    for result in results:
                        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError): raise result
            finally:
                if self.engine:
                    await self.engine.aclose()


def _wire_json(value):
    # Electron's JSON.parse rejects non-finite numbers. The text pipe also
    # cannot carry isolated UTF-16 surrogates from a split clipboard string.
    encoded = json.dumps(value, ensure_ascii=False, default=str, allow_nan=False)
    if not encoded.isascii():
        encoded.encode("utf-8")
    return encoded + "\n"


async def serve(bridge_factory=DesktopBridge):
    wire = sys.stdout
    sys.stdout = sys.stderr
    disconnected = False

    def send(line):
        nonlocal disconnected
        if disconnected:
            return
        try:
            wire.write(line)
            wire.flush()
        except (OSError, ValueError):
            # A broken transport must not interrupt cancellation or checkpointing.
            disconnected = True

    def emit(payload):
        if disconnected:
            return
        try:
            line = _wire_json({"event": payload})
        except Exception:
            line = _wire_json({"event": {"type": "protocol_error", "message": "Invalid engine event"}})
        send(line)
    bridge = bridge_factory(emit)
    requests = set()
    stdin_fd = sys.stdin.fileno()
    read_chunk = pipe_reader(stdin_fd)
    buffered = bytearray()
    async def handle(request):
        try:
            if not isinstance(request.get("method"), str):
                raise ValueError("Invalid RPC method")
            params = request.get("params")
            if params is not None and not isinstance(params, dict):
                raise ValueError("RPC parameters must be an object")
            try:
                _wire_json(request)
            except (ValueError, TypeError, RecursionError):
                raise ValueError("Invalid RPC text or number") from None
            result = await bridge.dispatch(request["method"], params or {})
            response = {"id": request["id"], "result": result}
        except asyncio.CancelledError:
            response = {"id": request["id"], "error": "Request cancelled", "errorCode": "cancelled"}
        except Exception as exc:
            from xuloom.core.session_lock import SessionBusyError, SessionConflictError
            from xuloom.core.run_result import PersistenceError
            code = "session_busy" if isinstance(exc, SessionBusyError) else "session_conflict" if isinstance(exc, SessionConflictError) else "persistence_error" if isinstance(exc, PersistenceError) else "invalid_request" if isinstance(exc, ValueError) else "error"
            try:
                detail = str(exc)
                custom = getattr(exc, "code", None)
                if custom in {"session_busy", "session_conflict", "persistence_error", "invalid_request"}:
                    code = custom
            except Exception:
                detail = ""
            response = {"id": request["id"], "error": detail or type(exc).__name__, "errorCode": code}
        try:
            line = _wire_json(response)
        except Exception:
            line = _wire_json({"id": request["id"], "error": "Invalid engine response", "errorCode": "error"})
        send(line)
    try:
        while not disconnected:
            # TextIOWrapper.readline holds its buffer lock while idle. Library
            # imports checking stdin.isatty() would then deadlock the agent loop.
            chunk = await asyncio.to_thread(read_chunk)
            if not chunk or disconnected:
                break
            # Scan only newly read bytes. Large attachment frames may span
            # hundreds of short pipe reads, including partial UTF-8 characters.
            offset = len(buffered)
            buffered.extend(chunk)
            start = 0
            while (end := buffered.find(b"\n", offset)) != -1:
                line = buffered[start:end]
                start = offset = end + 1
                try:
                    request = json.loads(line.decode("utf-8"))
                    if not isinstance(request, dict) or type(request.get("id")) not in (str, int):
                        raise ValueError("Invalid RPC identity")
                    if isinstance(request["id"], str):
                        request["id"].encode("utf-8")
                    task = asyncio.create_task(handle(request))
                    requests.add(task)
                    task.add_done_callback(requests.discard)
                except (ValueError, RecursionError):
                    emit({"type": "protocol_error", "message": "Invalid RPC request"})
            if start:
                del buffered[:start]
    finally:
        # SSH can stop draining stdout as soon as stdin reaches EOF. A final
        # trace can fill the pipe and prevent the worker from releasing its lease.
        disconnected = True
        try:
            await bridge.close()
        finally:
            for task in requests:
                task.cancel()
            await asyncio.gather(*requests, return_exceptions=True)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    asyncio.run(serve())
