import os
import base64
from typing import Annotated, Union, List, Dict, Any, Literal
from urllib.parse import urlsplit
from io import BytesIO
from collections import deque
from pydantic import BaseModel, Field, field_validator
from pydantic.json_schema import SkipJsonSchema
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.result import ToolErrorText
from xuloom.context.tool_results import build_tool_result
from xuloom.context.file_state_cache import TEXT_ENCODINGS


def _decode_image(path: str, ext: str, cache, *, stopped=None):
    from PIL import Image

    def version():
        stat = os.stat(path)
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    before = version()
    fmt = "JPEG" if ext in (".jpg", ".jpeg") else ext[1:].upper()
    with Image.open(path) as source, BytesIO() as buffer:
        image: Image.Image = source
        if fmt == "JPEG" and image.mode != "RGB":
            image = source.convert("RGB")
        if max(image.size) > 1500:
            image.thumbnail((1500, 1500), Image.Resampling.LANCZOS)
        image.save(buffer, format=fmt)
        data = buffer.getvalue()
        dimensions = image.size
    snapshot = cache.snapshot(path, stopped=stopped) if cache is not None else None
    if before != version() or (cache is not None and not snapshot):
        raise ValueError("File changed during image read. Read the current version again.")
    return dimensions, len(data), base64.b64encode(data).decode("ascii"), "image/" + fmt.lower(), snapshot


class FileReadToolInput(BaseModel):
    file_path: str = Field(..., description="The absolute path of the file to read.")
    offset: int | SkipJsonSchema[None] = Field(None, description="The line number to start reading from (1-indexed). Negative values count from end.")
    limit: Annotated[int, Field(ge=1)] | SkipJsonSchema[None] = Field(None, description="Number of lines; defaults to 2000. Continue at the returned next line.")
    pages: str | SkipJsonSchema[None] = Field(None, description="PDF page selection; text offset/limit is relative to this selection (e.g. '1-5'). Only used for PDF files.")
    force: bool = Field(False, description="Return original content again even when this range was previously read.")
    pdf_mode: Literal["auto", "text", "image"] = Field("auto", description="PDF: auto uses compatible native document transport or extracted text; image renders selected pages for figures/scans.")
    char_offset: Annotated[int, Field(ge=0)] | SkipJsonSchema[None] = Field(None, description="Zero-based character offset for paging long text lines or archived tool output. Do not combine with line offset/limit.")
    char_limit: int = Field(3000, ge=1, le=4000, description="Maximum characters for a char_offset page.")
    encoding: Literal['utf-8', 'utf-8-sig', 'ascii', 'gbk', 'cp936', 'gb18030', 'cp1252', 'latin-1'] = Field(
        'utf-8', description="Explicit text codec; defaults to UTF-8. Reading never transcodes the file.")

    @field_validator("offset", "pages", "limit", "char_offset", mode="before")
    @classmethod
    def omitted_only(cls, value):
        # Omitted options default to None internally. The wire protocol has
        # never accepted explicit JSON null for these fields.
        if value is None:
            raise ValueError("Omit unused pagination fields instead of passing null.")
        return value

    @field_validator("char_limit", mode="before")
    @classmethod
    def bounded_char_page(cls, value):
        return min(value, 4000) if type(value) is int else value

