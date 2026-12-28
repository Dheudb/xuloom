"""QueryEngine: the shared execution loop over explicit model connections, context and tools.

The engine is composed from focused mixins in :mod:`xuloom.core.engine_parts`; this module keeps
construction, runtime connection switching, lifecycle (open/close/abort) and the public entry points.
"""
import asyncio
import copy
import os
import uuid
import inspect
import logging
from typing import Any, List, Optional
from xuloom.agents.registry import AgentRegistry
from xuloom.agents.tasks import SubagentTasks
from xuloom.agents.team import TeamManager
from xuloom.branding import configuration_file
from xuloom.context.attachments import AttachmentCollector
from xuloom.context.context import ContextBuilder
from xuloom.context.file_state_cache import FileStateCache
from xuloom.context.memory_files import MemoryFileManager
from xuloom.core import tool_catalog
from xuloom.core.runtime_state import SHARED_MANAGER_FIELDS, ToolContext
from xuloom.core.receipt_store import ReceiptList, ToolIntent, ToolReceipt
from xuloom.core.hooks import HookManager
from xuloom.core.model_stream import AbortRequestedError, ModelStream
from xuloom.core.reasoning import configured_profile, normalize_profile, request_options
from xuloom.core.engine_parts.context import AuxiliaryGate
from xuloom.core.run_result import PersistenceError, RunResult, finish_run
from xuloom.core.session import SessionManager
from xuloom.core.session_lock import SessionConflictError
from xuloom.core.storage import artifact_directory, history_root
from xuloom.features.artifact_tracker import ArtifactTracker
from xuloom.features.auto_commit import AutoCommitManager
from xuloom.features.browser import BrowserSessionManager
from xuloom.features.content_replacement import ContentReplacementManager
from xuloom.features.incremental_write_queue import IncrementalWriteQueue
from xuloom.features.plans import PlanManager
from xuloom.features.structured_output import StructuredOutputManager
from xuloom.features.todos import TodoManager
from xuloom.features.ultraplan import UltraplanManager
from xuloom.features.verification import VerificationManager
from xuloom.features.workflow_completion import WorkflowCompletion
from xuloom.memory.extract_memories import MemoryExtractor
from xuloom.memory.memory import MemoryCompactor
from xuloom.memory.session_memory import SessionMemoryManager
from xuloom.protocols.lsp_manager import LSPManager
from xuloom.protocols.mcp_bridge import MCPBridge
from xuloom.security.permissions import PermissionManager
from xuloom.security.sandbox import SandboxManager
from xuloom.security.security_classifier import AutoSecurityClassifier
from xuloom.skills.registry import SkillRegistry
from xuloom.models.registry import client_adapter
from xuloom.core.engine_config import (
    EngineConfig,
    environment_api_key,
    environment_base_url,
    resolve_fallback_model,
    resolve_model_provider,
)
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.builtin import LATENT_TOOL_NAMES, default_tools
from xuloom.tools.lsp_tool import LspTool
from xuloom.utils.shell_tasks import ShellTaskManager
from xuloom.utils.vcr import VCRManager
_engine_logger = logging.getLogger("xuloom.core.engine")
__all__ = ["QueryEngine", "EngineConfig", "AbortRequestedError", "RunResult", "PersistenceError"]

from xuloom.core.engine_parts import (
    MessageNormalizationMixin,
    SessionPersistenceMixin,
    ContextManagementMixin,
    ReasoningMixin,
    ModesMixin,
    AutoCommitMixin,
    StatusMixin,
    ToolOrchestrationMixin,
    TurnLoopMixin,
    ModelSamplingMixin,
    UsageAccountingMixin,
    TurnRecoveryMixin,
)


