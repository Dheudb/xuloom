"""Capture only request shapes and counters from two isolated local fake-model runs.

Run with the Python environment of the checkout to measure, from its root.
No request text, credentials, user paths or raw provider replies are exported.
"""
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
from test_model_adapters import AdapterFixture, ToolCall, model_response
from test_noninteractive_cli import CliTests
from xuloom import __version__


def size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def shape(tools):
    return {d["name"]: list(d.get("input_schema", d.get("parameters", {})).get("properties", {})) for d in tools}


def metrics(events):
    return next(({k: v for k, v in e.items() if isinstance(v, (int, float))}
                 for e in events if e["type"] == "run_metrics"), None)


async def scripted():
    ctx = AdapterFixture()
    await ctx.asyncSetUp()
    try:
        ctx.adapter.script = [
            model_response(tool_calls=[ToolCall("c1", "file_write_tool", {"file_path": "a.txt", "content": "hi\n"})],
                           input_tokens=10, output_tokens=2),
            model_response(text="written", input_tokens=12, output_tokens=1),
        ]
        async with ctx.engine() as engine:
            start = time.perf_counter()
            events = [e async for e in engine.submit_message("write a.txt", sys_print_callback=lambda _: None)]
            elapsed = round((time.perf_counter() - start) * 1000, 2)
            assert events[-1]["result"]["ok"] and (ctx.root / "work/a.txt").read_text() == "hi\n"
            assert len(ctx.adapter.requests) == 2 and len(engine.recent_tool_activity) == 1
            requests = []
            for request in ctx.adapter.requests:
                blocks = [{k: b[k] for k in ("type", "name", "id", "tool_use_id", "is_error") if k in b}
                          for m in request.messages for b in m["content"] if isinstance(b, dict)]
                requests.append(dict(tools=shape(request.tools), tool_bytes=size(request.tools),
                                     system_chars=len(request.system_prompt), roles=[m["role"] for m in request.messages],
                                     blocks=blocks))
            assert [b["tool_use_id"] for b in requests[-1]["blocks"] if "tool_use_id" in b] == ["c1"]
            return dict(elapsed_ms=elapsed, requests=requests, tokens=engine.session_token_usage, metrics=metrics(events),
                        attempts=sum(e["type"] == "tool_scheduled" for e in events))
    finally:
        await ctx.asyncTearDown()


def cli():
    ctx = CliTests()
    ctx.setUp()
    try:
        ctx.mode = "write"
        start = time.perf_counter()
        process, events, result = ctx.cli("exec", "Write effect.txt once", "--permission", "full")
        elapsed = round((time.perf_counter() - start) * 1000, 2)
        assert process.returncode == 0 and result["ok"] and (ctx.root / "effect.txt").read_text() == "ONCE"
        requests = []
        for request in ctx.requests:
            messages = request["messages"]
            requests.append(dict(keys=sorted(request), tools=shape([row["function"] for row in request["tools"]]),
                                 tool_bytes=size(request["tools"]), roles=[m["role"] for m in messages],
                                 calls=[(c["id"], c["function"]["name"]) for m in messages for c in m.get("tool_calls", [])],
                                 results=[m["tool_call_id"] for m in messages if m["role"] == "tool"]))
        assert len(requests) == 2 and requests[1]["results"] == ["effect"]
        return dict(elapsed_ms=elapsed, requests=requests, metrics=metrics(events))
    finally:
        ctx.tearDown()


if __name__ == "__main__":
    print(json.dumps(dict(version=__version__, scripted=asyncio.run(scripted()), cli=cli()), indent=2))
