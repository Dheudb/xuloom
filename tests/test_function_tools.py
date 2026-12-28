
import unittest
from typing import Annotated, List, Literal, Optional

from pydantic import BaseModel, Field

from xuloom import PluginAPI, tool
from xuloom.models import ToolCall, model_response
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.function import function_tool

from tests.test_model_adapters import AdapterFixture


@tool(read_only=True)
async def lookup_ticket(ticket_id: str, include_history: bool = False) -> dict:
    """Return the status of an internal ticket.

    Args:
        ticket_id: Ticket identifier such as "T-123".
        include_history: Also return past
            status changes.

    Returns:
        The ticket record.
    """
    return {"id": ticket_id, "status": "open", "history": ["new"] if include_history else []}


@tool(name="word-count")
def count_words(text: str, mode: Literal["words", "chars"] = "words",
                limit: Annotated[int, Field(ge=1, le=100)] = 10, context=None) -> str:
    """Count words or characters."""
    value = len(text.split()) if mode == "words" else len(text)
    return f"{min(value, limit)} in {context.get('session_cwd') is not None}"


class SchemaTests(unittest.TestCase):
    def test_schema_description_and_defaults_come_from_the_function(self):
        self.assertTrue(isinstance(lookup_ticket, type) and issubclass(lookup_ticket, BaseAgenticTool))
        definition = lookup_ticket.get_tool_definition()
        self.assertEqual(definition["name"], "lookup_ticket")
        self.assertEqual(definition["description"], "Return the status of an internal ticket.")
        properties = definition["input_schema"]["properties"]
        self.assertEqual(definition["input_schema"]["required"], ["ticket_id"])
        self.assertEqual(properties["ticket_id"]["description"], 'Ticket identifier such as "T-123".')
        self.assertEqual(properties["include_history"]["description"], "Also return past status changes.")
        self.assertIs(properties["include_history"]["default"], False)
        self.assertEqual((lookup_ticket.is_read_only, lookup_ticket.risk_level), (True, "low"))

    def test_context_is_injected_not_exposed_and_constraints_are_kept(self):
        schema = count_words.get_tool_definition()["input_schema"]
        self.assertEqual(sorted(schema["properties"]), ["limit", "mode", "text"])
        self.assertEqual(schema["properties"]["mode"]["enum"], ["words", "chars"])
        self.assertEqual((schema["properties"]["limit"]["minimum"], schema["properties"]["limit"]["maximum"]), (1, 100))
        self.assertEqual((count_words.name, count_words.risk_level), ("word-count", "high"))

    def test_invalid_definitions_are_rejected(self):
        def undocumented(x: int):
            return x
        with self.assertRaisesRegex(ValueError, "needs a description"):
            function_tool(undocumented)
        function_tool(undocumented, description="ok")  # an explicit description is enough

        def variadic(*items: str):
            """Many items."""
        with self.assertRaises(TypeError):
            function_tool(variadic)
        with self.assertRaisesRegex(ValueError, "Invalid tool name"):
            function_tool(lambda: None, description="x")  # "<lambda>"
        with self.assertRaises(ValueError):
            function_tool(undocumented, description="x", risk_level="extreme")

    def test_optional_and_list_types(self):
        @tool
        def tag(names: List[str], note: Optional[str] = None) -> List[str]:
            """Tag things."""
            return names
        schema = tag.get_tool_definition()["input_schema"]
        self.assertEqual(schema["properties"]["names"]["type"], "array")
        self.assertEqual(schema["required"], ["names"])


