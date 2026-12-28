"""Owned stdio connection to a language server."""
import asyncio
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

_MAX_BODY = 16 * 1024 * 1024
_MAX_DOCUMENTS = 32


def _command(command, args):
    # On Windows the common npm entry points are .cmd shims. Start their Node
    # scripts directly so we own the server process, without an extra shell.
    executable = shutil.which(command)
    if not executable:
        raise FileNotFoundError(command)
    program = Path(executable).absolute()
    if os.name == "nt" and program.suffix.lower() == ".cmd":
        script = {"pyright-langserver": "pyright/langserver.index.js",
                  "typescript-language-server": "typescript-language-server/lib/cli.mjs"}.get(program.stem.lower())
        node = shutil.which("node.exe")
        if script and node:
            entry = program.parent / "node_modules" / script
            if entry.is_file():
                return [node, str(entry), *args]
    return [str(program), *args]


def _frame(message):
    body = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False, allow_nan=False).encode()
    if len(body) > _MAX_BODY:
        raise ValueError("Language server request exceeds the message size limit")
    return f"Content-Length: {len(body)}\r\n\r\n".encode() + body


async def _read_frame(stream):
    headers = await stream.readuntil(b"\r\n\r\n")
    lengths = []
    for line in headers[:-4].split(b"\r\n"):
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            lengths.append(value.strip())
    if len(lengths) != 1 or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= _MAX_BODY:
        raise ValueError("Invalid language server frame size")
    message = json.loads((await stream.readexactly(int(lengths[0]))).decode())
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise ValueError("Invalid language server message")
    return message


class LSPBridge:
    def __init__(self, command: str, args: list, *, cwd=None):
        self.command = command
        self.args = args
        self.cwd = Path(cwd or os.getcwd()).absolute()
        self.process = None
        self._msg_id = 0
        self.pending_requests = {}
        self.capabilities = {}
        self._read_task = None
        self._stopping = None
        self._initialized = False
        self._documents = {}
        self.diagnostic_callback = None

    @property
    def alive(self):
        return (self.process is not None and self.process.returncode is None and self._read_task is not None
                and not self._read_task.done() and self._stopping is None)

    def set_diagnostic_callback(self, cb):
        self.diagnostic_callback = cb

    async def start(self):
        if self.process is not None or self._stopping is not None:
            raise RuntimeError("This language server was already started")
        try:
            self.process = await asyncio.create_subprocess_exec(
                *_command(self.command, self.args), cwd=self.cwd,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self._read_task = asyncio.create_task(self._listen())
            result = await self.send_request("initialize", {
                "processId": os.getpid(), "rootUri": self.cwd.as_uri(),
                "capabilities": {"workspace": {"configuration": True}},
            })
            if not isinstance(result, dict) or not isinstance(result.get("capabilities"), dict):
                raise ValueError("Invalid language server initialization")
            self.capabilities = result["capabilities"]
            self.send_notification("initialized", {})
            self._initialized = True
            return True
        except asyncio.CancelledError:
            await self.stop()
            raise
        except Exception:
            # stdout may carry CLI JSON or desktop RPC, never print a startup warning there.
            await self.stop()
            return False

    def _disconnect(self):
        for future in self.pending_requests.values():
            if not future.done():
                future.set_exception(ConnectionError("Language server disconnected"))
        self.pending_requests.clear()

    async def _listen(self):
        try:
            while True:
                message = await _read_frame(self.process.stdout)
                if "method" in message:
                    self._server_message(message)
                    continue
                identity = message.get("id")
                future = self.pending_requests.get(identity) if type(identity) is int else None
                if future is None or future.done():
                    continue
                if "error" in message:
                    future.set_exception(RuntimeError(f"Language server error: {message['error']}"))
                elif "result" in message:
                    future.set_result(message["result"])
                else:
                    future.set_exception(ValueError("Language server reply has no result"))
        except (OSError, EOFError, asyncio.LimitOverrunError, ValueError, RecursionError):
            pass
        finally:
            self._disconnect()
            if self._stopping is None:
                self._begin_stop()

    def _server_message(self, message):
        method = message["method"]
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if "id" in message:
            # Server-to-client IDs are independent of our outgoing request IDs.
            items = params.get("items")
            if method == "workspace/configuration" and isinstance(items, list):
                reply = {"result": [None] * len(items)}
            else:
                reply = {"error": {"code": -32601, "message": "Unsupported client method"}}
            self.process.stdin.write(_frame({"id": message["id"], **reply}))
        elif method == "textDocument/publishDiagnostics" and self.diagnostic_callback:
            with suppress(Exception):
                self.diagnostic_callback(params.get("uri"), params.get("diagnostics", []))

    async def send_request(self, method: str, params: dict | None, timeout=10.0):
        if not self.alive and not (method == "shutdown" and self.process and not self._read_task.done()):
            raise RuntimeError("LSP server offline")
        self._msg_id += 1
        identity = self._msg_id
        frame = _frame({"id": identity, "method": method, "params": params})
        future = asyncio.get_running_loop().create_future()
        self.pending_requests[identity] = future
        writer = self.process.stdin

        async def receive():
            await writer.drain()
            return await future

        try:
            writer.write(frame)
            return await asyncio.wait_for(receive(), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if self.alive:
                with suppress(OSError, RuntimeError):
                    self.send_notification("$/cancelRequest", {"id": identity})
            raise
        finally:
            self.pending_requests.pop(identity, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    def send_notification(self, method: str, params: dict):
        if not self.alive:
            raise RuntimeError("LSP server offline")
        self.process.stdin.write(_frame({"method": method, "params": params}))

    def sync_document(self, uri, language, text):
        digest = hashlib.sha256(text.encode()).digest()
        previous = self._documents.get(uri)
        if previous and previous[1] == digest:
            return
        version = previous[0] + 1 if previous else 1
        document = {"uri": uri, "version": version}
        if previous:
            self.send_notification("textDocument/didChange", {
                "textDocument": document, "contentChanges": [{"text": text}]})
        else:
            if len(self._documents) >= _MAX_DOCUMENTS:
                oldest = next(iter(self._documents))
                self.send_notification("textDocument/didClose", {"textDocument": {"uri": oldest}})
                self._documents.pop(oldest)
            self.send_notification("textDocument/didOpen", {
                "textDocument": {**document, "languageId": language, "text": text}})
        self._documents[uri] = (version, digest)

    def _begin_stop(self):
        if self._stopping is None or (self._stopping.done() and self.process is not None):
            self._stopping = asyncio.create_task(self._stop())
        return self._stopping

    async def stop(self):
        await asyncio.shield(self._begin_stop())

    async def _stop(self):
        process = self.process
        if process is None:
            return
        self._disconnect()
        self._documents.clear()
        if self._initialized and self._read_task and not self._read_task.done() and process.returncode is None:
            with suppress(Exception):
                await self.send_request("shutdown", None, timeout=1)
                process.stdin.write(_frame({"method": "exit"}))
        process.stdin.close()
        if self._read_task:
            self._read_task.cancel()
            await asyncio.gather(self._read_task, return_exceptions=True)

        # A malformed frame may have stopped the parser with a paused pipe.
        # Keep discarding in bounded chunks so the subprocess transport can close.
        async def drain_output():
            with suppress(OSError):
                while await process.stdout.read(65536):
                    pass

        drain = asyncio.create_task(drain_output())
        try:
            try:
                await asyncio.wait_for(process.wait(), 1)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await asyncio.wait_for(process.wait(), 3)
            await asyncio.wait_for(drain, 1)
        finally:
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)
        self.process = None
