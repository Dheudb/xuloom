import asyncio
import os
import sys
import time
from contextlib import asynccontextmanager, nullcontext, redirect_stdout

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from xuloom.core.config import CONFIG_FILE, load_config, load_config_into_env, save_current_env_to_config
from xuloom.core.model_catalog import active_connection, apply_connection_env, connections, select_model
from xuloom.editions import edition, profile
from xuloom.terminal_commands import handle_slash_command
from xuloom.terminal_markdown import TerminalMarkdown, terminal_links
from xuloom.terminal_tui import (
    BELL_AFTER_SECONDS as BELL_AFTER_SECONDS,
    InteractiveTerminalTUI,
    render_welcome_screen,
    run_palette,
    should_ring_bell,
)

console = Console()


def print_welcome_screen():
    render_welcome_screen(console)


def run_command_palette(tui: InteractiveTerminalTUI) -> str:
    return run_palette(tui, console)


PROVIDER_PRESETS = {
    "anthropic": {
        "label": "Anthropic protocol",
        "key_env": "ANTHROPIC_API_KEY",
        "base_url_env": "ANTHROPIC_BASE_URL",
        "model_env": "ANTHROPIC_MODEL",
        "effective_provider": "anthropic",
    },
    "openai": {
        "label": "OpenAI protocol",
        "key_env": "OPENAI_API_KEY",
        "base_url_env": "OPENAI_BASE_URL",
        "model_env": "OPENAI_MODEL",
        "effective_provider": "openai",
    },
    "local": {
        "label": "Local (OpenAI-compatible)",
        "key_env": "OPENAI_API_KEY",
        "base_url_env": "OPENAI_BASE_URL",
        "model_env": "OPENAI_MODEL",
        "effective_provider": "openai",
    },
}


async def _use_saved_model(engine, connection_id, model):
    """Use the same saved binding for the picker and /model use; no provider request."""
    workers = engine.tool_context.get("subagent_tasks")
    if engine.has_active_turn() or (workers and any(not task.done() for task in workers.tasks.values())):
        console.print("[yellow]Wait for background agents or stop them before switching.[/yellow]")
        return False
    from xuloom.core.config import update_config
    from xuloom.core.model_catalog import model_selection, session_config
    import copy
    try:
        cfg = await asyncio.to_thread(update_config, lambda latest: select_model(latest, connection_id, model))
        cfg = session_config(cfg, {"connectionId": connection_id, "model": model,
            "reasoning": (getattr(engine, "model_selection", None) or {}).get("reasoning", {})}, required=True)
        selected = active_connection(cfg)
        apply_connection_env(selected)
        previous_client, previous_compactor = engine.client, engine.compactor
        engine.switch_model_runtime(provider=selected["provider"], model=model,
            api_base_url=selected.get("base_url", ""), api_key=selected.get("api_key", ""),
            network_mode=selected.get("network_mode", "direct"), persist=False)
        engine.config = engine.config.replace(model_connection_id=selected["id"])
        engine.model_selection = model_selection(cfg, getattr(engine, "model_selection", None))
        engine.reasoning_profile = copy.deepcopy(selected.get("model_reasoning", {}).get(model))
        engine._sync_model_runtime_context()
        if not engine.persist_session_state():
            raise OSError("Model selection checkpoint failed")
        if previous_client is not None:
            await previous_client.close()
        if previous_compactor.client:
            await previous_compactor.client.close()
    except (ValueError, OSError, RuntimeError) as error:
        console.print(f"[red]Model switch failed ({type(error).__name__}); check the saved connection and try again.[/red]")
        return False
    console.print("Model switched to " + model + ".", style="green", markup=False)
    return True


async def _interactive_model_switch(engine, tui):
    """Pick a saved connection and model; retain the manual first-time wizard."""
    from rich.markup import escape
    catalog = [row for row in connections(load_config()) if row.get("models")]
    if not catalog:
        return await _manual_model_switch(engine, tui)
    while True:
        chosen = tui.choose_menu(title="Select Saved API", body_lines=[
            "Current model: " + escape(engine.primary_model or "(empty)"),
            "Select a saved connection; its address and API key will be reused."],
            options=[{"value": "saved:" + row["id"], "label": escape(row.get("name") or row["id"])
                      + " · " + escape(row["provider"]) + f" · {len(row['models'])} models"} for row in catalog]
                    + [{"value": "configure", "label": "Configure an API manually"}, {"value": "", "label": "Cancel"}],
            prompt_label="API", default_value="")
        if not chosen:
            return
        if chosen == "configure":
            return await _manual_model_switch(engine, tui)
        connection = next(row for row in catalog if "saved:" + row["id"] == chosen)
        model = tui.choose_menu(title="Select Model", body_lines=["API: " + escape(connection.get("name") or connection["id"])],
            options=[{"value": name, "label": escape(name)} for name in connection["models"]]
                    + [{"value": "", "label": "Back"}], prompt_label="Model", default_value="")
        if model:
            return await _use_saved_model(engine, connection["id"], model)