class FileReadTool(BaseAgenticTool):
    workspace_paths = {"file_path": False}
    name = "file_read_tool"
    description = "Read an authorized local file. Access remains subject to tool permissions and the current system execution isolation policy."
    input_schema = FileReadToolInput
    is_read_only = True
    risk_level = "low"

    def prepare_input(self, values):
        if isinstance(values.get("file_path"), str) and values["file_path"].startswith(("http://", "https://")):
            from xuloom.protocols.dsml import ToolProtocolError
            raise ToolProtocolError('This is a webpage URL, not a local file. Use web_fetch_tool with {"url": "the URL"}; no file was read and no network request was made.')
        return super().prepare_input(values)

    def prompt(self) -> str:
        return """Read authorized files; use command_tool to list directories.
Text defaults to 2000 lines; negative offsets count from the end. Follow the next-line cursor, or use char_offset for long lines. force=true re-delivers evidence after compaction.
PDF pages selects pages (2, 2-5, 2-); text offset/limit counts lines within that selection. Keep pages unchanged when following its cursor. pdf_mode=image renders at most 10 selected pages for figures/scans and requires image input. Extracted text is not proof that figures were read. Missing text and truncation are explicit.
Images are delivered visually. Notebook JSON is read as text; discover notebook tools for cell operations."""

    async def _scan_page(self, scan, *args, media=None):
        # Threads only scan authorized input. Cache updates, observations and
        # delivery stay on the engine loop, including when a read is cancelled.
        if self.context.get("confined_sync_worker"):
            return scan(*args)
        from xuloom.tools.function import _run_sync
        import threading
        executor = None
        if media:
            from xuloom.features.media_workers import image_workers, pdf_worker
            executor = pdf_worker if media == "pdf" else image_workers
        stopped = threading.Event()
        try:
            return await _run_sync(self.context, lambda: scan(*args, stopped=stopped), {}, executor=executor)
        finally:
            stopped.set()

    def _cache(self):
        return self.context.get("file_state_cache")

    def _artifact_tracker(self):
        return self.context.get("artifact_tracker")

    def _inputs(self):
        from xuloom.core.model_inputs import configured_inputs
        model = self.context.get("request_model", self.context.get("primary_model", ""))
        contract = self.context.get("model_input_contract")
        return (self.context["model_input_modalities"] if "model_input_modalities" in self.context
                else contract(model) if callable(contract) else configured_inputs(
                    self.context.get("model_provider", ""), model, self.context.get("api_base_url", "")))

    def _is_native_anthropic(self) -> bool:
        base = urlsplit(self.context.get("api_base_url") or "https://api.anthropic.com")
        return (self.context.get("model_provider") == "anthropic" and base.scheme == "https"
                and base.netloc.lower() == "api.anthropic.com" and "document" in (self._inputs() or []))

    def _pdf(self, path, pages, offset, limit, mode, native=False, image_inputs=None, *, stopped=None):
        def check_cancelled():
            if stopped is not None and stopped.is_set():
                raise InterruptedError("PDF read cancelled")

        check_cancelled()
        try:
            import pymupdf
        except ImportError:
            raise ValueError('PDF reading needs the optional PDF support: pip install "xuloom[pdf]" '
                             "(PyMuPDF, AGPL-3.0 licensed)") from None
        if mode not in {"auto", "text", "image"}:
            raise ValueError("pdf_mode must be auto, text or image")
        with pymupdf.open(path) as doc:
            total = len(doc)
            if pages:
                import re
                match = re.fullmatch(r"([1-9][0-9]*)(?:-([1-9][0-9]*)?)?", pages.strip())
                if not match: raise ValueError("Use a page number, closed range or open range, e.g. 2, 2-5, 2-")
                start = int(match[1])
                end = int(match[2]) if match[2] else total if "-" in pages else start
            else:
                start, end = 1, total
            if not 1 <= start <= end <= total:
                raise ValueError(f"PDF page range must be within 1..{total}")
            heading = f"PDF: {path}\nPages: {start} to {end} of {total}\n"
            if mode == "image":
                if offset is not None or limit is not None:
                    raise ValueError("Image delivery uses pages, not text offset/limit")
                from xuloom.core.model_inputs import validate_media
                validate_media([{"type":"image"}], image_inputs)
                if end-start+1 > 10: raise ValueError("Render at most 10 pages per image request")
                result = [{"type":"text", "text":heading + "Rendered pages; no OCR or scientific verification performed."}]
                for number in range(start-1,end):
                    check_cancelled()
                    page = doc[number]
                    scale = min(2, 1500 / max(page.rect.width, page.rect.height))
                    png = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).tobytes("png")
                    result.extend([{"type":"text", "text":f"Page {number+1}"},
                        {"type":"image", "source":{"type":"base64", "media_type":"image/png", "data":base64.b64encode(png).decode()}}])
                return result
            if mode == "auto" and native:
                with pymupdf.open() as selected:
                    selected.insert_pdf(doc, from_page=start-1, to_page=end-1)
                    data = base64.b64encode(selected.tobytes()).decode()
                return [{"type":"text", "text":heading}, {"type":"document", "source":{"type":"base64", "media_type":"application/pdf", "data":data}}]
            output = heading + "Text extraction only; figures/layout are not delivered. Use pdf_mode=image for selected pages.\n"
            if offset == 0 or limit is not None and limit < 1:
                raise ValueError("Text offset is 1-based (or negative from end); limit must be positive")

            def lines():
                for number in range(start-1,end):
                    check_cancelled()
                    yield f"--- Page {number+1} ---"
                    text = doc[number].get_text("text")
                    yield from (text.splitlines() if text.strip() else [
                        "[No extractable text: this page has not been read. Use pdf_mode=image with a vision-capable model.]"])

            numbered = enumerate(lines(), 1)
            first = offset if offset is not None else 1
            if first < 0:
                tail = deque(numbered, maxlen=-first)
                first = tail[0][0] if tail else 1
                numbered = iter(tail)
            maximum = limit if limit is not None else 2000
            selected = []
            size = len(output)
            next_offset = None
            for number, line in numbered:
                if number < first:
                    continue
                segment = f"{number}: {line}\n"
                if len(selected) >= maximum or size + len(segment) > 120000:
                    if not selected:
                        raise ValueError("Extracted line exceeds inline limit; use a smaller pages selection or pdf_mode=image")
                    next_offset = number
                    break
                selected.append(segment)
                size += len(segment)
            last = first + len(selected) - 1
            scope = f"Lines: {first} to {last} of extracted PDF text\n" if selected else "No text lines at this offset.\n"
            cursor = f"[More PDF text: next offset={next_offset}]" if next_offset else "[End of PDF text]"
            return output + scope + "".join(selected) + cursor

    async def execute(self, file_path: str, offset: int | None = None, limit: int | None = None, pages: str | None = None, char_offset: int | None = None, char_limit: int = 3000, force: bool = False, pdf_mode: str = "auto", encoding: str = 'utf-8', **kwargs) -> Union[str, List[Dict[str, Any]], Dict[str, Any]]:
        abs_path = os.path.abspath(file_path)
        cache = self._cache()
        tracker = self._artifact_tracker()
        agent_id = self.context.get("agent_id")
        session_id = self.context.get("session_id")

        if not os.path.exists(abs_path):
            return ToolErrorText(f"Error: File at '{abs_path}' does not exist.", error_code="file_not_found")

        if not os.path.isfile(abs_path):
            return ToolErrorText(f"Error: '{abs_path}' is a directory, not a file.", error_code="invalid_arguments", execution_status="not_executed")

        ext = os.path.splitext(abs_path)[1].lower()

        # 1. Image parsing (Multimodal vision)
        if ext in ['.png', '.jpg', '.jpeg', '.webp', '.gif']:
            from xuloom.core.model_inputs import configured_inputs, validate_media, UnsupportedInput
            try:
                model = self.context.get("request_model", self.context.get("primary_model", ""))
                contract = self.context.get("model_input_contract")
                inputs = self.context["model_input_modalities"] if "model_input_modalities" in self.context else contract(model) if callable(contract) else configured_inputs(self.context.get("model_provider", ""), model, self.context.get("api_base_url", ""))
                validate_media([{"type": "image"}], inputs)
            except UnsupportedInput as error:
                return ToolErrorText("Error: " + str(error), error_code="unsupported_input")
            try:
                (width, height), size, b64_data, media_type, snapshot = await self._scan_page(
                    _decode_image, abs_path, ext, cache, media="image")
                if cache is not None:
                    cache.record_read(abs_path, kind="image", chars=size, _snapshot=snapshot)
                self.context.setdefault("read_file_state", {})[abs_path] = True
                if tracker is not None:
                    tracker.record_prefetch(
                        path=abs_path, kind="image", source="file_read_tool",
                        start_line=None, end_line=None,
                        chars=size, agent_id=agent_id, session_id=session_id,
                    )
                    tracker.record_attachment(
                        path=abs_path, kind="image", source="file_read_tool",
                        agent_id=agent_id, session_id=session_id,
                        metadata={"bytes": size, "media_type": media_type},
                    )

                return [
                    {"type": "text", "text": f"Successfully read image '{abs_path}'. Size: {width}x{height}"},
                    {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64_data}}
                ]
            except Exception as e:
                return ToolErrorText(f"Error: Cannot open image. {str(e)}")

        # PDF output is always re-delivered: text extraction and page images are
        # different evidence, and an earlier delivery may have been compacted.
        if ext == '.pdf':
            try:
                if char_offset is not None: raise ValueError("Use pages for PDF input")
                # Resolve model capabilities on the engine loop. The worker
                # only reads the authorized file and returns detached bytes/text.
                native = pdf_mode == "auto" and offset is None and limit is None and self._is_native_anthropic()
                image_inputs = self._inputs() if pdf_mode == "image" else None
                result = await self._scan_page(self._pdf, abs_path, pages, offset, limit, pdf_mode,
                                               native, image_inputs, media="pdf")
                if tracker is not None:
                    # This records delivery, not a claim of full-document reading.
                    heading = result[0]["text"] if isinstance(result, list) else result.split("\n", 2)[0:2]
                    tracker.record_attachment(path=abs_path, kind="pdf", source="file_read_tool",
                        agent_id=agent_id, session_id=session_id,
                        metadata={"requested_pages": pages, "offset": offset, "limit": limit,
                            "delivery_mode": "native" if isinstance(result, list) and any(b["type"]=="document" for b in result) else "image" if isinstance(result, list) else "text",
                            "page_heading": heading, "full_document_read_confirmed": False})
                return result
            except Exception as error:
                return build_tool_result(ok=False, is_error=True, content=f"Error loading PDF: {error}",
                    metadata={"path": abs_path, "kind": "pdf", "operation": "read", "code": "pdf_read_error"})

        # 3. Text fallback
        try:
            if encoding not in TEXT_ENCODINGS:
                return build_tool_result(ok=False, is_error=True, content="Unsupported text encoding; no read was recorded.",
                    metadata={"code": "invalid_text_encoding", "supported_encodings": list(TEXT_ENCODINGS)})
            if char_offset is not None:
                char_limit = FileReadToolInput.bounded_char_page(char_limit)
                if char_offset < 0 or not 1 <= char_limit <= 4000 or offset is not None or limit is not None:
                    return build_tool_result(ok=False, is_error=True, content="Use char_offset >= 0 and char_limit from 1 to 4000 without line offset/limit.")
                from xuloom.context.file_state_cache import FileStateCache
                snapshot, text, more = await self._scan_page((cache or FileStateCache()).char_page, abs_path, char_offset, char_limit, encoding)
                if cache is not None:
                    entry = cache.record_read(abs_path, kind="text", chars=len(text), _snapshot=snapshot, encoding=encoding)
                    # A partial character page must not suppress a full line read.
                    entry["ranges"].pop(cache._range_key(encoding=encoding), None)
                    entry["ranges"][f"chars:{char_offset}:{char_offset+len(text)}@{encoding}"] = {"chars": len(text)}
                self.context.setdefault("read_file_state", {})[abs_path] = True
                return build_tool_result(ok=True, content=text, metadata={"path": abs_path, "char_offset": char_offset,
                    "chars_returned": len(text), "next_char_offset": char_offset + len(text) if more else None,
                    "truncated": more, "eof": not more, "encoding": encoding})
            if offset == 0 or limit is not None and limit < 1:
                return ToolErrorText("Error: offset is 1-based (or negative from end); limit must be positive.", error_code="invalid_arguments", execution_status="not_executed")
            maximum = limit if limit is not None else 2000
            start_line = offset if offset is not None else 1
            from xuloom.context.file_state_cache import FileStateCache
            snapshot,_start,content_slice,more=await self._scan_page((cache or FileStateCache()).text_page, abs_path, start_line, maximum, encoding)
            _end=_start+len(content_slice)-1
            entry=cache.get_entry(abs_path) if cache else None
            if not force and entry and entry.get('sha256')==snapshot['sha256'] and cache._range_key(_start,_end,encoding) in entry.get('ranges',{}):
                cursor = f" More content: next offset={_end+1}." if more else " End of file."
                return (f"File '{abs_path}' is unchanged for this range. Skipping duplicate inline content; "
                        f"use force=true to read the original evidence again.{cursor}")
            output = f"File: {abs_path}\nLines: {_start} to {_end}\n" if content_slice else f"File: {abs_path}\nFile is empty.\n"
            if encoding != 'utf-8':
                output = f"Encoding: {encoding} (explicit; original bytes unchanged)\n" + output
            output += "\n".join(f"{_start+i}: {line.rstrip(chr(10))}" for i,line in enumerate(content_slice))
            output += f"\n[More content: next offset={_end+1}]" if more else "\n[End of file]"

            if cache is not None:
                cache.record_read(abs_path, kind="text", start_line=_start, end_line=_end, chars=len(output),_snapshot=snapshot,encoding=encoding)
            self.context.setdefault("read_file_state", {})[abs_path] = True
            if tracker is not None:
                tracker.record_prefetch(
                    path=abs_path, kind="text", source="file_read_tool",
                    start_line=_start, end_line=_end,
                    chars=len(output), agent_id=agent_id, session_id=session_id,
                )

            return output

        except UnicodeDecodeError as error:
            return build_tool_result(ok=False, is_error=True,
                content=(f"File is not valid {encoding}; this alone does not establish that it is binary. "
                         "Choose an explicit supported text encoding after inspecting its source; no read/version receipt was recorded."),
                metadata={"path": abs_path, "code": "text_decode_error", "encoding": encoding,
                          "reason": error.reason, "supported_encodings": list(TEXT_ENCODINGS)})
        except Exception as e:
            return ToolErrorText(f"Error reading file: {str(e)}")