class EngineTests(AdapterFixture):
    async def test_nested_aliases_and_validators_survive_dispatch(self):
        from pydantic import field_validator

        class Label(BaseModel):
            text: str = Field(alias="labelText")

            @field_validator("text")
            @classmethod
            def prefix(cls, value):
                return "tag:" + value

        @tool(read_only=True)
        def tagged(label: Label) -> str:
            """Return a tag."""
            return label.text

        self.adapter.script = [model_response(tool_calls=[ToolCall("t", "tagged", {"label": {"labelText": "x"}})]),
                               model_response(text="done")]
        async with self.engine(extra_tools=(tagged,)) as engine:
            await engine.run("tag", sys_print_callback=lambda *_: None)
        self.assertEqual(self.adapter.requests[1].messages[-1]["content"][0]["content"], "tag:x")
        self.assertEqual(await tagged()(label={"labelText": "y"}), "tag:y")

    async def test_nested_models_reach_decorated_functions(self):
        class Ticket(BaseModel):
            number: int = Field(gt=0)

        @tool(read_only=True)
        def lookup(ticket: Ticket, related: list[Ticket], context=None) -> str:
            """Look up related tickets."""
            return f"{ticket.number}/{related[0].number}/{bool(context['session_cwd'])}"

        @tool(read_only=True)
        async def details(ticket: Ticket) -> str:
            """Get ticket details."""
            return f"ticket {ticket.number}"

        self.adapter.script = [
            model_response(tool_calls=[
                ToolCall("sync", "lookup", {"ticket": {"number": "7"}, "related": [{"number": 8}]}),
                ToolCall("async", "details", {"ticket": {"number": 9}}),
                ToolCall("invalid", "details", {"ticket": {"number": 0}}),
            ]),
            model_response(text="done"),
        ]
        async with self.engine(extra_tools=(lookup, details)) as engine:
            await engine.run("look up", sys_print_callback=lambda *_: None)
        results = {block["tool_use_id"]: block for block in self.adapter.requests[1].messages[-1]["content"]}
        self.assertEqual(results["sync"]["content"], "7/8/True")
        self.assertEqual(results["async"]["content"], "ticket 9")
        self.assertTrue(results["invalid"]["is_error"])
        self.assertIn("Invalid tool input", results["invalid"]["content"])

    async def test_decorated_tools_run_in_the_normal_pipeline_with_validation(self):
        self.adapter.script = [
            model_response(tool_calls=[ToolCall("1", "lookup_ticket", {"ticket_id": "T-1", "include_history": True}),
                                       ToolCall("2", "word-count", {"text": "a b c", "limit": 0})]),
            model_response(text="done"),
        ]
        async with self.engine(extra_tools=(lookup_ticket, count_words)) as engine:
            result = await engine.run("look it up", sys_print_callback=lambda *_: None)
            self.assertTrue(result.ok, result)
        results = {block["tool_use_id"]: block for message in self.adapter.requests[1].messages
                   for block in message.get("content", []) if isinstance(block, dict) and block.get("type") == "tool_result"}
        self.assertFalse(results["1"]["is_error"])
        self.assertIn('"history": ["new"]', str(results["1"]["content"]))  # dict result sent as JSON
        self.assertTrue(results["2"]["is_error"])  # limit=0 violates ge=1 and is rejected before running
        self.assertIn("Invalid tool input", str(results["2"]["content"]))

    async def test_each_engine_gets_its_own_instance(self):
        async with self.engine(extra_tools=(lookup_ticket,)) as first, self.engine(extra_tools=(lookup_ticket,), cwd=str(self.root)) as second:
            one, two = first.available_tools["lookup_ticket"], second.available_tools["lookup_ticket"]
            self.assertIsNot(one, two)
            self.assertIs(one.context, first.tool_context)
            self.assertIs(two.context, second.tool_context)

    async def test_shared_tool_instance_keeps_each_engine_workspace_and_session(self):
        from pathlib import Path

        @tool(read_only=True, workspace_paths={"file_path": False})
        def locate(file_path: str, context=None) -> str:
            """Show the bound session and the path used for this invocation."""
            return context["session_cwd"] + "|" + file_path

        instance = locate()
        for registration in ("config", "plugin", "late"):
            def plugin(api):
                api.add_tool(instance, latent=True)

            options = {"config": {"extra_tools": (instance,)}, "plugin": {"plugins": (plugin,)}, "late": {}}[registration]
            async with self.engine(**options) as first, self.engine(cwd=str(self.root), **options) as second:
                if registration == "late":
                    first.register_tool(instance)
                    second.register_tool(instance)
                if registration == "plugin":
                    second.activate_tools(["locate"])
                    first.activate_tools(["locate"])
                with self.subTest(registration=registration):
                    for engine in (first, second):
                        bound = engine.available_tools["locate"]
                        payload = bound.prepare_input({"file_path": "common.txt"})
                        expected = str(Path(engine.session_cwd) / "common.txt")
                        self.assertEqual(await bound(**payload), engine.session_cwd + "|" + expected)
                        self.assertIs(bound.context, engine.tool_context)
                    self.assertIsNot(first.available_tools["locate"], second.available_tools["locate"])

    async def test_nonisolating_copy_cannot_rebind_parent_context(self):
        from xuloom.agents.role_runtime import filter_tools

        class Singleton(lookup_ticket):
            def __copy__(self):
                return self

        instance = Singleton()
        async with self.engine(extra_tools=[instance]) as first, self.engine() as sibling:
            with self.assertRaisesRegex(TypeError, "independent"):
                sibling.register_tool(instance)
            with self.assertRaisesRegex(TypeError, "independent"):
                filter_tools({instance.name: instance}, None)
            self.assertIs(instance.context, first.tool_context)
            self.assertNotIn(instance.name, sibling.available_tools)

    async def test_closed_or_rejected_engine_does_not_pin_custom_context(self):
        first, second = lookup_ticket(), lookup_ticket()
        with self.assertRaisesRegex(ValueError, "already registered"):
            self.engine(extra_tools=(first, second))
        self.assertNotIn("session_cwd", first.context)
        external = lookup_ticket()
        async with self.engine(extra_tools=(external,)) as engine:
            self.assertIs(external.context, engine.tool_context)
        self.assertNotIn("session_cwd", external.context)

    async def test_rolled_back_plugin_releases_its_tool_context(self):
        external = lookup_ticket()

        def install(api):
            api.add_tool(external)
            api.add_tool(lookup_ticket)

        with self.assertRaisesRegex(ValueError, "already registered"):
            self.engine(plugins=(install,))
        self.assertNotIn("session_cwd", external.context)

    async def test_plugins_can_add_decorated_tools(self):
        def register(api: PluginAPI):
            api.add_tool(count_words, latent=True)
        async with self.engine(plugins=(register,)) as engine:
            self.assertIn("word-count", engine.latent_tools)
        with self.assertRaises(TypeError):
            PluginAPI("x").add_tool(object())


if __name__ == "__main__":
    unittest.main()