async def _manual_model_switch(engine, tui):
    """Manual wizard for adding or editing a model connection."""

    current_model = engine.primary_model or "(empty)"
    current_provider = engine.model_provider or "(empty)"
    current_base = engine.api_base_url or os.environ.get("ANTHROPIC_BASE_URL", "") or "(empty)"

    provider_choice = tui.choose_menu(
        title="Configure Model",
        body_lines=[
            f"Current protocol: [cyan]{current_provider}[/cyan]",
            f"Current model:    [cyan]{current_model}[/cyan]",
            f"Current base URL: [dim]{current_base}[/dim]",
            "",
            "Select protocol:",
        ],
        options=[
            {"value": "anthropic", "label": "Anthropic protocol"},
            {"value": "openai",    "label": "OpenAI protocol"},
            {"value": "local",     "label": "Local (OpenAI-compatible)"},
            {"value": "", "label": "Cancel"},
        ],
        prompt_label="Protocol",
        default_value="",
    )
    if not provider_choice:
        console.print("[dim]Cancelled.[/dim]")
        return

    preset = PROVIDER_PRESETS.get(provider_choice, {})
    effective_provider = preset.get("effective_provider", provider_choice)
    base_url_env = preset.get("base_url_env", "")
    key_env = preset.get("key_env", "")
    model_env = preset.get("model_env", "")

    with tui.suspend_streaming():
        model_input = console.input(
            f"[bold yellow]Model name[/bold yellow] [dim](current: {current_model}, Enter to keep)[/dim]: "
        ).strip()

    with tui.suspend_streaming():
        url_input = console.input(
            f"[bold yellow]API Base URL[/bold yellow] [dim](current: {current_base}, Enter to keep)[/dim]: "
        ).strip()

    current_key_set = bool(os.environ.get(key_env, ""))
    key_hint = "set" if current_key_set else "not set"
    with tui.suspend_streaming():
        key_input = console.input(
            f"[bold yellow]API Key ({key_env})[/bold yellow] [dim](currently {key_hint}, Enter to keep)[/dim]: "
        ).strip()

    if url_input and base_url_env:
        os.environ[base_url_env] = url_input
    if model_input and model_env:
        os.environ[model_env] = model_input
    os.environ["XULOOM_MODEL_PROVIDER"] = effective_provider

    result = engine.switch_model_runtime(
        provider=effective_provider,
        model=model_input or None,
        api_base_url=url_input if effective_provider == "openai" else None,
        api_key=key_input or None,
    )

    info = Table(title="Model Runtime Updated", border_style="green", expand=False)
    info.add_column("Setting", style="bold")
    info.add_column("Value", style="cyan")
    info.add_row("Provider", result["provider"])
    info.add_row("Model", result["model"])
    info.add_row("API Base URL", result["api_base_url"])
    info.add_row("API Key", "✓ set" if result["has_api_key"] else "✗ not set")
    console.print(info)

    save_current_env_to_config()
    console.print(f"[dim]Configuration saved to {CONFIG_FILE}[/dim]")


