"""Session-scoped language servers and bounded, passive diagnostics."""
import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from xuloom.protocols.lsp_client import LSPBridge


class LSPManager:
    def __init__(self, cwd=None):
        self.cwd = cwd
        self.servers: dict[str, LSPBridge] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._starting: set[asyncio.Task] = set()
        self._closed = False
        self.diagnostics_registry: dict[str, list] = {}
        self.language_map = {
            ".py": ("pyright-langserver", ["--stdio"], "python"),
            ".ts": ("typescript-language-server", ["--stdio"], "typescript"),
            ".tsx": ("typescript-language-server", ["--stdio"], "typescriptreact"),
            ".js": ("typescript-language-server", ["--stdio"], "javascript"),
            ".jsx": ("typescript-language-server", ["--stdio"], "javascriptreact"),
        }

    def _diagnostic_callback(self, uri: str, diagnostics: list):
        if not isinstance(uri, str) or not isinstance(diagnostics, list):
            return
        try:
            location = urlsplit(uri)
            if location.scheme != "file" or location.netloc not in {"", "localhost"}:
                return
            path = os.path.abspath(url2pathname(location.path))
        except (ValueError, OSError):
            return
        self.diagnostics_registry.pop(path, None)
        rows = []
        for diagnostic in diagnostics:
            if not isinstance(diagnostic, dict) or diagnostic.get("severity", 1) not in (1, 2):
                continue
            text = diagnostic.get("message")
            span = diagnostic.get("range")
            start = span.get("start") if isinstance(span, dict) else None
            line = start.get("line", 0) if isinstance(start, dict) else 0
            if not isinstance(text, str) or type(line) is not int or line < 0:
                continue
            level = "ERROR" if diagnostic.get("severity", 1) == 1 else "WARNING"
            rows.append(f"  [{level}] Line {line+1}: " + " ".join(text[:1000].splitlines()))
            if len(rows) == 5:
                break
        if rows:
            if len(self.diagnostics_registry) >= 32:
                self.diagnostics_registry.pop(next(iter(self.diagnostics_registry)))
            self.diagnostics_registry[path] = rows

    async def get_or_create_server(self, file_path: str) -> tuple[LSPBridge, str] | None:
        spec = self.language_map.get(Path(file_path).suffix.lower())
        if spec is None or self._closed:
            return None
        command, args, language = spec
        async with self._locks.setdefault(command, asyncio.Lock()):
            if self._closed:
                return None
            bridge = self.servers.get(command)
            if bridge and bridge.alive:
                return bridge, language
            if bridge:
                await bridge.stop()
                if self._closed:
                    return None
            bridge = LSPBridge(command, args, cwd=self.cwd or Path(file_path).absolute().parent)
            bridge.set_diagnostic_callback(self._diagnostic_callback)
            self.servers[command] = bridge
            startup = asyncio.create_task(bridge.start())
            self._starting.add(startup)
            ready = False
            try:
                ready = await startup and not self._closed
                return (bridge, language) if ready else None
            finally:
                self._starting.discard(startup)
                if not ready:
                    await bridge.stop()
                    self.servers.pop(command, None)

    async def close(self):
        self._closed = True
        for startup in tuple(self._starting):
            startup.cancel()
        # Wait for any in-flight startup before releasing the session owner.
        for lock in self._locks.values():
            async with lock:
                pass
        results = await asyncio.gather(*(server.stop() for server in self.servers.values()), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        self.servers.clear()
        self.diagnostics_registry.clear()

    def consume_diagnostics(self) -> str:
        """Publish each changed file once. Empty notifications clear stale diagnostics."""
        if not self.diagnostics_registry:
            return ""
        lines = ["Language server diagnostics:"]
        for path, rows in self.diagnostics_registry.items():
            lines.extend((f"File: {path}", *rows))
        self.diagnostics_registry.clear()
        report = "\n".join(lines)
        return report[:16000] + "\n[Additional diagnostics omitted]" if len(report) > 16000 else report
