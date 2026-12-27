import unittest
from xuloom.protocols.dsml import ToolTextFilter, decode_tool_text

SCHEMA = [{"type": "function", "function": {"name": "agent_tool", "parameters": {"properties": {
    "prompt": {}, "run_in_background": {}, "values": {}}, "required": ["prompt"]}}}]


def envelope(parameters, name="agent_tool"):
    return f'<｜DSML｜tool_calls>\n<｜DSML｜invoke name="{name}">\n{parameters}\n</｜DSML｜invoke>\n</｜DSML｜tool_calls>'


class DSMLTests(unittest.TestCase):
    def test_wrapped_native_arguments_are_normalized_without_relaxing_validation(self):
        import json
        wrapped = '<｜DSML｜parameter name="arguments" string="false">{"prompt":"hello","run_in_background":true,"values":[1,2]}</｜DSML｜parameter>'
        arguments = json.loads(decode_tool_text(envelope(wrapped), SCHEMA)[1][0]["arguments"])
        self.assertEqual(arguments, {"prompt": "hello", "run_in_background": True, "values": [1, 2]})
        cases = [wrapped.replace('"prompt":"hello"', '"prompt":"hello","prompt":"second"'),
                 wrapped.replace('"prompt":"hello"', '"unknown":"hello"'),
                 wrapped.replace('string="false"', 'string="true"'),
                 wrapped + '<｜DSML｜parameter name="prompt" string="true">override</｜DSML｜parameter>',
                 '<｜DSML｜parameter name="arguments" string="false">[]</｜DSML｜parameter>']
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                decode_tool_text(envelope(value), SCHEMA)
        # A tool that actually declares arguments must receive it unchanged.
        schema = [{"function": {"name": "agent_tool", "parameters": {"properties": {"arguments": {}}}}}]
        self.assertEqual(json.loads(decode_tool_text(envelope(wrapped), schema)[1][0]["arguments"]), {"arguments": arguments})
    def test_decode_strings_json_and_parallel_calls(self):
        parameters = '<｜DSML｜parameter name="prompt" string="true">你好\n<>& raw</｜DSML｜parameter>\n<｜DSML｜parameter name="run_in_background" string="false">true</｜DSML｜parameter>\n<｜DSML｜parameter name="values" string="false">[1,{"nested":false}]</｜DSML｜parameter>'
        body = envelope(parameters)
        import json
        visible, calls = decode_tool_text("开始。\n\n" + body, SCHEMA)
        self.assertEqual(visible, "开始。\n\n")
        args = json.loads(calls[0]["arguments"])
        self.assertEqual(args["prompt"], "你好\n<>& raw")
        self.assertIs(args["run_in_background"], True)
        self.assertEqual(args["values"], [1, {"nested": False}])
        ten = body.replace('<｜DSML｜invoke name="agent_tool">\n' + parameters + '\n</｜DSML｜invoke>', '\n'.join(['<｜DSML｜invoke name="agent_tool">\n' + parameters + '\n</｜DSML｜invoke>'] * 10))
        self.assertEqual(len(decode_tool_text(ten, SCHEMA)[1]), 10)

    def test_stream_holds_split_tags_without_breaking_plain_text(self):
        text = "现在开始。\n" + envelope('<｜DSML｜parameter name="prompt" string="true">你好</｜DSML｜parameter>')
        gate = ToolTextFilter()
        visible = ''.join(gate.feed(char) for char in text)
        clean, calls = decode_tool_text(text, SCHEMA)
        visible += gate.finish(clean)
        self.assertEqual(visible, "现在开始。\n")
        self.assertEqual(len(calls), 1)
        gate = ToolTextFilter()
        self.assertEqual(gate.feed("x <") + gate.finish("x <"), "x <")

    def test_documentation_is_text_and_not_a_tool_invocation(self):
        block = envelope('<｜DSML｜parameter name="prompt" string="true">example</｜DSML｜parameter>')
        for text in ["```xml\n" + block + "\n```", "Here is `" + block + "`", "> " + block, block + "\nThis was an example."]:
            self.assertEqual(decode_tool_text(text, SCHEMA), (text, []))

    def test_malformed_unavailable_or_duplicate_calls_fail_as_a_whole(self):
        valid = '<｜DSML｜parameter name="prompt" string="true">hello</｜DSML｜parameter>'
        cases = [envelope(valid, "unavailable"), envelope(valid)[:-8], envelope(valid + valid),
                 envelope(valid.replace('name="prompt"', 'name="unknown"')),
                 envelope(valid + '<｜DSML｜parameter name="values" string="false">NaN</｜DSML｜parameter>'),
                 envelope('')]
        for text in cases:
            with self.subTest(text=text[:60]), self.assertRaises(ValueError):
                decode_tool_text(text, SCHEMA)

    def test_fence_delimiters_and_indentation_do_not_authorize_examples(self):
        body = envelope('<｜DSML｜parameter name="prompt" string="true">example</｜DSML｜parameter>')
        for prefix in ("````xml\n", "  ````xml\n```\n", "~~~\n~~~~ trailing\n",
                       "`a` and ``a\n", "    ", "\t", "````\r\n```\r\n"):
            text = prefix + body
            with self.subTest(prefix=prefix):
                self.assertEqual(decode_tool_text(text, SCHEMA), (text, []))
                gate = ToolTextFilter()
                self.assertEqual("".join(gate.feed(c) for c in text), text)

    def test_unmatched_inline_marks_in_a_closed_block_do_not_hide_real_calls(self):
        body = envelope('<｜DSML｜parameter name="prompt" string="true">real</｜DSML｜parameter>')
        for prefix in ("```js\nconst tick = '`'\n```\n", "~~~js\n`\n~~~~\n", "escaped \\`\n"):
            clean, calls = decode_tool_text(prefix + body, SCHEMA)
            self.assertEqual(clean, prefix)
            self.assertEqual(len(calls), 1)
            gate = ToolTextFilter()
            self.assertEqual("".join(gate.feed(c) for c in prefix + body), prefix)

    def test_old_history_does_not_present_unexecuted_markup_as_a_result(self):
        from xuloom.desktop.bridge import DesktopBridge
        text = "准备启动。\n" + envelope('<｜DSML｜parameter name="prompt" string="true">hello</｜DSML｜parameter>')
        history = DesktopBridge.history([{"role": "assistant", "content": [{"type": "text", "text": text}]}])
        self.assertNotIn("DSML", history[0]["text"])
        self.assertIn("未执行", history[0]["text"])