async def interactive_loop(resume_session_id: str = None, initial_prompt: str = None, auto_approve: bool = False, collaboration_mode=None, execution_mode=None, working_directory=None, strict_resume=False):
    with redirect_stdout(sys.stderr):
        from xuloom.core.engine import QueryEngine
    load_config_into_env()
    print_welcome_screen()

    engine = None
    tui = InteractiveTerminalTUI(console, lambda: engine)
    live = None
    from xuloom.terminal_actions import AttachmentDraft, settings_command
    attachment_draft = AttachmentDraft()

    @asynccontextmanager
    async def terminal_dialog():
        if live is None:
            yield
            return
        async with live.paused():
            yield

    async def permission_prompt(request):
        if engine.permission_manager.approval_policy.mode == "full" and not request.classifier_input.get("forced_prompt_reasons"):
            console.print(f"[dim]Auto-approved: {request.tool_name}[/dim]")
            return "y"
        async with terminal_dialog():
            decision = tui.choose_menu(
                title="Permission Required",
                body_lines=[
                    f"Tool: {request.tool_name}",
                    f"Risk: {request.risk_level}",
                    "",
                    request.summary,
                ],
                options=[
                    {"value": "y", "label": "Allow once", "aliases": ["allow", "once", "y"]},
                    {"value": "a", "label": "Always allow this tool in current session", "aliases": ["always", "a"]},
                    {"value": "n", "label": "Deny", "aliases": ["deny", "n"]},
                ],
                prompt_label="授权选择",
                default_value="n",
            )
        console.print(f"权限决策: {request.tool_name} -> {decision}")
        return decision

    async def ask_user(questions):
        from xuloom.tools.ask_user_question_tool import AskUserQuestionTool
        async with terminal_dialog():
            return AskUserQuestionTool()._fallback_text_prompt(questions)

    async def prompt_auto_commit(proposal: dict):
        if not proposal:
            return
        files = proposal.get("files", []) or []
        lines = [
            f"Branch: {proposal.get('branch') or '<detached>'}",
            f"Repo: {proposal.get('repo_root') or '<unknown>'}",
            f"Message source: {proposal.get('message_source') or 'unknown'}",
            "",
            "Commit message:",
            proposal.get("message") or "<empty>",
            "",
            "Files:",
        ]
        for item in files[:12]:
            lines.append(f"- {item.get('relative_path')} [{item.get('operation')}]")
        if proposal.get("skipped_dirty_overlap_count"):
            lines.extend([
                "",
                f"Skipped pre-existing dirty files: {proposal.get('skipped_dirty_overlap_count')}",
            ])

        async with terminal_dialog():
            decision = tui.choose_menu(
                title="Auto-Commit Proposal",
                body_lines=lines,
                options=[
                    {"value": "commit", "label": "Commit now", "aliases": ["y", "yes", "commit"]},
                    {"value": "skip", "label": "Skip this proposal", "aliases": ["n", "no", "skip"]},
                ],
                prompt_label="提交选择",
                default_value="commit",
            )
        result = await engine.resolve_auto_commit_proposal(
            proposal.get("proposal_id", ""),
            decision=decision,
        )
        if result.get("ok"):
            console.print(f"[green]{result.get('content')}[/green]")
            console.print(result.get("content", "Auto-commit handled."))
        else:
            console.print(f"[red]{result.get('content')}[/red]")
            console.print(result.get("content", "Auto-commit failed."))
        tui.pending_auto_commit = False

    from xuloom.security.permissions import ApprovalPolicy
    engine = QueryEngine(permission_handler=permission_prompt, approval_policy=ApprovalPolicy("full" if auto_approve else "ask"), execution_mode=execution_mode, cwd=working_directory,
                         load_enabled_plugins=True)
    engine.tool_context["ask_user_callback"] = ask_user

    def require_idle_session():
        if attachment_draft.items:
            raise ValueError("Send or remove pending attachments with /attach clear before switching sessions")
        if (any(not task.done() for task in engine.tool_context["subagent_tasks"].tasks.values())
            or any(row.get("status") == "running" for row in engine.tool_context["command_sessions"].records.values())
            or any(row.get("status") == "running" for row in engine.shell_task_manager.list_tasks())):
            raise ValueError("Finish or cancel owned workers and commands before replacing or clearing the session")

    async def fresh_session():
        nonlocal engine
        policy, cwd, collaboration, isolation = engine.permission_manager.approval_policy, engine.session_cwd, engine.collaboration_mode, engine.execution_sandbox.mode
        await engine.aclose()
        engine = QueryEngine(permission_handler=permission_prompt, approval_policy=policy, cwd=cwd, collaboration_mode=collaboration, execution_mode=isolation,
                             load_enabled_plugins=True)
        engine.tool_context["ask_user_callback"] = ask_user
        await engine.start_protocols(sys_print=agent_events_callback)

    if not engine.is_configured:
        console.print(
            "[bold yellow]Warning:[/bold yellow] Model not configured. "
            "Use [cyan]/model[/cyan] to set protocol, model name, base URL, and API key.\n"
        )
    else:
        provider_key_name = "OPENAI_API_KEY" if engine.model_provider == "openai" else "ANTHROPIC_API_KEY"
        api_key = os.environ.get(provider_key_name)
        if not api_key:
            console.print(f"[bold yellow]Warning:[/bold yellow] {provider_key_name} is not set in environment.")
            console.print("Use [cyan]/model[/cyan] to configure, or set the environment variable.\n")

    def agent_events_callback(text: str):
        if text.startswith("上下文已压缩：") and tui.compaction_ids: return
        console.print(text)

    # Auto-resume if requested via CLI flag
    if resume_session_id:
        if resume_session_id == "__latest__":
            ids = engine.session_manager.list_session_ids()
            if ids:
                resume_session_id = ids[0]
            else:
                console.print("[dim]No previous sessions found. Starting fresh.[/dim]")
                resume_session_id = None
        if resume_session_id and resume_session_id != "__latest__":
            if engine.load_session(resume_session_id):
                if not auto_approve:
                    from xuloom.terminal_actions import restore_permissions
                    restore_permissions(engine)
                console.print(
                    Panel(
                        engine.get_resume_summary(),
                        title=f"Session '{resume_session_id[:8]}...' resumed",
                        border_style="green",
                        expand=False,
                    )
                )
            else:
                if strict_resume:
                    await engine.aclose()
                    raise ValueError("链接指向的会话无法恢复；未创建替代会话")
                console.print(f"[red]Failed to resume session '{resume_session_id}'. Starting fresh.[/red]")

    if collaboration_mode is not None:
        engine.set_collaboration_mode(collaboration_mode)
    if execution_mode is not None:
        engine.execution_sandbox.mode = execution_mode
        engine.persist_session_state()
    with console.status("[bold cyan]Bootstrapping Advanced Protocols...", spinner="dots"):
        await engine.start_protocols(sys_print=agent_events_callback)

    last_interrupt_time = 0
    _pending_initial_prompt = initial_prompt
    terminal_input = None
    if sys.stdin.isatty() and sys.stdout.isatty():
        from xuloom.skills.terminal import input_session
        from xuloom.live_input import LiveInput
        terminal_input = input_session(lambda: engine.tool_context["skill_registry"])
        if os.environ.get("XULOOM_LIVE_INPUT", "1") != "0":
            live = LiveInput(console, status=tui.status_text)
    while True:
        try:
            if _pending_initial_prompt:
                user_input = _pending_initial_prompt
                _pending_initial_prompt = None
                console.print(f"\n[bold green]❯[/bold green] [dim]{user_input[:120]}{'...' if len(user_input) > 120 else ''}[/dim]")
            else:
                user_input = await terminal_input.prompt_async("❯ ") if terminal_input else console.input("\n[bold green]❯[/bold green] ")
            last_interrupt_time = 0
            if not user_input.strip():
                continue

            if user_input.strip().lower() in {"/palette", "/menu", "/commands"}:
                selected = run_command_palette(tui)
                if not selected:
                    continue
                user_input = selected

            normalized_input = user_input.strip().lower()
            turn_options = {}

            command_name = normalized_input.split(maxsplit=1)[0]
            if edition() == "core" and command_name.startswith("/") and command_name not in profile()["slashCommands"]:
                console.print("This command is not included in Xuloom Core / 此命令不属于基座版", markup=False)
                continue
            if command_name in {"/mode", "/permissions", "/sandbox", "/attach", "/media"}:
                try:
                    with tui.suspend_streaming():
                        if command_name == "/attach":
                            attachment_draft.command(engine, user_input, console)
                        elif command_name == "/media":
                            from xuloom.media.terminal import command as media_command
                            await media_command(engine, user_input, tui, console)
                        else:
                            await settings_command(engine, user_input, tui, console)
                except (ValueError, OSError) as error:
                    console.print(str(error), style="red", markup=False)
                continue

            action, user_input, turn_options = await handle_slash_command(
                user_input=user_input,
                normalized_input=normalized_input,
                engine_getter=lambda: engine,
                tui=tui,
                console=console,
                require_idle_session=require_idle_session,
                fresh_session=fresh_session,
                prompt_auto_commit=prompt_auto_commit,
                load_config_fn=load_config,
                use_saved_model_fn=_use_saved_model,
                interactive_model_switch_fn=_interactive_model_switch,
            )
            if action == "break":
                break
            if action == "continue":
                continue

            if attachment_draft.items and not turn_options.get("resume"):
                if turn_options:
                    raise ValueError("Send pending attachments in a normal message before using a special command")
                turn_options.update(attachment_draft.options(engine, user_input))
            final_answer = ""
            receipt = {}
            turn_was_aborted = False
            tui.reset_turn(turn_options.get("display_text", user_input))
            tui.start_streaming(live=live is not None)
            turn_started = time.monotonic()
            live_turn = live.running(engine) if live is not None else nullcontext()

            try:
                async with live_turn:
                    async for event in engine.submit_message(user_input, sys_print_callback=agent_events_callback, **turn_options):
                        tui.track_stream_event(event)
                        event_type = event.get("type")
                        if event_type == "auto_commit_proposal":
                            with tui.suspend_streaming():
                                await prompt_auto_commit(event.get("proposal") or {})
                        elif event_type == "final":
                            final_answer = event.get("text", "")
                            receipt = event.get("result", {})
                            if not receipt.get("ok", False):
                                final_answer += "\n[Execution ended: " + receipt.get("reason", "unknown") + "]"
                turn_was_aborted = live is not None and live.stopped
            except (KeyboardInterrupt, asyncio.CancelledError):
                last_interrupt_time = 0
                try:
                    await engine.request_abort()
                except Exception:
                    pass
                turn_was_aborted = True
            finally:
                tui.stop_streaming()
                attachment_draft.consume_saved(engine)

            # Show whatever content was received (partial on abort, full on completion)
            display_text = final_answer or tui.current_turn_text.strip()
            if turn_was_aborted:
                if display_text and display_text.strip() != tui.current_turn_text.strip():
                    console.print(Panel(
                        TerminalMarkdown(display_text, engine.session_cwd, links=terminal_links(console)),
                        title="[yellow]⚡ Interrupted[/yellow]",
                        border_style="yellow",
                        expand=False,
                    ))
                console.print("[dim]Current turn stopped. Use /continue to resume.[/dim]")
                if engine.user_inbox:
                    console.print("[dim]Use /pending to list saved instructions or /withdraw <id> to remove one.[/dim]")
                continue
            if receipt.get("reason") == "input_required" and engine.user_inbox:
                console.print("[dim]Use /continue to resume, or /pending and /withdraw <id> to clear saved instructions.[/dim]")

            if display_text and display_text.strip() != tui.current_turn_text.strip():
                console.print(Panel(TerminalMarkdown(display_text, engine.session_cwd, links=terminal_links(console)), border_style="green", expand=False))
            if should_ring_bell(time.monotonic() - turn_started, console.is_terminal):
                console.bell()

        except KeyboardInterrupt:
            current_time = time.time()
            if current_time - last_interrupt_time < 2.0:
                console.print("\n[dim]Received interrupt. Goodbye![/dim]")
                break
            else:
                last_interrupt_time = current_time
                console.print("\n[dim](Press Ctrl+C again within 2 seconds to exit)[/dim]")
                continue
        except asyncio.CancelledError:
            continue
        except Exception as e:
            console.print(f"\n[bold red]Critical Error:[/bold red] {e}")
        except BaseException as e:
            console.print(f"\n[bold red]Fatal System Error:[/bold red] {type(e).__name__}")
            break


    await engine.aclose()


