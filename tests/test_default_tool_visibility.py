"""Model-facing defaults: useful tools without discovery or extra model turns."""
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.core.tool_catalog import visible
from xuloom.models import model_response


COMMON = {"command_tool", "file_read_tool", "file_write_tool", "file_edit_tool",
          "ask_user_question_tool", "grep_tool", "glob_tool", "tool_search_tool"}
WEB = {"web_search_tool", "web_fetch_tool"}


class DefaultToolVisibilityTests(AdapterFixture):
    async def test_first_requests_in_both_editions_and_modes(self):
        for edition, modes in (("core", ("solo", "auto")), ("full", ("solo", "auto", "ultra"))):
            for mode in modes:
                with self.subTest(edition=edition, mode=mode):
                    self.adapter.script = [model_response(text="hello")]
                    async with self.engine(edition=edition, collaboration_mode=mode) as engine:
                        expected = COMMON | (WEB | {"skill_tool"} if edition == "full" else set())
                        if mode != "solo":
                            expected |= {"spawn_agent"}
                        before = len(self.adapter.requests)
                        result = await engine.run("hello", sys_print_callback=lambda _: None)
                        self.assertTrue(result.ok, result)
                        self.assertEqual(len(self.adapter.requests), before + 1)
                        self.assertEqual({t["name"] for t in self.adapter.requests[-1].tools}, expected)
                        self.assertEqual(engine.activated_tools, set(), "Defaults do not become saved activations")
                        self.assertEqual(engine.subagent_registry, [])

    async def test_skill_presence_changes_visibility_without_prompt_injection(self):
        async with self.engine(edition="core") as engine:
            rules = engine._build_tool_prompt_summary()
            self.assertNotIn("skill_tool", visible(engine))
            path = Path(engine.session_cwd) / ".agents/skills/fixture/SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text("---\nname: fixture\ndescription: Local fixture\n---\nPRIVATE_SKILL_BODY\n", encoding="utf-8")
            self.assertIn("skill_tool", visible(engine))
            self.assertEqual(engine._build_tool_prompt_summary(), rules)
            self.assertNotIn("PRIVATE_SKILL_BODY", engine.context_builder.generate_system_prompt())
            path.unlink()
            self.assertNotIn("skill_tool", visible(engine))

    async def test_defaults_respect_disabled_tools_roles_and_plan_mode(self):
        from xuloom.agents.role_runtime import configure_role
        async with self.engine(edition="full", collaboration_mode="auto",
                               disabled_tools={"ask_user_question_tool", "grep_tool", "web_search_tool", "spawn_agent"}) as engine:
            self.assertFalse(set(visible(engine)) & set(engine.config.disabled_tools))
            self.assertIn("glob_tool", visible(engine))
            engine.set_mode("plan")
            self.assertNotIn("command_tool", visible(engine))
            self.assertIn("plan_tool", visible(engine))
            self.assertIn("exit_plan_mode", visible(engine))
            configure_role(engine, {"system_prompt": "Read only"}, allowed_tools=["file_read_tool"])
            with patch.object(engine.tool_context["skill_registry"], "active", side_effect=AssertionError("Do not scan unavailable skills")):
                self.assertEqual(set(visible(engine)), {"file_read_tool"})

    async def test_child_management_appears_without_tool_search(self):
        for edition in ("core", "full"):
            async with self.engine(edition=edition, collaboration_mode="auto") as engine:
                self.assertNotIn("agent_tool", visible(engine))
                engine.subagent_registry.append({"agent_id": "fixture", "status": "completed"})
                self.assertIn("agent_tool", visible(engine))
                self.assertNotIn("agent_tool", engine.activated_tools)

    async def test_background_task_controls_load_only_after_success_and_survive_restore(self):
        controls = {"task_status_tool", "task_read_tool", "task_kill_tool", "task_list_tool"}
        async with self.engine(edition="full") as engine:
            self.assertFalse(controls & set(visible(engine)))
            engine.activate_tools(["task_create_tool"])
            create = engine.available_tools["task_create_tool"]
            with patch.object(engine.shell_task_manager, "start_task", new=AsyncMock(side_effect=OSError("fixture failure"))):
                with self.assertRaises(OSError):
                    await create.execute(command="fixture")
            self.assertFalse(controls & set(visible(engine)))
            with patch.object(engine.shell_task_manager, "start_task", new=AsyncMock(return_value={"task_id": "fixture"})):
                await create.execute(command="fixture")
            self.assertTrue(controls <= set(visible(engine)))
            self.assertTrue(engine.persist_session_state())
            identity = engine.session_id
        async with self.engine(edition="full") as restored:
            self.assertTrue(restored.load_session(identity))
            self.assertTrue(controls <= set(visible(restored)))