class QueryEngine(
    MessageNormalizationMixin,
    SessionPersistenceMixin,
    ContextManagementMixin,
    ReasoningMixin,
    ModesMixin,
    AutoCommitMixin,
    StatusMixin,
    ToolOrchestrationMixin,
    TurnLoopMixin,
    ModelSamplingMixin,
    UsageAccountingMixin,
    TurnRecoveryMixin,
    ModelStream,
):
    """
    The shared execution loop over explicit model connections, context and tools.
    """
    # Set by xuloom.features.goals while a goal drives this engine (declared for type checkers only).
    _goal_task: Optional[asyncio.Task]
    _goal_turn_task: Optional[asyncio.Task]
    _shared_managers: dict[str, Any]
    session_manager: SessionManager
    sync_tool_jobs: dict[asyncio.Future, str]
    sandbox_manager: SandboxManager
    browser_manager: BrowserSessionManager
    shell_task_manager: ShellTaskManager
    memory_file_manager: MemoryFileManager
    lsp_manager: LSPManager
    artifact_tracker: ArtifactTracker
    incremental_write_queue: IncrementalWriteQueue
    content_replacement_manager: ContentReplacementManager

    def __init__(self, config: Optional[EngineConfig] = None, /, *, permission_handler=None,
                 _shared_managers=None, **options):
        """Create an engine from an :class:`EngineConfig` and/or keyword options.

        ``QueryEngine(EngineConfig(model=...))`` and ``QueryEngine(model=...)`` are
        equivalent; keyword options override fields of ``config``. Environment
        defaults are applied once by :meth:`EngineConfig.resolved` and the result
        is available as ``engine.config``.
        """
        if config is not None and not isinstance(config, EngineConfig):
            raise TypeError("QueryEngine expects an EngineConfig; pass other settings as keyword options")
        self._shared_managers = dict(_shared_managers or {})
        if self._shared_managers.keys() - SHARED_MANAGER_FIELDS or any(
                manager is None for manager in self._shared_managers.values()):
            raise ValueError("Invalid shared runtime managers")
        config = (config or EngineConfig()).replace(**options)
        # Plugins load first: they may register the model adapter named by the config.
        self._tool_bindings: list[BaseAgenticTool] = []
        self.plugins = self._load_plugins(config)
        try:
            config = config.resolved()
            self.config: EngineConfig = config
            self._init_model_runtime(config)
            self.agent_id: str = config.agent_id or str(uuid.uuid4())
            self.parent_agent_id: str | None = config.parent_agent_id
            self.agent_depth: int = config.agent_depth
            self.agent_role: str = config.agent_role
            self._init_managers(config, permission_handler)
            self._protocol_start_lock = asyncio.Lock()
            self.mcp_bridge: MCPBridge | None = None
            self._init_tools(config)
            self._init_tool_context(permission_handler)
            self._init_observability(config)
            for tool in config.extra_tools:
                self.register_tool(tool)
            self._apply_plugins()
        except BaseException:
            # A failed construction leaves no plugin adapters or open clients behind.
            self._release_tool_bindings()
            for plugin in reversed(self.plugins):
                plugin.rollback_adapters()
            self._discard_model_clients()
            raise

    def _load_plugins(self, config: EngineConfig):
        """Load explicit plugins (errors raise), then bundled and user-enabled plugins (errors are recorded)."""
        from xuloom.plugins import LoadedPlugin, default_plugin_names, load_plugins
        loaded = load_plugins(config.plugins, strict=True)
        explicit = {item.name for item in loaded}
        try:
            names = default_plugin_names(bundled=config.bundled_plugins, user=config.load_enabled_plugins,
                                         exclude=explicit | set(config.disabled_plugins), edition=config.edition)
        except Exception as error:
            return loaded + [LoadedPlugin("plugins.json", "", None, None, f"{type(error).__name__}: {error}")]
        return loaded + load_plugins(names, strict=False)

    def _apply_plugins(self):
        """Install plugin tools, hooks and Skill/Subagent directories, one plugin at a time, all-or-nothing."""
        skills = self.tool_context["skill_registry"]
        agents = self.tool_context["agent_registry"].skills
        for plugin in self.plugins:
            if not plugin.ok:
                continue
            tools, hooks, roots, exporters = [], [], [], []
            binding_start = len(self._tool_bindings)
            try:
                for tool, latent in plugin.api.tools:
                    if tool.name in self.config.disabled_tools:
                        continue  # the host's disabled_tools also covers plugin tools
                    tools.append(self.register_tool(tool, latent=latent))
                for event, callback, tool_filter, modes in plugin.api.hooks:
                    hooks.append(self.hook_manager.register(event, callback, tools=tool_filter, modes=modes))
                for exporter in plugin.api.trace_exporters:
                    self.tracer.add_exporter(exporter)
                    exporters.append(exporter)
                for registry in (skills, agents):
                    for kind, directories in (("skills", plugin.api.skill_dirs), ("agents", plugin.api.agent_dirs)):
                        for directory in directories:
                            registry.plugin_roots[kind].append(directory)
                            roots.append((registry.plugin_roots[kind], directory))
            except Exception as error:
                self._release_tool_bindings(binding_start)
                for name in tools:
                    self.available_tools.pop(name, None)
                    self.latent_tools.pop(name, None)
                    self.activated_tools.discard(name)
                for handle in hooks:
                    self.hook_manager.unregister(handle)
                for exporter in exporters:
                    self.tracer.remove_exporter(exporter)
                for bucket, directory in roots:
                    bucket.remove(directory)
                plugin.rollback_adapters()
                if plugin.source == "object":
                    raise
                plugin.error = f"{type(error).__name__}: {error}"
                _engine_logger.warning("Plugin %s was not applied: %s", plugin.name, plugin.error)
                if any(client_adapter(client) in plugin.api.adapters for client in self._model_clients()):
                    # The model itself comes from the failed plugin: never run it without the
                    # rest of the plugin (e.g. its protective hooks).
                    from xuloom.plugins import PluginError
                    raise PluginError(f"Plugin {plugin.name!r} provides this engine's model adapter "
                                      f"but failed to load: {plugin.error}") from error
        # Workers inherit the same plugin set without re-reading the user's enabled list.
        self.tool_context["plugin_specs"] = tuple(plugin.spec for plugin in self.plugins if plugin.ok)

    def _init_observability(self, config: EngineConfig):
        """Tracer (config + environment exporters) and cost meter (prices + task cap)."""
        from xuloom.observability import CostMeter, Tracer, environment_exporters
        from xuloom.observability.cost import load_pricing_snapshot
        # A damaged file may contain a saved spending cap: never turn it into unlimited execution.
        prices, file_cap, cny_cap = load_pricing_snapshot()
        self.tracer = Tracer(tuple(config.trace_exporters) + tuple(environment_exporters()))
        prices.update(config.model_prices or {})
        # EngineConfig / XULOOM_MAX_COST_USD win over the cap saved in pricing.json (desktop settings).
        self.cost_meter = CostMeter(prices, limit_usd=config.max_cost_usd if config.max_cost_usd is not None else file_cap,
                                    limit_cny=config.max_cost_cny if config.max_cost_cny is not None else cny_cap)
        if not isinstance(getattr(self, "session_cost", None), dict):
            self.session_cost = {"usd": 0.0, "unpriced_requests": 0}
        self._owns_observability = True
        self.response_recorder = None
        if config.record_responses and self.agent_depth == 0:
            from xuloom.testing.models import ResponseRecorder
            self.response_recorder = ResponseRecorder(config.record_responses, model=self.primary_model,
                                                      provider=self.model_provider)
        self.tool_context["tracer"] = self.tracer
        self.tool_context["cost_meter"] = self.cost_meter

    def share_observability(self, context: dict) -> None:
        """Use the parent's tracer and cost meter (subagents): spans nest, costs count against one task cap."""
        tracer, meter = context.get("tracer"), context.get("cost_meter")
        if tracer is not None:
            self.tracer = self.tool_context["tracer"] = tracer
        if meter is not None:
            self.cost_meter = self.tool_context["cost_meter"] = meter
        self._owns_observability = tracer is None

    def _model_clients(self):
        clients = [getattr(self, "client", None), getattr(getattr(self, "compactor", None), "client", None)]
        clients += list(getattr(self, "_retired_model_clients", []))
        return [client for client in clients if client is not None]

    def _discard_model_clients(self):
        """Close clients of an engine whose construction failed (no aclose() will follow)."""
        from xuloom.models.registry import unbind_client
        for client in self._model_clients():
            try:
                closing = client.close()
                if inspect.isawaitable(closing):
                    try:
                        asyncio.get_running_loop().create_task(closing)  # type: ignore[arg-type]  # client.close() returns a coroutine
                    except RuntimeError:
                        asyncio.run(closing)  # type: ignore[arg-type]
            except Exception:
                pass
            unbind_client(client)

    @property
    def plugin_errors(self):
        return {plugin.name: plugin.error for plugin in self.plugins if not plugin.ok}

    def _init_model_runtime(self, config: EngineConfig):
        """Bind the model connection, reasoning profile and thinking defaults."""
        from xuloom.security.execution import ExecutionSandbox
        from xuloom.core.network import model_network_mode
        self.session_cwd = config.cwd
        self.execution_sandbox = ExecutionSandbox(self.session_cwd, config.execution_mode)
        self.collaboration_mode = config.collaboration_mode
        self.reasoning_effort = config.reasoning_effort
        self.model_provider = config.model_provider
        self.api_base_url = config.api_base_url
        self._api_key = config.api_key
        self.network_mode = model_network_mode(config.network_mode)
        self._retired_model_clients = []
        self.local_tokenizer_path = config.local_tokenizer_path
        self.primary_model = config.model
        # A resolved role binding supplies an exact account contract, including
        # explicit unknown capabilities. Do not guess another same-URL account.
        model_contract = config.model_contract
        self._model_contract = copy.deepcopy(dict(model_contract)) if model_contract is not None else None
        profile = model_contract.get("reasoning") if model_contract is not None else configured_profile(self.model_provider, self.primary_model, self.api_base_url)
        self.reasoning_profile = normalize_profile(profile, self.model_provider) if profile is not None else None
        if self.reasoning_effort and self.model_provider != "openai" and self.reasoning_profile is None:
            raise ValueError("Anthropic effort requires an explicit model reasoning profile")
        if self.reasoning_profile is not None:
            request_options(self.reasoning_profile, self.model_provider, effort_override=self.reasoning_effort)
        self.fallback_model = config.fallback_model
        self.model = self.primary_model
        self.client = self._build_model_client()
        thinking_config, mode_thinking_overrides = config.thinking_config, config.mode_thinking_overrides
        self._thinking_config_explicit: bool = thinking_config is not None or bool(mode_thinking_overrides)
        self.default_thinking_config = self._normalize_thinking_config(
            thinking_config if thinking_config is not None else {"type": "adaptive", "display": "summarized"}
        )
        normalized_mode_overrides = {
            "plan": {"type": "disabled"},
        }
        for mode_name, mode_config in dict(mode_thinking_overrides or {}).items():
            normalized = self._normalize_thinking_config(mode_config)
            if normalized is None:
                normalized_mode_overrides.pop(str(mode_name), None)
            else:
                normalized_mode_overrides[str(mode_name)] = normalized
        self.mode_thinking_overrides: dict[str, dict] = normalized_mode_overrides

    def _init_managers(self, config: EngineConfig, permission_handler):
        """Create per-session managers (context, hooks, memory, permissions, storage, ...)."""
        approval_policy = config.approval_policy
        self.context_builder = ContextBuilder(self.session_cwd)
        self.context_builder.isolated = self.execution_sandbox.enabled
        self.hook_manager = HookManager(cwd=self.session_cwd)
        self.hook_manager.execution_sandbox = self.execution_sandbox
        self.session_id: str = str(uuid.uuid4())
        self.compactor = MemoryCompactor(
            model=self.fallback_model or self.primary_model,
            provider=self.model_provider,
            api_base_url=self.api_base_url,
            local_tokenizer_path=self.local_tokenizer_path,
            api_key=self._api_key,
            network_mode=self.network_mode,
            request_owner=self._request_owner,
        )
        self.compactor.usage_callback = self._record_auxiliary_usage
        self.compactor.request_guard = AuxiliaryGate(self)
        self.native_context = None
        self.last_compaction = None
        self.context_calibration: dict = {}
        self.auxiliary_usage: dict = {}
        self.plan_manager = PlanManager(session_id=self.session_id)
        self.structured_output_manager = StructuredOutputManager()
        self.security_classifier = AutoSecurityClassifier()
        self.permission_manager = PermissionManager(
            permission_handler,
            config_path=configuration_file(self.session_cwd, "permissions.json"),
            mode_getter=self.plan_manager.get_mode,
            state_change_callback=self.persist_session_state,
            classifier_manager=self.security_classifier,
            session_id_getter=lambda: self.session_id,
            approval_policy=approval_policy,
        )
        self.todo_manager = TodoManager()
        self.subagent_registry: list[dict] = []
        self.in_progress_tools: dict[str, ToolIntent] = {}
        self.recent_tool_activity: list[ToolReceipt] = ReceiptList()
        self.goal = None
        self.scheduled_deliveries: dict = {}
        self.user_inbox: list[dict] = []
        self.applied_user_inputs: dict = {}
        self.user_input_event: asyncio.Event = asyncio.Event()
        self.loop_transition_history: list[dict] = []
        self.token_usage_history: list[dict] = []
        self.post_sampling_history: list[dict] = []
        self.turn_traces: list[dict] = []
        self.active_turn_trace = None
        self.session_token_usage: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        }
        
        self.messages: list[dict] = []
        self._compact_boundary_index: int = 0
        self._tool_result_budget_chars: int = int(os.environ.get("XULOOM_TOOL_RESULT_BUDGET_CHARS", "0")) or 200000
        shared = self._shared_managers
        self._owned_session_manager: Optional[SessionManager]
        if "session_manager" in shared:
            self._owned_session_manager = None
            self.session_manager = shared["session_manager"]
        else:
            self._owned_session_manager = SessionManager(cwd=self.session_cwd)
            self.session_manager = self._owned_session_manager
        self.last_persist_ok: bool = True
        self.last_persist_error: str = ""
        self._last_reported_persist_error: str = ""
        self.subagent_state_lock: asyncio.Lock = asyncio.Lock()
        self._active_agent_calls: int = 0
        self.model_request_attempts: int = 0
        self.abort_event: asyncio.Event = asyncio.Event()
        self.sync_tool_jobs = shared["sync_tool_jobs"] if "sync_tool_jobs" in shared else {}
        self.active_run_task: asyncio.Task | None = None
        self.active_streaming_tool_entries = []
        self.active_stream = None
        self.sandbox_manager = shared["sandbox_manager"] if "sandbox_manager" in shared else SandboxManager(cwd=self.session_cwd)
        runtime_root = history_root(self.session_cwd)
        self.browser_manager = (shared["browser_manager"] if "browser_manager" in shared else
                                BrowserSessionManager(artifact_dir=str(runtime_root / "browser")))
        self.shell_task_manager = (shared["shell_task_manager"] if "shell_task_manager" in shared else
                                   ShellTaskManager(log_dir=str(runtime_root / "shell-tasks")))
        self.memory_file_manager = (shared["memory_file_manager"] if "memory_file_manager" in shared else
                                    MemoryFileManager(cwd=self.session_cwd))
        if "lsp_manager" in shared:
            self.lsp_manager = shared["lsp_manager"]
        self.session_memory_manager = SessionMemoryManager(
            session_id=self.session_id,
            compactor=self.compactor,
            on_update=lambda: self.persist_session_state(),
        )
        self.memory_extractor = MemoryExtractor(
            compactor=self.compactor,
            project_dir=self.session_cwd,
            on_update=lambda: self.persist_session_state(),
        )
        self.file_state_cache = FileStateCache()
        self.artifact_tracker = shared["artifact_tracker"] if "artifact_tracker" in shared else ArtifactTracker()
        self.incremental_write_queue = (shared["incremental_write_queue"] if "incremental_write_queue" in shared
                                        else IncrementalWriteQueue())
        self.vcr_manager = VCRManager(cassette_dir=str(runtime_root / "vcr"))
        self.auto_commit_manager = AutoCommitManager(state_change_callback=self.persist_session_state)
        self.content_replacement_manager = (shared["content_replacement_manager"] if "content_replacement_manager" in shared else
            ContentReplacementManager(base_dir=str(artifact_directory(self.session_cwd)), session_id=self.session_id))
        self.ultraplan_manager = UltraplanManager()
        self.team_manager = TeamManager()
        self.attachment_collector = AttachmentCollector()
        self.verification_manager = VerificationManager()
        self.coordinator_mode: bool = False

    def _init_tools(self, config: EngineConfig):
        """Install the built-in tool set; latent tools stay hidden until activated."""
        all_tools = default_tools(edition=config.edition)
        for name in config.disabled_tools:
            all_tools.pop(name, None)
        self.builtin_tool_names: frozenset[str] = frozenset(all_tools)
        self.available_tools: dict[str, BaseAgenticTool] = {
            name: tool for name, tool in all_tools.items() if name not in LATENT_TOOL_NAMES
        }
        self.latent_tools: dict[str, BaseAgenticTool] = {
            name: tool for name, tool in all_tools.items() if name in LATENT_TOOL_NAMES
        }
        self.activated_tools: set[str] = set()

    def _init_tool_context(self, permission_handler):
        """Build the shared context handed to every tool and wire runtime callbacks."""
        from xuloom.core import tool_names
        shared = self._shared_managers
        self.tool_context: ToolContext = ToolContext(self, {
            "edition": self.config.edition,
            "agent_id": self.agent_id,
            "workflow_completion": WorkflowCompletion(),
            "skill_registry": SkillRegistry(self.session_cwd, edition=self.config.edition),
            "agent_registry": AgentRegistry(self.session_cwd, edition=self.config.edition),
            "subagent_tasks": SubagentTasks(),
            "read_file_state": {},
            "user_input_event": self.user_input_event,
            "engine_available_tools": self.available_tools,
            "agent_reference": self._clean_roles_for_api,
            "disabled_tools": lambda: self.config.disabled_tools,
            "latent_tools_registry": self.latent_tools,
            "model_tool_names": lambda: set(tool_catalog.visible(self)),
            "discovery_view": lambda: tool_names.discovery(self),
            "activate_tools": self.activate_tools,
            "permission_handler": permission_handler,
            "pipelines": {},
            "coordinate_agents": self.agents,
            "persist_pipeline": self.persist_session_state,
            "register_subagent_record": self.register_subagent_record,
            "team_manager": self.team_manager,
            "memory_file_manager": self.memory_file_manager,
            "command_sessions": (shared["command_sessions"] if "command_sessions" in shared
                                 else self._new_command_sessions(self.session_id)),
            "reasoning_effort": self.reasoning_effort,
            "reasoning_profile": copy.deepcopy(self.reasoning_profile),
            "api_base_url": self.api_base_url,
        })
        self.set_collaboration_mode(self.collaboration_mode, persist=False)
        if "lsp_manager" in shared:
            self.tool_context["lsp_manager"] = self.lsp_manager
        self.execution_sandbox.notify = lambda event: self.tool_context["capability_event"](event) if callable(self.tool_context.get("capability_event")) else None
        self._sync_model_runtime_context()
        if self.config.edition != "core":
            from xuloom.features.schedules import add as add_schedule
            self.tool_context["schedule_add"] = lambda prompt, **options: add_schedule(self, prompt, **options)
        for t in self.available_tools.values():
            t.context = self.tool_context
        for t in self.latent_tools.values():
            t.context = self.tool_context

    def set_permission_handler(self, permission_handler):
        self.permission_manager.set_prompt_handler(permission_handler)
        self.tool_context["permission_handler"] = permission_handler

    def switch_model_runtime(self, *, provider: Optional[str] = None, model: Optional[str] = None,
                             api_base_url: Optional[str] = None, api_key: Optional[str] = None,
                             network_mode: Optional[str] = None, persist: bool = True) -> dict:
        """Switch atomically in memory; a failed checkpoint retains the original runtime."""
        self._assert_open()
        if self.has_active_turn():
            raise ValueError("Finish or stop the current turn before changing the model connection")
        fields = ("model_provider", "primary_model", "model", "api_base_url", "_api_key", "network_mode",
                  "_model_contract", "fallback_model", "reasoning_profile", "reasoning_effort",
                  "_thinking_config_explicit", "client", "compactor", "context_calibration", "native_context",
                  "config", "_compact_boundary_index")
        previous = {name: getattr(self, name) for name in fields}
        slots = self.tool_context.checkpoint_slots()
        messages, context = self.messages, slots.copy()
        retired = list(self._retired_model_clients)
        self.messages = copy.deepcopy(messages)
        try:
            result = self._switch_model_runtime(provider=provider, model=model, api_base_url=api_base_url,
                api_key=api_key, network_mode=network_mode, persist=persist)
            self._sync_message_context()
            return result
        except BaseException:
            candidates = [*self._retired_model_clients, self.client, self.compactor.client]
            for name, value in previous.items():
                setattr(self, name, value)
            self.messages = messages
            slots.clear()
            slots.update(context)
            self._retired_model_clients = retired
            # New async clients are closed by aclose; never retire the restored active clients.
            for client in candidates:
                if (client is not None and client is not self.client and client is not self.compactor.client
                        and not any(client is old for old in self._retired_model_clients)):
                    self._retired_model_clients.append(client)
            for manager in (self.session_memory_manager, self.memory_extractor):
                manager.compactor = self.compactor
            raise

    def _switch_model_runtime(
        self,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        api_base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        network_mode: Optional[str] = None,
        persist: bool = True,
    ) -> dict:
        """
        Hot-swap the model provider, model name, API base URL, and/or API key at runtime.
        Returns a dict with the new effective configuration.
        """
        self._assert_open()
        workers = self.tool_context.get("subagent_tasks")
        if workers and any(not task.done() for task in workers.tasks.values()):
            raise ValueError("Finish or cancel owned workers before changing the model connection")
        from xuloom.core.network import model_network_mode, create_model_client
        next_network = model_network_mode(network_mode if network_mode is not None else self.network_mode)
        next_provider = self._resolve_model_provider(provider or self.model_provider, model or self.primary_model)
        next_model = model if model is not None else self.primary_model
        next_base = api_base_url if api_base_url is not None else (self.api_base_url if next_provider == self.model_provider else environment_base_url(next_provider))
        next_key = api_key if api_key is not None else (self._api_key if next_provider == self.model_provider else environment_api_key(next_provider))
        connection_changed = (next_provider, next_base, next_key) != (self.model_provider, self.api_base_url, self._api_key)
        route_changed = connection_changed or next_model != self.primary_model
        next_fallback = self._resolve_fallback_model(None, provider=next_provider, primary_model=next_model)
        next_profile = configured_profile(next_provider, next_model, next_base)
        next_client = create_model_client(provider=next_provider, model=next_model, api_base_url=next_base, api_key=next_key, network_mode=next_network, request_owner=self._request_owner)
        try:
            next_compactor = MemoryCompactor(model=next_fallback or next_model, provider=next_provider,
                api_base_url=next_base, local_tokenizer_path=self.local_tokenizer_path, api_key=next_key, network_mode=next_network, request_owner=self._request_owner)
        except BaseException:
            self._retired_model_clients.append(next_client)
            raise
        if next_provider != self.model_provider or next_model != self.primary_model or next_profile != self.reasoning_profile:
            self._strip_thinking_signatures_from_history()
        self._retired_model_clients = [client for client in self._retired_model_clients if not client.is_closed]
        self._retired_model_clients.extend(client for client in (self.client, self.compactor.client) if client and not client.is_closed)
        self.model_provider, self.primary_model, self.model = next_provider, next_model, next_model
        self.api_base_url, self._api_key, self.network_mode = next_base, next_key, next_network
        self._model_contract = None
        self.fallback_model = next_fallback
        self.reasoning_profile = next_profile
        self.reasoning_effort = None  # Per-model controls must not leak from the previous model.
        self._thinking_config_explicit = False
        for manager in (self.session_memory_manager, self.memory_extractor):
            manager.cancel_pending()
        self.client, self.compactor = next_client, next_compactor
        self.compactor.usage_callback = self._record_auxiliary_usage
        self.compactor.request_guard = AuxiliaryGate(self)
        self.context_calibration = {}
        from xuloom.context.compaction import configured as context_settings
        if self.native_context and (route_changed or context_settings(self)["backend"] != "openai-responses"):
            # The canonical opaque state is route-specific; raw local messages stay portable.
            self.messages = [message for message in self.messages if message.get("_origin") != "compaction"]
            for message in self.messages: message.pop("_responses_output", None)
            self.native_context = None
            self._update_compact_boundary()
        if route_changed:
            for message in self.messages: message.pop("_responses_output", None)
        self.config = self.config.replace(
            model_provider=next_provider, model=next_model, api_base_url=next_base, api_key=next_key,
            network_mode=next_network, fallback_model=next_fallback, model_contract=None, reasoning_effort=None,
            model_connection_id=None if connection_changed else self.config.model_connection_id)
        self._sync_model_runtime_context()
        if persist and not self.persist_session_state():
            raise PersistenceError("Model selection checkpoint failed; the previous runtime was restored.")

        return {
            "provider": self.model_provider,
            "model": self.primary_model,
            "api_base_url": self.api_base_url or "(default)",
            "has_api_key": bool(self._api_key),
        }

    def _sync_model_runtime_context(self):
        self.tool_context.pop("request_model", None)
        self.compactor.usage_callback = self._record_auxiliary_usage
        self.compactor.request_guard = AuxiliaryGate(self)
        self.compactor.window_limit = lambda: __import__("xuloom.context.compaction", fromlist=["policy"]).policy(self, self.compactor.model)["window"]
        self.tool_context["context_profile"] = lambda: __import__("xuloom.context.compaction", fromlist=["configured"]).configured(self)
        for name in ("session_memory_manager", "memory_extractor"):
            manager = getattr(self, name, None)
            if manager is not None:
                manager.compactor = self.compactor
        self.tool_context["api_base_url"] = self.api_base_url
        self.tool_context["reasoning_effort"] = self.reasoning_effort
        self.tool_context["reasoning_profile"] = copy.deepcopy(self.reasoning_profile)
        # Internal callable only: never place credentials into serializable
        # tool descriptions, worker records or checkpoint metadata.
        from xuloom.observability.cost import runtime_connection
        self.tool_context["pricing_connection_id"] = runtime_connection(self)
        self.tool_context["model_client_options"] = lambda: {"api_key": self._api_key, "network_mode": self.network_mode}
        self.tool_context["model_input_contract"] = self._input_contract
        from xuloom.tools.native_search import configured, normalize
        search = (self._model_contract or {}).get('search') if self._model_contract is not None else configured(
            self.model_provider, self.primary_model, self.api_base_url, self._api_key, connection_id=self.config.model_connection_id)
        def search_profile():
            if self._model_contract is not None:
                return normalize(search)  # Frozen workers never acquire a new automatic route.
            from xuloom.core.config import load_config
            from xuloom.tools.search_routing import resolve_profile
            return resolve_profile(load_config(decrypt_secrets=False), search, self.model_provider, self.primary_model, self.api_base_url)
        self.tool_context['native_search_options'] = lambda: {
            'profile': search_profile(), 'model': self.primary_model, 'base_url': self.api_base_url or str(getattr(self.client, 'base_url', '')),
            'api_key': self._api_key, 'network_mode': self.network_mode, 'owner': self._request_owner}

    def _resolve_model_provider(self, provider: Optional[str] = None, model: Optional[str] = None) -> str:
        return resolve_model_provider(provider, model)

    def _resolve_fallback_model(self, fallback_model: Optional[str], *, provider=None, primary_model=None) -> str:
        provider = provider if provider is not None else self.model_provider
        primary_model = primary_model if primary_model is not None else self.primary_model
        return resolve_fallback_model(provider, fallback_model, primary_model)

    def _build_model_client(self):
        from xuloom.core.network import create_model_client
        return create_model_client(provider=self.model_provider, model=self.primary_model,
            api_base_url=self.api_base_url, api_key=self._api_key, network_mode=self.network_mode, request_owner=self._request_owner)

    def _model_adapter(self):
        """The adapter that created this engine's client (fixed for the client's lifetime)."""
        from xuloom.models.registry import client_adapter, get_adapter
        return client_adapter(self.client) or get_adapter(self.model_provider)

    def _request_owner(self):
        return getattr(self, "tool_context", {}).get("delegation", {}).get("owner_session_id") or self.session_id

    def _input_contract(self, model):
        from xuloom.core.model_inputs import configured_inputs
        if self._model_contract is not None and model == self.primary_model:
            return self._model_contract.get("inputs")
        return configured_inputs(self.model_provider, model, self.api_base_url)

    @property
    def is_configured(self) -> bool:
        """Check if minimum configuration (provider + model) is present."""
        return bool(self.model_provider and self.primary_model)

    _sync_tool_close_timeout = 3.0

    def _pending_sync_tools(self):
        return {job for job, owner in self.sync_tool_jobs.items()
                if not job.done() and (not self.agent_depth or owner == self.agent_id)}

    def has_active_turn(self) -> bool:
        abort_task = getattr(self, "_abort_task", None)
        return (bool(self._pending_sync_tools()) or bool(getattr(self, "_context_compacting", False)) or bool(getattr(self, "_stream_cleanup_active", False))
                or abort_task is not None and (not abort_task.done() or abort_task.cancelled() or abort_task.exception() is not None)
                or self.active_run_task is not None and not self.active_run_task.done())

    def queue_input(self, text: str, request_id=None):
        from xuloom.core.steering import enqueue
        return enqueue(self, text, request_id)

    async def request_abort(self) -> bool:
        task = getattr(self, "_abort_task", None)
        if task is None or task.done():
            task = self._abort_task = asyncio.create_task(self._abort_owned_work())
        # Stop belongs to the engine, not to whichever UI/RPC caller waits for it.
        return await asyncio.shield(task)

    async def _abort_owned_work(self) -> bool:
        commands = self.tool_context["command_sessions"]
        owner = self.agent_id if self.agent_depth else None
        had_commands = commands.has_active(owner)
        try:
            return await self._abort_turn() or had_commands
        finally:
            # Includes idle engines whose last answer left an owned command running.
            await commands.close(owner=owner)

    async def _abort_turn(self) -> bool:
        self.abort_event.set()
        memory_jobs = [manager.cancel_pending() for manager in (self.session_memory_manager, self.memory_extractor)]
        await asyncio.gather(*(task for task in memory_jobs if task is not None), return_exceptions=True)
        workers = self.tool_context.get("subagent_tasks")
        had_workers = bool(workers and any(not task.done() for task in workers.tasks.values()))
        # A failed worker receipt must not strand other owned work. Report
        # the cleanup error only after the shell and active turn have drained.
        try:
            try:
                if workers:
                    await workers.close()
            finally:
                await self.shell_task_manager.close(owner=self.agent_id if self.agent_depth else None)
        finally:
            stopped_turn = await self._stop_active_turn()
        return stopped_turn or had_workers

    async def _stop_active_turn(self) -> bool:
        if (not getattr(self, "_context_compacting", False) and not getattr(self, "_stream_cleanup_active", False)
                and (self.active_run_task is None or self.active_run_task.done())):
            return False

        self.abort_event.set()

        if self.active_stream is not None:
            try:
                await self.active_stream.close()
            except Exception:
                pass

        if self.active_streaming_tool_entries:
            await self._cancel_streaming_tool_tasks(self.active_streaming_tool_entries)

        if self.active_run_task is None or self.active_run_task.done():
            return True

        task = self.active_run_task
        # Cancellation of the owned turn is an expected stop outcome, not a
        # cancellation of this cleanup owner. The turn may clear its pointer.
        done, _ = await asyncio.wait({task}, timeout=1.5)
        if not done:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        return True
            
    async def start_protocols(self, sys_print=print):
        async with self._protocol_start_lock:
            self._assert_open()
            if self.execution_sandbox.enabled:
                sys_print("System workspace isolation: external MCP and LSP processes are disabled")
                return
            if self.mcp_bridge is not None:
                return
            if not hasattr(self, "lsp_manager"):
                self.lsp_manager = LSPManager(self.session_cwd)
            self.tool_context["lsp_manager"] = self.lsp_manager
            if "lsp_tool" not in self.available_tools and "lsp_tool" not in self.latent_tools:
                lsp = LspTool()
                lsp.context = self.tool_context
                self.latent_tools["lsp_tool"] = lsp
                sys_print("[dim green]↳ LSP Manager ready[/dim green]")

            # Publish the owner before discovery so shutdown can interrupt a stalled handshake.
            bridge = MCPBridge(str(configuration_file(self.session_cwd, "mcp_servers.json")))
            self.mcp_bridge = bridge
            try:
                remote_tools = await bridge.load_and_connect()
                self._assert_open()
                if self.mcp_bridge is not bridge or self.execution_sandbox.enabled:
                    await bridge.cleanup()
                    return
                for issue in bridge.configuration_issues:
                    sys_print("MCP configuration: " + issue["path"] + ": " + issue["error"])
                for name, status in bridge.statuses.items():
                    if status.get("status") == "error":
                        sys_print("MCP " + name + ": " + status["error"])
                if remote_tools:
                    self.register_mcp_tools(remote_tools)
            except BaseException:
                await bridge.cleanup()
                if self.mcp_bridge is bridge:
                    self.mcp_bridge = None
                raise
            if remote_tools:
                sys_print(f"[dim green]↳ Discovered {len(remote_tools)} MCP tools. Load details with tool_search_tool.[/dim green]")

    def _assert_open(self):
        if getattr(self, "_close_task", None) is not None:
            raise SessionConflictError("Engine is closing or closed; create a new engine before executing.")

    async def aclose(self):
        task = getattr(self, "_close_task", None)
        if task is None or task.done() and (task.cancelled() or task.exception() is not None):
            task = self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(task)

    async def _close(self):
        if self.hook_manager.has_callbacks("SessionEnd") or self.hook_manager.has_configured("SessionEnd"):
            await self._dispatch_hook("SessionEnd", self._hook_payload("SessionEnd"), queue_context=False)
        # Observe-only hooks fired from synchronous code finish before resources go away.
        pending_hooks = [task for task in self.__dict__.get("_hook_tasks", ()) if not task.done()]
        if pending_hooks:
            await asyncio.gather(*pending_hooks, return_exceptions=True)
        goal_task = getattr(self, "_goal_task", None)
        if goal_task is not None and not goal_task.done() and goal_task is not asyncio.current_task():
            if self.goal and self.goal["status"] == "active":
                self.goal["status"], self.goal["reason"] = "interrupted", "Owner closing; explicitly resume after inspecting saved results"
            goal_task.cancel()
            await asyncio.gather(goal_task, return_exceptions=True)
        failures: List[Any] = list(await asyncio.gather(self.request_abort(), return_exceptions=True))
        # Cancelling an asyncio waiter cannot stop a running Python thread.
        jobs = self._pending_sync_tools()
        if jobs:
            _, pending = await asyncio.wait(jobs, timeout=self._sync_tool_close_timeout)
            if pending:
                raise RuntimeError(f"{len(pending)} synchronous tool(s) still running. "
                                   "Writer lease retained. Retry aclose() after they finish.")
        failures.extend(await asyncio.gather(self.session_memory_manager.aclose(), self.memory_extractor.aclose(), return_exceptions=True))
        if getattr(self, "_owns_observability", False):
            self.tracer.shutdown()
        if self.agent_depth == 0 and self.session_manager.owns_writer(self.session_id) and not any(isinstance(item, BaseException) for item in failures):
            try:
                if not await self._persist_checkpoint():
                    raise PersistenceError("Final checkpoint could not be saved; close failed and the writer lease was retained.")
            except Exception as error:
                failures.append(error)
        cleanup = [self.client.close()] if self.client is not None else []
        if getattr(self.compactor, "client", None):
            cleanup.append(self.compactor.client.close())
        cleanup.extend(client.close() for client in self._retired_model_clients if not client.is_closed)
        if self.agent_depth == 0:
            cleanup.append(self.browser_manager.close())
            lsp = getattr(self, "lsp_manager", None)
            if isinstance(lsp, LSPManager):
                cleanup.append(lsp.close())
            elif lsp is not None:
                cleanup.extend(server.stop() for server in lsp.servers.values())
            if self.mcp_bridge is not None:
                cleanup.append(self.mcp_bridge.cleanup())
        failures.extend(await asyncio.gather(*cleanup, return_exceptions=True))
        from xuloom.models.registry import unbind_client
        for client in self._model_clients():
            unbind_client(client)
        for failure in failures:
            if isinstance(failure, BaseException):
                raise failure
        # A standalone worker owns its writer. A delegated worker can borrow
        # a parent's manager, but must never release its leases.
        if self._owned_session_manager is not None:
            self._owned_session_manager.release_writer()
        self._release_tool_bindings()

    async def __aenter__(self):
        self._assert_open()
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def run(self, user_input: str, sys_print_callback=print, *, selected_skills=None):
        if self.has_active_turn() or getattr(self, "_goal_task", None) is not None and asyncio.current_task() not in (self._goal_task, getattr(self, "_goal_turn_task", None)):
            return RunResult("A turn is already running in this engine; wait or cancel it first.", "session_busy", session_id=self.session_id, agent_id=self.agent_id)
        if self.user_inbox:
            return RunResult('Resume the stopped task or withdraw its queued instructions before starting another task.', 'input_required')
        self.active_run_task = asyncio.current_task()
        try:
            return await self._run_loop(user_input, sys_print_callback=sys_print_callback, selected_skills=selected_skills)
        except asyncio.CancelledError:
            # A caller cancelling run() owns the same stop boundary as the UI.
            # An existing abort owner may already be waiting for this task;
            # never await it from the task it is draining.
            stopping = getattr(self, "_abort_task", None)
            if stopping is None or stopping.done():
                self.active_run_task = None
                await self.request_abort()
            finish_run(self, "Execution was cancelled; completed effects are retained.", "cancelled")
            raise
        finally:
            self.active_run_task = None

    async def _run_streamed_turn(self, user_input, *, review_scope, **options):
        if review_scope is None:
            return await self._run_loop(user_input, **options)
        from xuloom.core.hooks import suppress_review_hooks
        from xuloom.features.review import ReviewGitTool, can_use_review_path
        if not can_use_review_path(self, review_scope):
            return RunResult("The Git repository is outside the isolated workspace.", "unsupported_input",
                             session_id=self.session_id, agent_id=self.agent_id)
        review_tool = ReviewGitTool()
        review_tool.context = self.tool_context
        self.tool_context.update(review_scope=copy.deepcopy(review_scope), review_git_tool=review_tool)
        token = suppress_review_hooks.set(True)
        try:
            return await self._run_loop(user_input, **options)
        finally:
            suppress_review_hooks.reset(token)
            self.tool_context.pop("review_scope", None)
            self.tool_context.pop("review_git_tool", None)

    async def submit_message(self, user_input: str, sys_print_callback=print, input_blocks=None, attachments=None, display_text=None, selected_skills=None, resume=False, *, review_scope=None, takeover=False):
        if self.has_active_turn() or getattr(self, "_goal_task", None) is not None and asyncio.current_task() not in (self._goal_task, getattr(self, "_goal_turn_task", None)):
            result = RunResult("A turn is already running in this engine; wait or cancel it first.", "session_busy", session_id=self.session_id, agent_id=self.agent_id)
            yield {"type": "final", "text": result.text, "result": result.to_dict()}
            return
        if takeover and not (resume and self.user_inbox):
            raise ValueError("Takeover requires a saved instruction and a stopped turn")
        if not resume and self.user_inbox:
            result = RunResult('Resume the stopped task or withdraw its queued instructions before starting another task.', 'input_required')
            yield {'type':'final','text':result.text,'result':result.to_dict()}
            return
        # Preserve event boundaries and apply backpressure to slow consumers.
        queue: asyncio.Queue = asyncio.Queue(maxsize=128)
        ready, space = asyncio.Event(), asyncio.Event()
        sending = asyncio.Lock()
        closed = False

        async def emit(payload: dict):
            # A concurrent tool callback must not overtake an earlier blocked delta.
            async with sending:
                if queue.full() and not closed and not self.abort_event.is_set():
                    space.clear()
                    waiting = {asyncio.create_task(space.wait()), asyncio.create_task(self.abort_event.wait())}
                    try:
                        await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for pending in waiting:
                            if not pending.done():
                                pending.cancel()
                        await asyncio.gather(*waiting, return_exceptions=True)
                # After stop/close, cleanup must not wait on an absent reader.
                if not closed and not queue.full():
                    queue.put_nowait(payload)
                    ready.set()

        if resume:
            from xuloom.core.messages import original_user_message
            original = original_user_message(self.messages) or {}
            review_scope = original.get("_review_scope")
            if not review_scope and str(original.get("_display_text", "")).lower().split(maxsplit=1)[:1] == ["/review"]:
                result = RunResult("Run /review again to establish a read-only scope.", "input_required")
                yield {"type": "final", "text": result.text, "result": result.to_dict()}
                return
        task = asyncio.create_task(self._run_streamed_turn(
            user_input, sys_print_callback=sys_print_callback, event_callback=emit, input_blocks=input_blocks,
            attachments=attachments, display_text=display_text, selected_skills=selected_skills,
            resume=resume, review_scope=review_scope, takeover=takeover))
        self.active_run_task = task
        task.add_done_callback(lambda _: ready.set())

        try:
            while True:
                if not queue.empty():
                    space.set()
                    yield queue.get_nowait()
                elif task.done():
                    break
                else:
                    ready.clear()
                    await ready.wait()

            result = await task
            yield {"type": "final", "text": result.text, "result": result.to_dict()}
        finally:
            closed = True
            space.set()
            # A consumer may close an old final stream after a newer turn starts.
            # Only the stream that still owns the engine may clear its live state.
            owns_turn = self.active_run_task is task
            if owns_turn:
                self._stream_cleanup_active = True
            try:
                if not task.done():
                    if owns_turn:
                        self.abort_event.set()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                if owns_turn and task.cancelled():
                    # The model task is settled, so shared abort cleanup cannot
                    # wait on its own caller. Keep the engine busy until done.
                    self.active_run_task = None
                    await self.request_abort()
                    finish_run(self, "Event consumer cancelled execution; completed effects and uncertain tool receipts are retained.", "cancelled")
            finally:
                if owns_turn:
                    self.active_run_task = None
                    self.active_stream = None
                    self.active_streaming_tool_entries = []
                    self._stream_cleanup_active = False