COMMAND_SUMMARIES = {
    "exec": "Run one task non-interactively (--json for JSON events; exit code = outcome)",
    "goal": "Start, run or control a persisted goal",
    "schedule": "Add, list or serve timed and conditional messages",
    "pipeline": "Start, resume or inspect a journal-backed item pipeline",
    "remote": "Chat with or run tasks on a configured SSH host",
}


def commands_epilog() -> str:
    """``xuloom <command>`` list for --help, read from the non-interactive parser (plugin commands included)."""
    import argparse
    from xuloom.cli import parser as command_parser
    rows = {}
    for action in command_parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            helps = {choice.dest: choice.help for choice in action._choices_actions}
            for name in action.choices:
                rows[name] = helps.get(name) or COMMAND_SUMMARIES.get(name, "")
    width = max(map(len, rows)) + 2
    lines = ["commands (" + profile()["command"] + " <command> --help for details):"]
    lines += [f"  {name.ljust(width)}{text}".rstrip() for name, text in sorted(rows.items())]
    lines += ["", "Docs: https://github.com/Dheudb/xuloom/tree/main/docs"]
    return "\n".join(lines)


def main():
    # The bundled isolated interpreter ignores PYTHONIOENCODING/PYTHONUTF8.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"): stream.reconfigure(encoding="utf-8")
    from xuloom.cli_commands import disabled_command_hint, is_command
    if len(sys.argv) > 1 and disabled_command_hint(sys.argv[1]):
        print(disabled_command_hint(sys.argv[1]), file=sys.stderr)
        raise SystemExit(2)
    if len(sys.argv) > 1 and is_command(sys.argv[1]):
        from xuloom.cli import main as noninteractive
        raise SystemExit(noninteractive(sys.argv[1:]))
    import argparse
    # Listing the commands imports the CLI module, so only do it when help is requested.
    wants_help = any(argument in ("-h", "--help") for argument in sys.argv[1:])
    parser = argparse.ArgumentParser(prog=profile()["command"], description=profile()["name"] + " Agentic CLI Engine. Run without a command for the "
                                     "interactive terminal, or use one of the commands below.",
                                     epilog=commands_epilog() if wants_help else None,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    from xuloom import __version__
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.add_argument("-c", "--continue", dest="continue_session", action="store_true",
                        help="Resume the most recent session")
    parser.add_argument("-r", "--resume", dest="resume_id", type=str, default=None,
                        help="Resume a specific session by ID")
    parser.add_argument("--chat", metavar="URL", help="Open a local or configured SSH Xuloom chat in this terminal")
    parser.add_argument("-p", "--prompt", dest="prompt_text", type=str, default=None,
                        help="Send an initial prompt directly (non-interactive start)")
    parser.add_argument("-y", "--dangerously-skip-permissions", dest="auto_approve",
                        action="store_true",
                        help="Auto-approve all tool calls (use for unattended/overnight runs)")
    parser.add_argument("prompt", nargs="*", help="Optional initial prompt (positional)")
    parser.add_argument("--collaboration", choices=profile()["collaborationModes"], default=None,
                        help="Solo: work alone; Auto: delegate when useful"
                        + ("; Ultra: proactively parallelize" if "ultra" in profile()["collaborationModes"] else "")
                        + "; independent of reasoning effort")
    parser.add_argument("--sandbox", choices=("host", "workspace"), default=None, help="OS execution isolation; workspace fails closed if unavailable")
    args = parser.parse_args()

    linked = None
    if args.chat:
        if args.resume_id or args.continue_session or args.prompt_text or args.prompt:
            parser.error("--chat cannot be combined with a resume selector or initial prompt")
        from xuloom.features.chat_links import resolve_link, ChatLinkError
        try:
            linked = resolve_link(args.chat, require_openable=True)
        except ChatLinkError as error:
            parser.error(str(error))

    resume_id = None
    if args.continue_session:
        resume_id = "__latest__"
    elif args.resume_id:
        resume_id = args.resume_id
    if linked:
        resume_id = linked["session_id"]

    initial_prompt = args.prompt_text or (" ".join(args.prompt) if args.prompt else None)

    # Suppress Windows ProactorEventLoop cleanup noise on exit.
    # Transport.__del__ may fire after the loop is closed, which is harmless.
    if sys.platform == "win32":
        from asyncio.proactor_events import _ProactorBasePipeTransport  # type: ignore[attr-defined]
        _orig_del = _ProactorBasePipeTransport.__del__

        def _silent_del(self, *args, **kwargs):
            try:
                _orig_del(self, *args, **kwargs)
            except RuntimeError:
                pass
        _ProactorBasePipeTransport.__del__ = _silent_del

    try:
        if linked and linked.get("transport") == "ssh":
            from xuloom.remote.terminal import interactive_chat
            from xuloom.cli import EXIT_CODES
            result = asyncio.run(interactive_chat(linked["connection_id"], session_id=linked["session_id"], binding=linked["binding"],
                machine=linked["machine"], permission="full" if args.auto_approve else "ask", collaboration=args.collaboration, execution=args.sandbox))
            raise SystemExit(0 if result["ok"] else EXIT_CODES.get(result["reason"], 1))
        asyncio.run(interactive_loop(
            resume_session_id=resume_id,
            initial_prompt=initial_prompt,
            auto_approve=args.auto_approve,
            collaboration_mode=args.collaboration,
            execution_mode=args.sandbox,
            working_directory=linked["project"] if linked else None,
            strict_resume=bool(linked),
        ))
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError) as error:
        console.print(str(error), markup=False)
        raise SystemExit(1)

if __name__ == "__main__":
    main()
