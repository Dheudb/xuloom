"""Interactive slash-command handlers for the Xuloom CLI session loop."""
import json
import os

from rich.panel import Panel
from rich.table import Table

from xuloom.core.model_catalog import connections
from xuloom.editions import edition

FULL_HELP_TEXT = (
    "[bold white]Session[/bold white]\n"
    "  /new              Start a fresh session\n"
    "  /sessions         List saved sessions\n"
    "  /resume <id>      Open a saved session\n"
    "  /continue         Continue the stopped task\n"
    "  /pending          List undelivered instructions\n"
    "  /withdraw <id>    Remove an undelivered instruction\n"
    "  /undo <revision>  Restore one file-tool write if it has not changed\n"
    "  /delete <id>      Delete a saved session\n"
    "  /clear sessions   Delete all saved sessions\n\n"
    "[bold white]Planning[/bold white]\n"
    "  /plan             Enable plan mode\n"
    "  /plan off         Disable plan mode\n"
    "  /plan show        Show current plan\n"
    "  /plan clear       Clear current plan\n"
    "  /ultraplan <desc> Deep planning via dedicated sub-agent\n\n"
    "[bold white]Review[/bold white]\n"
    "  /review           Review uncommitted Git changes\n"
    "  /review <rev>     Review a commit or range, e.g. HEAD~3..HEAD or main...HEAD\n"
    "  /review ... -- <notes>  Add focus notes for the reviewer\n\n"
    "[bold white]Multi-Agent[/bold white]\n"
    "  /team             View team status\n"
    "  /coordinator      Toggle coordinator mode\n"
    "  /coordinator off  Disable coordinator mode\n\n"
    "[bold white]Inspect[/bold white]\n"
    "  /mode (solo|auto|ultra|status)  Solo: alone; Auto: selective; Ultra: proactive\n"
    "  /permissions (ask|full|status) Select permissions\n"
    "  /media            Media models, generation and jobs\n"
    "  /attach <paths>   Attach files (quote paths with spaces)\n"
    "  /attach list|remove <number>|clear  Manage next-message files\n"
    "  /todos            View structured todos\n"
    "  /tools            View tool activity\n"
    "  /agents           View subagent registry\n"
    "  /sandbox (host|workspace|status) Select execution isolation\n"
    "  /status           View runtime status\n"
    "  /git              View repository and branch\n\n"
    "  /summary [all]    View saved outputs, sources and tool counts\n"
    "  /history [agent-id|-] [cursor]    Read a saved dialogue page without running it\n"
    "  /link             Show this chat's local deep link\n\n"
    "[bold white]Model & Provider[/bold white]\n"
    "  /model            Select a saved API and model\n"
    "  /model status     Show current model runtime\n"
    "  /model list       List saved API models\n"
    "  /model use 2      Switch to a saved model\n"
    "  /thinking         Show Thinking settings; /thinking enabled|disabled|default\n"
    "  /thinking effort high   Set model effort independently of collaboration\n\n"
    "[bold white]Other[/bold white]\n"
    "  /palette          Open command palette\n"
    "  /quit             Exit CLI\n"
)

CORE_HELP_TEXT = (
    "/model · /thinking · /attach · /permissions · /sandbox\n"
    "/mode (solo|auto|status) · /agents · /tools\n"
    "/new · /sessions · /resume ID · /continue · /pending · /withdraw ID\n"
    "/context · /compact · /history · /summary · /git · /link · /undo ID\n"
    "/palette · /quit"
)


