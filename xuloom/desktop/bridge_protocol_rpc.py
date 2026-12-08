"""Protocol, capability, scaling, remote SSH, and model catalog RPC handlers for DesktopBridge."""
import asyncio
import json
import os
from pathlib import Path

from xuloom.core.model_catalog import (
    active_connection,
     apply_catalog_env,
    delete_connection,
    discover_models,
    model_selection,
    public_config,
    save_connection,
    select_model,
    select_reasoning,
    session_config,
)
from xuloom.protocols.mcp_bridge import MCPBridge, runtime_info
from xuloom.protocols.mcp_market import materialize


async def dispatch_protocol_rpc(bridge, method: str, params: dict):
    """Handle protocol/config/capability RPCs; return (True, result) or (False, None)."""
    from xuloom.desktop import bridge as _bridge_mod

    if method in {"computerUse.get", "computerUse.set"}:
        from xuloom.computer_use.plugin import settings
        return True, settings(method, params)

    if method == "task.readiness":
        from .readiness import inspect
        return True, await asyncio.to_thread(inspect, bridge.config(), bridge.execution_mode)

    if method.startswith("scaling."):
        if method in {"scaling.config", "scaling.save"}:
            from xuloom.scaling import config as scaling_config
            if method == "scaling.config":
                return True, await asyncio.to_thread(scaling_config.public_config)
            return True, await asyncio.to_thread(scaling_config.save, params.get("nodes"))
        from xuloom.scaling.control import invoke
        return True, await invoke(method, params)

    if method.startswith("remote."):
        if method in {"remote.references", "remote.forget"}:
            from xuloom.remote import navigation
            if method == "remote.references":
                return True, {"references": navigation.references()}
            return True, navigation.forget(params.get("id"), params.get("version"), confirm=params.get("confirm"))
        from xuloom.remote import config as remote_config
        if method == "remote.profiles":
            return True, {"connections": remote_config.profiles()}
        if method == "remote.save":
            return True, remote_config.save(params)
        if method == "remote.remove":
            remote_config.remove(params.get("id"))
            return True, {"removed": True}
        if method == "remote.check":
            from xuloom.remote.ssh import SSHClient
            client = SSHClient(remote_config.resolve(params.get("id")))
            try:
                return True, await client.start()
            finally:
                await client.aclose()
        if method == "remote.models":
            from xuloom.remote.ssh import SSHClient
            client = SSHClient(remote_config.resolve(params.get("id")))
            try:
                await client.start()
                config = await client.request("config.get")
                return True, {"connections": config["connections"]}
            finally:
                await client.aclose()
        raise ValueError("Unknown SSH configuration operation")

    if method == "config.webSearch":
        from xuloom.tools.search_services import public, save, choose
        from xuloom.core.config import load_config, update_config
        identity = params.get("connectionId")
        fields = {key: params[key] for key in ("provider", "protocol", "baseUrl", "readerUrl", "networkMode", "apiKey", "clearKey") if key in params}
        writing = "choice" in params or "selected" in params or bool(fields)
        if writing:
            bridge.require_idle()
            if bridge.engine and (bridge.engine.tool_context.get("delegation", {}).get("authority_required") or bridge.engine._model_contract is not None):
                raise ValueError("请通过原主代理修改受控任务的搜索设置")
            def change(value):
                return choose(value, params["choice"], connection_id=identity, settings=fields, native_profile=params.get("nativeSearch")) if "choice" in params else save(value, params)
            cfg = await asyncio.to_thread(update_config, change)
            if bridge.engine:
                bridge.engine._sync_model_runtime_context()
        else:
            cfg = await asyncio.to_thread(load_config, decrypt_secrets=False)
        return True, public(cfg, identity)

    if method == "config.get":
        return True, bridge.config()
    if method == "config.models":
        return True, await discover_models(_bridge_mod.load_config(), params)
    if method in {"pricing.get", "pricing.save", "pricing.reload"}:
        return True, await asyncio.to_thread(bridge.pricing, method, params)

    if method == "mcp.list":
        return True, await asyncio.to_thread(bridge.mcp_snapshot)
    if method in {"mcp.oauth.cancel", "mcp.oauth.callback"}:
        if not bridge.oauth_task or bridge.oauth_task.done() or bridge.oauth_name != params.get("name"):
            raise ValueError("此服务没有等待中的 OAuth 登录")
        if method == "mcp.oauth.callback":
            if not bridge.oauth_callback.accept(params.get("url", "")):
                raise ValueError("回调不匹配此登录，尚未使用授权码")
            return True, {"accepted": True}
        bridge.oauth_task.cancel()
        await asyncio.gather(bridge.oauth_task, return_exceptions=True)
        return True, {"status": "cancelled"}

    if method in {"mcp.oauth.login", "mcp.oauth.logout"}:
        bridge.require_idle()
        if bridge.execution_mode == "workspace":
            raise ValueError("系统隔离模式不在宿主执行 OAuth 登录或撤销")
        if bridge.mcp_testing:
            raise ValueError("请先完成或取消当前 MCP 操作")
        if not runtime_info()["available"]:
            raise ValueError(runtime_info()["message"])
        from xuloom.protocols.mcp_config import validate_server
        from xuloom.protocols.mcp_oauth import login, logout
        from xuloom.protocols.oauth_callback import OAuthCallback
        from xuloom.protocols.oauth_store import OAuthStore

        name = params.get("name", "")
        raw = (await asyncio.to_thread(bridge.mcp_store.read, include_skills=True))["mcpServers"].get(name)
        configured = validate_server(raw)
        if configured.get("auth", {}).get("type") != "oauth":
            raise ValueError("先为此 HTTP 服务选择 OAuth 登录")
        store = OAuthStore(bridge.mcp_store, name, configured)
        bridge.mcp_testing = True
        try:
            if method == "mcp.oauth.logout":
                result = await logout(store)
            else:
                bridge.oauth_callback = OAuthCallback()
                bridge.oauth_name = name

                async def notify(event):
                    # Deliberately bypass turn recorders and model context.
                    bridge.output({"type": "mcp_oauth_authorize", "name": name, **event})

                bridge.oauth_task = asyncio.create_task(login(store, bridge.oauth_callback, notify))
                try:
                    result = await bridge.oauth_task
                except asyncio.CancelledError:
                    result = {"status": "cancelled"}
            return True, {**result, "snapshot": await asyncio.to_thread(bridge.mcp_snapshot)}
        finally:
            bridge.oauth_task = None
            bridge.oauth_callback = None
            bridge.oauth_name = None
            bridge.mcp_testing = False

    if method == "mcp.market":
        return True, await bridge.mcp_market.search(
            params.get("query", ""), params.get("source", "builtin"), params.get("cursor", "")
        )

    if method in {"mcp.install", "mcp.save", "mcp.toggle", "mcp.remove", "mcp.reload", "mcp.test"}:
        if bridge.execution_mode == "workspace" and method == "mcp.test":
            raise ValueError("系统隔离模式不启动未受限的 MCP 服务；未在宿主执行。")
        bridge.require_idle()
        if bridge.mcp_testing:
            raise ValueError("Wait for the MCP connection test to finish")
        name = params.get("name", "")
        if method == "mcp.install":
            entry = bridge.mcp_market.entries.get(params.get("id"))
            if not entry:
                raise ValueError("Refresh the market before installing this entry")
            await asyncio.to_thread(bridge.mcp_store.save, name or entry["id"], materialize(entry, params.get("values", {})))
        elif method == "mcp.save":
            await asyncio.to_thread(bridge.mcp_store.save, name, params.get("config", {}), existing=params.get("existing", False))
        elif method == "mcp.toggle":
            await asyncio.to_thread(bridge.mcp_store.toggle, name, params.get("enabled"))
        elif method == "mcp.remove":
            await asyncio.to_thread(bridge.mcp_store.remove, name)
        elif method == "mcp.reload":
            await bridge.reload_mcp()
        elif method == "mcp.test":
            if name not in bridge.mcp_store.read(include_skills=True)["mcpServers"]:
                raise ValueError("Unknown MCP server")
            bridge.mcp_testing = True
            test_bridge = MCPBridge(str(bridge.mcp_store.path))
            try:
                await test_bridge.load_and_connect(only=name, include_disabled=True)
                return True, {"runtime": runtime_info(), **test_bridge.statuses.get(name, {})}
            finally:
                await test_bridge.cleanup()
                bridge.mcp_testing = False
        return True, await asyncio.to_thread(bridge.mcp_snapshot)

    if method == "capabilities.list":
        return True, bridge.capabilities()
    if method == "capabilities.create":
        bridge.require_idle()
        from xuloom.desktop.capability_config import create_definition
        create_definition(bridge.skills, params)
        return True, bridge.capabilities()
    if method == "capabilities.directory":
        kind = params.get("kind")
        if kind not in {"skills", "agents"}:
            raise ValueError("Unknown capability kind")
        root = bridge.skills.home if params.get("scope") == "global" else bridge.cwd
        from xuloom.editions import profile
        directory = root / profile(bridge.skills.edition)["configurationDirectory"] / kind
        directory.mkdir(parents=True, exist_ok=True)
        return True, str(directory)
    if method == "capabilities.example":
        bridge.require_idle()
        from xuloom.editions import profile
        configuration_directory = profile(bridge.skills.edition)["configurationDirectory"]
        files = {
            bridge.cwd / configuration_directory / "skills/project-review/SKILL.md": "---\nname: project-review\ndescription: Review project structure, implementation and tests.\n---\n\nRead references/checklist.md before reviewing. Inspect relevant source and report concrete findings with file paths. Do not modify code unless explicitly requested.\n",
            bridge.cwd / configuration_directory / "skills/project-review/references/checklist.md": "# Review checklist\n\nCheck correctness, error handling, project boundaries and meaningful test coverage. Clearly distinguish verified findings from uncertainty.\n",
            bridge.cwd / configuration_directory / "agents/reviewer.md": "---\nname: reviewer\ndescription: Review code independently and report concrete issues.\nmodel: inherit\ntools: Read, Grep, Glob, Skill\nskills: [project-review]\n---\n\nInspect the assigned code using the project-review skill. Report actionable issues with file paths and reasons. Do not modify files.\n",
        }
        if any(path.exists() for path in files):
            raise ValueError("示例文件已存在；请导入或刷新现有定义，不会覆盖文件。")
        for path, body in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as stream:
                stream.write(body)
        return True, bridge.capabilities()
    if method == "capabilities.import":
        bridge.require_idle()
        kind = params.get("kind")
        if kind not in {"skills", "agents"}:
            raise ValueError("Unknown capability kind")
        path = Path(params["path"]).resolve()
        if not path.is_dir():
            raise ValueError("Choose an existing directory")
        if kind == "skills" and not any(path.rglob("SKILL.md")):
            raise ValueError("This directory contains no SKILL.md")
        if kind == "agents" and not any(path.glob("*.md")):
            raise ValueError("Choose a directory containing agent Markdown files")
        key = "skill_roots" if kind == "skills" else "agent_roots"
        roots = bridge.skills.settings().get(key, [])
        if str(path) not in roots:
            bridge.skills.update(**{key: roots + [str(path)]})
        return True, bridge.capabilities()
    if method == "capabilities.toggle":
        raise ValueError("Skills are available automatically; select a skill to use it")
    if method == "skills.read":
        return True, bridge.skills.read(params["name"])
    if method == "agents.read":
        agent = bridge.agents.resolve(params["name"])
        if agent.get("path"):
            return True, Path(agent["path"]).read_text(encoding="utf-8-sig")
        return True, str(agent.get("system_prompt", agent.get("description", "")))

    if method in {"agents.cancel", "agents.resume_queue"}:
        if not bridge.engine:
            await bridge.ensure_engine(write=True)
        bridge.engine.require_writer()
        if method == "agents.resume_queue":
            return True, json.loads(await bridge.engine.available_tools["agent_tool"].execute(action="resume_queue", agent_ids=params.get("agentIds")))
        return True, json.loads(await bridge.engine.available_tools["agent_tool"].execute(action="cancel", agent_id=params["agentId"]))
    if method == "agents.tree":
        from xuloom.agents.pipeline import read_tree, tree
        return True, (
            tree(bridge.engine.tool_context, params.get("runId"))
            if bridge.engine
            else read_tree(str(bridge.cwd), bridge.resume_id, params.get("runId"))
            if bridge.resume_id
            else {"runs": []}
        )
    if method == "agents.pipeline":
        bridge.require_idle()
        engine = await bridge.ensure_engine(write=True)
        engine.abort_event.clear()
        bridge.turn_task = asyncio.create_task(bridge.pipeline_control(engine, params))
        return True, {"started": True}
    if method in {"agents.list", "agents.capacity"}:
        await bridge.ensure_engine()
        return True, json.loads(await bridge.engine.available_tools["agent_tool"].execute(action=method.split(".")[1]))

    if method in {"config.save", "config.select", "config.delete", "config.reasoning"}:
        bridge.require_idle()
        if bridge.resume_id and method in {"config.select", "config.reasoning"}:
            cfg = _bridge_mod.load_config()
            if method == "config.select":
                cfg = select_model(cfg, params.get("connectionId"), params.get("model"))
                cfg = session_config(
                    cfg,
                    {
                        "connectionId": params["connectionId"],
                        "model": params["model"],
                        "reasoning": (bridge.model_selection or {}).get("reasoning", {}),
                    },
                    required=True,
                )
            else:
                cfg = select_reasoning(session_config(cfg, bridge.model_selection, required=True), params)
            bridge.save_model_selection(model_selection(cfg, bridge.model_selection))
            if bridge.engine:
                await bridge.sync_model(bridge.engine)
            await bridge.remember_preferences()
            return True, bridge.config()
        if method == "config.delete":
            if params.get("confirm") is not True:
                raise ValueError("请确认删除 API 连接")
            change = lambda cfg: delete_connection(cfg, params.get("connectionId"))
        elif method == "config.reasoning":
            change = lambda cfg: select_reasoning(cfg, params)
        else:
            change = (
                (lambda cfg: save_connection(cfg, params))
                if method == "config.save"
                else (lambda cfg: select_model(cfg, params.get("connectionId"), params.get("model")))
            )
        cfg = await asyncio.to_thread(_bridge_mod.update_config, change)
        if bridge.resume_id and (
            method == "config.save"
            or method == "config.delete" and (bridge.model_selection or {}).get("connectionId") == params.get("connectionId")
        ):
            bridge.save_model_selection(model_selection(cfg, bridge.model_selection))
        provider, network_mode = cfg["model_provider"], cfg["network_mode"]
        from xuloom.security.credentials import is_protected
        if is_protected(active_connection(cfg).get("api_key")):
            for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
                os.environ.pop(name, None)
            return True, public_config(cfg)
        if method == "config.delete":
            apply_catalog_env(cfg)
        for suffix in ("model", "base_url", "api_key"):
            value = cfg.get(provider + "_" + suffix, "")
            if value:
                if suffix == "api_key":
                    from xuloom.security.credentials import api_key as checked_key
                    value = checked_key(value)
                os.environ[provider.upper() + "_" + suffix.upper()] = value
            else:
                os.environ.pop(provider.upper() + "_" + suffix.upper(), None)
        os.environ["XULOOM_MODEL_PROVIDER"] = provider
        os.environ["XULOOM_NETWORK_MODE"] = network_mode
        if bridge.engine:
            await bridge.sync_model(bridge.engine)
        if bridge.resume_id and method in {"config.save", "config.delete"}:
            await bridge.remember_preferences()
        return True, bridge.config()

    return False, None
