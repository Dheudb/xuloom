import asyncio
from pathlib import Path
from typing import Literal
import json
from pydantic import BaseModel, Field
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.result import ToolErrorText

class LspToolInput(BaseModel):
    action: Literal["definition", "references", "hover"] = Field(..., description="Action to perform: 'definition', 'references', or 'hover'")
    absolute_path: str = Field(..., description="Absolute path to the target file.")
    line: int = Field(..., ge=0, strict=True, description="0-indexed line number where the cursor should sit.")
    character: int = Field(..., ge=0, strict=True, description="0-indexed character offset from line start.")

class LspTool(BaseAgenticTool):
    workspace_paths = {"absolute_path": False}
    name = "lsp_tool"
    description = "Semantic bridge to Language Servers for jumping to definitions, finding references, or getting type hover info. Uses 0-indexed positions."
    input_schema = LspToolInput
    is_read_only = True
    risk_level = "low"

    def prompt(self) -> str:
        return """Interact with Language Server Protocol (LSP) servers to get code intelligence features.

Supported operations:
- definition: Find where a symbol is defined
- references: Find all references to a symbol
- hover: Get hover information (documentation, type info) for a symbol

All operations require:
- absolute_path: The file to operate on
- line: The line number (0-indexed)
- character: The character offset (0-indexed)

Note: LSP servers must be configured for the file type. If no server is available, an error will be returned."""

    async def execute(self, action: str, absolute_path: str, line: int, character: int) -> str:
        lsp_manager = self.context.get("lsp_manager")
        if not lsp_manager:
            return ToolErrorText("Error: Language Server Manager is currently offline or unconfigured. Use an available file search tool instead.", error_code="dependency_unavailable", execution_status="not_executed")
            
        path = Path(absolute_path).absolute()
        if not path.is_file():
            return ToolErrorText(f"Error: Target file {path} does not exist on disk.", error_code="file_not_found")
        if action not in ("references", "definition", "hover") or min(line, character) < 0:
            return ToolErrorText("Invalid LSP action or position.", error_code="invalid_arguments",
                                 execution_status="not_executed")

        try:
            server_info = await lsp_manager.get_or_create_server(str(path))
            if not server_info:
                return ToolErrorText(f"Error: No available language server for '{path}'.",
                                     error_code="dependency_unavailable", execution_status="not_executed")
            lsp, language = server_info
            uri = path.as_uri()
            text = await asyncio.to_thread(path.read_text, encoding="utf-8-sig")
            lsp.sync_document(uri, language, text)
            params = {"textDocument": {"uri": uri}, "position": {"line": line, "character": character}}
            if action == "references":
                params["context"] = {"includeDeclaration": True}
            timeout = {"references": 15, "definition": 10, "hover": 5}[action]
            result = await lsp.send_request("textDocument/" + action, params, timeout=timeout)
            if not result:
                return f"No {action} result for line {line}, character {character}."
            dump = json.dumps(result, indent=2, ensure_ascii=False)
            if len(dump) > 100000:
                dump = dump[:100000] + "\n... [LSP result truncated due to size]"
            return dump
        except asyncio.TimeoutError:
            return ToolErrorText("Language server request timed out.", error_code="timeout")
        except Exception as error:
            return ToolErrorText(f"Error communicating with the language server: {error}")