async def handle_slash_command(
    *,
    user_input: str,
    normalized_input: str,
    engine_getter,
    tui,
    console,
    require_idle_session,
    fresh_session,
    prompt_auto_commit,
    load_config_fn,
    use_saved_model_fn,
    interactive_model_switch_fn,
):
    """Dispatch slash commands.

    Returns a tuple ``(action, next_user_input, turn_options)`` where ``action`` is:
    - ``"continue"``: command handled completely, continue prompt loop
    - ``"break"``: exit CLI loop
    - ``"submit"``: fall through to ``engine.submit_message(next_user_input, **turn_options)``
    """
    engine = engine_getter()
    turn_options: dict = {}

    if normalized_input in {"/quit", "/q", "/exit"}:
        console.print("[dim]Session terminated.[/dim]")
        return "break", user_input, turn_options

    if normalized_input == "/help":
        help_text = CORE_HELP_TEXT if edition() == "core" else FULL_HELP_TEXT
        console.print(Panel(help_text, title="Commands", border_style="cyan", expand=False))
        return "continue", user_input, turn_options

    if normalized_input == "/new":
        require_idle_session()
        if engine.session_manager.owns_writer(engine.session_id) and not engine.persist_session_state():
            raise OSError(engine.session_manager.last_save_error)
        old_sid = engine.session_id
        await fresh_session()
        console.print(f"[bold green]New session started.[/bold green] Previous session: [dim]{old_sid[:8]}...[/dim]")
        return "continue", user_input, turn_options

    if normalized_input == "/sessions":
        console.print(engine.session_manager.get_recent_sessions())
        return "continue", user_input, turn_options

    if normalized_input.startswith("/delete "):
        parts = user_input.strip().split(maxsplit=1)
        if len(parts) > 1:
            target_sid = parts[1].strip()
            if target_sid == engine.session_id:
                console.print("[red]Cannot delete the active session. Use /new first.[/red]")
            elif engine.session_manager.delete_session(target_sid):
                console.print(f"[green]Session [bold]{target_sid[:8]}...[/bold] deleted.[/green]")
            else:
                console.print(f"[red]Session '{target_sid}' not found.[/red]")
        return "continue", user_input, turn_options

    if normalized_input == "/clear sessions":
        confirm = console.input("[bold yellow]Delete ALL saved sessions? (y/N): [/bold yellow]").strip().lower()
        if confirm == "y":
            require_idle_session()
            count = engine.session_manager.clear_all_sessions()
            await fresh_session()
            console.print(f"[green]Cleared {count} saved session(s).[/green]")
        else:
            console.print("[dim]Cancelled.[/dim]")
        return "continue", user_input, turn_options

    if normalized_input.startswith("/resume "):
        require_idle_session()
        items = user_input.split(" ")
        if len(items) > 1:
            sid = items[1]
            if engine.load_session(sid):
                from xuloom.terminal_actions import restore_permissions
                restore_permissions(engine)
                console.print(
                    Panel(
                        engine.get_resume_summary(),
                        title=f"Session '{sid[:8]}...' recovered",
                        border_style="green",
                        expand=False,
                    )
                )
                pending_auto_commit = engine.get_pending_auto_commit_proposal()
                if pending_auto_commit:
                    await prompt_auto_commit(pending_auto_commit)
            else:
                console.print(f"[red]Error: Failed to resume session '{sid}'.[/red]")
        return "continue", user_input, turn_options

    if normalized_input == "/pending":
        if not engine.user_inbox:
            console.print("No undelivered instructions.")
        for item in engine.user_inbox:
            console.print(f"{item['id']}  {item['text']}", markup=False)
        return "continue", user_input, turn_options

    if normalized_input == "/withdraw" or normalized_input.startswith("/withdraw "):
        from xuloom.core.steering import withdraw
        parts = user_input.strip().split(maxsplit=1)
        if len(parts) == 1:
            console.print("Use /pending to find the instruction ID, then /withdraw <id>.")
            return "continue", user_input, turn_options
        try:
            removed = withdraw(engine, parts[1])
        except (OSError, ValueError) as error:
            console.print(str(error), markup=False)
        else:
            console.print("Instruction withdrawn." if removed else "No undelivered instruction with that ID.")
        return "continue", user_input, turn_options

    if normalized_input == "/continue":
        from xuloom.core.messages import original_user_message
        if getattr(engine, "goal", None) and engine.goal["status"] not in {"completed", "cancelled", "budget_exhausted"}:
            console.print("Use the goal's resume command to continue this goal.")
            return "continue", user_input, turn_options
        if not original_user_message(engine.messages) or (
            not engine.user_inbox and (getattr(engine, "last_run_result", None) or {}).get("reason") != "cancelled"
        ):
            console.print("No stopped task to continue.")
            return "continue", user_input, turn_options
        turn_options.update(resume=True, display_text="/continue")
        return "submit", "", turn_options

    if normalized_input.startswith("/plan"):
        raw = user_input.strip()
        parts = raw.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in {"", "on"}:
            engine.set_mode("plan")
            engine.persist_session_state()
            console.print("[bold green]Plan mode enabled.[/bold green] Mutating workspace tools will now be blocked.")
        elif arg in {"off", "exit", "normal"}:
            engine.set_mode("normal")
            engine.persist_session_state()
            console.print("[bold green]Returned to normal mode.[/bold green]")
        elif arg in {"show", "status"}:
            current_plan = engine.get_plan() or "[dim]Current plan is empty.[/dim]"
            console.print(Panel(current_plan, title=f"Plan Mode: {engine.get_mode()}", border_style="cyan", expand=False))
        elif arg == "clear":
            engine.plan_manager.clear_plan()
            engine.persist_session_state()
            console.print("[bold green]Current plan cleared.[/bold green]")
        else:
            console.print("[red]Unknown /plan argument.[/red] Use: /plan, /plan off, /plan show, /plan clear")
        return "continue", user_input, turn_options

    if normalized_input == "/todos":
        console.print(Panel(engine.get_todo_summary(), title="Structured Todos", border_style="cyan", expand=False))
        return "continue", user_input, turn_options

    if normalized_input == "/agents":
        console.print(Panel(engine.get_agents_summary(), title="Subagent Registry", border_style="cyan", expand=False))
        return "continue", user_input, turn_options

    if normalized_input == "/tools":
        console.print(Panel(engine.get_tools_summary(), title="Tool Activity", border_style="cyan", expand=False))
        return "continue", user_input, turn_options

    if normalized_input == "/link":
        from xuloom.features.chat_links import chat_link, resolve_link
        url = chat_link(engine.session_cwd, engine.session_id)
        resolve_link(url)
        console.print(url, markup=False)
        return "continue", user_input, turn_options

    if normalized_input in {"/git", "/git-status"}:
        from xuloom.features.workspace_files import git_status
        console.print_json(data=await git_status(engine.session_cwd))
        return "continue", user_input, turn_options

    if normalized_input in {"/summary", "/summary all"}:
        from xuloom.features.session_summary import read_summary
        console.print_json(data=read_summary(engine.session_cwd, engine.session_id, all_turns=normalized_input.endswith(" all")))
        return "continue", user_input, turn_options

    if normalized_input == "/history" or normalized_input.startswith("/history "):
        from xuloom.features.agent_history import command_params, inspect
        values = command_params(user_input.strip().partition(" ")[2])
        console.print_json(
            data=await inspect(engine.session_cwd, engine.session_id, agent_id=values["agentId"], cursor=values["cursor"])
        )
        return "continue", user_input, turn_options

    if normalized_input == "/context" or normalized_input.startswith("/compact"):
        from xuloom.context.compaction import status
        if normalized_input.startswith("/compact"):
            focus = user_input.strip().partition(" ")[2]
            try:
                engine.abort_event.clear()
                await engine._apply_layered_compaction_if_needed(
                    lambda text: console.print(text, markup=False), force=True, focus=focus
                )
            except Exception as error:
                console.print(str(error), markup=False)
        console.print_json(data=status(engine))
        return "continue", user_input, turn_options

    if normalized_input == "/status":
        console.print(Panel(engine.get_runtime_summary(), title="Runtime Status", border_style="cyan", expand=False))
        return "continue", user_input, turn_options

    if normalized_input.startswith("/ultraplan"):
        raw = user_input.strip()
        parts = raw.split(maxsplit=1)
        description = parts[1].strip() if len(parts) > 1 else ""
        if not description:
            console.print("[yellow]Usage:[/yellow] /ultraplan <task description>")
            console.print("[dim]Launches a dedicated planning sub-agent that produces a comprehensive plan.[/dim]")
            return "continue", user_input, turn_options
        seed_plan = engine.get_plan() or ""
        console.print(f"[bold cyan]Launching Ultraplan...[/bold cyan] [dim]{description[:80]}{'...' if len(description) > 80 else ''}[/dim]")
        with console.status("[bold cyan]Ultraplan running — deep analysis in progress...", spinner="dots"):
            result = await engine.launch_ultraplan(description=description, seed_plan=seed_plan)
        if result.get("ok"):
            console.print(
                Panel(
                    result.get("plan", "")[:3000] or "[dim]Empty plan returned.[/dim]",
                    title=f"[bold green]Ultraplan Complete[/bold green] ({result.get('elapsed_s', 0):.0f}s)",
                    border_style="green",
                    expand=False,
                )
            )
            console.print("[dim]Plan has been written to session. Use /plan show to view full plan.[/dim]")
        else:
            console.print(f"[bold red]Ultraplan failed:[/bold red] {result.get('error', 'Unknown error')}")
        return "continue", user_input, turn_options

    if normalized_input == "/team":
        console.print(Panel(engine.get_team_summary(), title="Team Status", border_style="cyan", expand=False))
        return "continue", user_input, turn_options

    if normalized_input.startswith("/coordinator"):
        raw = user_input.strip()
        parts = raw.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in {"off", "disable"}:
            engine.disable_coordinator_mode()
            engine.persist_session_state()
            console.print("[bold green]Coordinator mode disabled.[/bold green] Full tool set restored.")
        else:
            engine.enable_coordinator_mode()
            engine.persist_session_state()
            console.print(
                "[bold green]Coordinator mode enabled.[/bold green]\n"
                "[dim]Tool set restricted to orchestration tools only.\n"
                "Use agent_tool to spawn workers, send_message_tool to coordinate.\n"
                "Type /coordinator off to restore full tool access.[/dim]"
            )
        return "continue", user_input, turn_options

    if normalized_input.startswith("/undo "):
        try:
            console.print(json.dumps(await engine.undo_file(user_input.split(maxsplit=1)[1].strip()), ensure_ascii=False))
        except Exception as error:
            console.print("Undo refused: " + str(error))
        return "continue", user_input, turn_options

    if normalized_input == "/thinking" or normalized_input.startswith("/thinking "):
        parts = user_input.strip().split()
        if len(parts) == 1:
            console.print(json.dumps(engine.reasoning_profile or {"effort": engine.reasoning_effort or "default"}, ensure_ascii=False))
            console.print("[dim]/thinking enabled|disabled|default   /thinking effort low|medium|high|xhigh|max|default[/dim]")
        else:
            try:
                if len(parts) == 2:
                    result = engine.set_reasoning_options(thinking=parts[1])
                elif len(parts) == 3 and parts[1] == "effort":
                    result = engine.set_reasoning_options(effort=parts[2])
                else:
                    raise ValueError("Use /thinking enabled|disabled|default or /thinking effort <level>")
                if not engine.persist_session_state():
                    raise OSError("Thinking settings could not be saved")
                console.print(json.dumps(result, ensure_ascii=False))
            except (ValueError, OSError, RuntimeError) as error:
                console.print("Thinking settings: " + str(error))
        return "continue", user_input, turn_options

    if normalized_input.startswith("/model"):
        raw = user_input.strip()
        parts = raw.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg == "status":
            info = Table(title="Model Runtime", border_style="cyan", expand=False)
            info.add_column("Setting", style="bold")
            info.add_column("Value", style="cyan")
            info.add_row("Provider", engine.model_provider)
            info.add_row("Model", engine.primary_model)
            info.add_row("Fallback", engine.fallback_model or "(same)")
            info.add_row("API Base URL", engine.api_base_url or "(default)")
            key_name = "OPENAI_API_KEY" if engine.model_provider == "openai" else "ANTHROPIC_API_KEY"
            info.add_row("API Key", "✓ set" if os.environ.get(key_name) else "✗ not set")
            console.print(info)
        elif arg == "list" or arg.startswith("use "):
            cfg = load_config_fn()
            choices = [(connection, model) for connection in connections(cfg) for model in connection.get("models", [])]
            if arg == "list":
                table = Table(title="Saved API Models", border_style="cyan")
                for heading in ("#", "API", "Model"):
                    table.add_column(heading)
                for index, (connection, model) in enumerate(choices, 1):
                    table.add_row(str(index), connection.get("name", connection["id"]), model)
                console.print(table)
                console.print("[dim]Use /model use <number> to switch, or /model to choose from the saved catalog.[/dim]")
            else:
                number = raw.split(maxsplit=2)[2].strip()
                if not number.isdigit() or not 1 <= int(number) <= len(choices):
                    console.print("[red]Choose a valid number from /model list.[/red]")
                    return "continue", user_input, turn_options
                connection, model = choices[int(number) - 1]
                await use_saved_model_fn(engine, connection["id"], model)
        else:
            await interactive_model_switch_fn(engine, tui)
        return "continue", user_input, turn_options

    if normalized_input.split(maxsplit=1)[0] == "/review":
        from xuloom.features.review import SKILL, review_request
        try:
            engine.tool_context["skill_registry"].resolve(SKILL)
            review_input, turn_options = await review_request(engine.session_cwd, user_input.strip()[len("/review") :])
        except ValueError as error:
            console.print("Review: " + str(error), markup=False)
            return "continue", user_input, turn_options
        turn_options["display_text"] = user_input.strip()
        return "submit", review_input, turn_options

    return "submit", user_input, turn_options
