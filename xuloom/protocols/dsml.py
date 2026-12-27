"""Decode leaked DeepSeek tool envelopes from assistant completion text."""
import json
import math
import re
import uuid

MARKERS = ("<｜DSML｜", "<|DSML|")
STARTS = tuple(marker + "tool_calls" for marker in MARKERS)


class ToolProtocolError(ValueError):
    """A rejected, unexecuted completion; safe to ask the model to repair."""

    def __init__(self, detail, *, code="invalid_tool_call", raw_text="", visible_text="", tool_name=""):
        super().__init__(detail)
        self.code = code
        self.raw_text = raw_text
        self.visible_text = visible_text
        self.tool_name = tool_name
        self.usage = None


def _finite_float(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("JSON number out of range")
    return value


def _printable(value):
    # Lone UTF-16 surrogates cannot cross JSON-lines RPC or the UTF-8 journal.
    return value.encode("utf-8", errors="backslashreplace").decode("utf-8") if isinstance(value, str) else value


def validate_arguments(value, raw=None):
    # Bound container depth before recursive copies in hooks and checkpointing.
    # The common shallow ASCII case needs no additional object traversal.
    if isinstance(raw, str):
        if not raw.isascii():
            raw.encode("utf-8")
        if "\\u" not in raw and (len(raw) < 512 or raw.count("[") + raw.count("{") <= 256):
            return
    stack = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if isinstance(current, str):
            current.encode("utf-8")
        elif isinstance(current, (list, dict)):
            if depth >= 256:
                raise ValueError("Tool arguments exceed 256 nested containers")
            if isinstance(current, dict):
                for key in current:
                    if not isinstance(key, str):
                        raise ValueError("Tool argument names must be strings")
                    key.encode("utf-8")
                current = current.values()
            for item in current:
                if isinstance(item, (list, dict)):
                    stack.append((item, depth + 1))
                elif isinstance(item, str):
                    item.encode("utf-8")
                elif not (item is None or isinstance(item, int) or isinstance(item, float) and math.isfinite(item)):
                    raise ValueError("Tool arguments must be JSON values")


def _decode_value(raw):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key: " + key)
            result[key] = value
        return result
    result = json.loads(raw, parse_constant=invalid_json_constant, parse_float=_finite_float,
                        object_pairs_hook=unique_object)
    validate_arguments(result, raw)
    return result


def parse_tool_arguments(raw):
    """Never replace corrupt, duplicate-key or non-object arguments with {}."""
    try:
        result = _decode_value(raw)
        if not isinstance(result, dict):
            raise ValueError("arguments must be a JSON object")
        return result
    except (ValueError, TypeError, RecursionError) as exc:
        raise ToolProtocolError("Tool arguments must be one valid JSON object with unique keys: " + _printable(str(exc)),
                                code="invalid_json_arguments", raw_text=_printable(raw)) from None


def invalid_json_constant(value):
    raise ValueError("Invalid JSON constant")


class _MarkerScan:
    """Recognize a standalone envelope outside Markdown examples."""

    def __init__(self):
        self.fence = ""
        self.inline = 0
        self.tail = ""
        self.offset = 0

    def find(self, text):
        lines = (self.tail + text).split("\n")
        for index, line in enumerate(lines):
            body = line.lstrip(" ")
            indent = len(line) - len(body)
            if not self.fence and not self.inline and indent <= 3 and body.startswith(STARTS):
                return self.offset + indent
            if index == len(lines) - 1:
                self.tail = line
                break
            self.offset += len(line) + 1
            if self.fence:
                if indent <= 3 and body.startswith(self.fence) and not body.lstrip(self.fence[0]).strip():
                    self.fence = ""
                continue
            opening = re.match(r"`{3,}|~{3,}", body) if indent <= 3 else None
            if opening:
                self.fence = opening[0]
                self.inline = 0
                continue
            if "`" in line:
                for run in re.finditer(r"\\.|`+", line):
                    if run[0][0] == "`":
                        size = len(run[0])
                        self.inline = 0 if self.inline == size else self.inline or size
        return None


def marker_position(text):
    if any(marker in text for marker in STARTS):
        return _MarkerScan().find(text)
    return None


class ToolTextFilter:
    """Only a possible split marker needs to be rescanned with the next chunk."""

    def __init__(self):
        self._chunks = []
        self._pending = ""
        self._holding = False
        self._scanner = _MarkerScan()
        self._scanned = 0
        self.emitted = 0

    @property
    def text(self):
        return "".join(self._chunks)

    def feed(self, delta):
        self._chunks.append(delta)
        if self._holding:
            return ""
        fresh = self._pending + delta
        end = len(fresh)
        if any(marker in fresh for marker in STARTS):
            # Repeated examples should not repeatedly rescan the whole reply.
            position = self._scanner.find("".join(self._chunks[self._scanned:]))
            self._scanned = len(self._chunks)
            if position is not None:
                self._holding = True
                end = position - self.emitted
        if not self._holding and "<" in fresh:
            for marker in STARTS:
                for size in range(1, len(marker)):
                    if fresh.endswith(marker[:size]):
                        end = min(end, len(fresh) - size)
        self._pending = fresh[end:] if not self._holding else ""
        self.emitted += end
        return fresh[:end]

    def finish(self, visible):
        value = visible[self.emitted:]
        self.emitted = len(visible)
        return value


def decode_tool_text(text, tools_schema, *, compatibility_schema=None):
    position = marker_position(text)
    if position is None:
        return text, []
    prefix, envelope = text[:position], text[position:]
    def reject(detail, code="invalid_dsml", tool_name=""):
        raise ToolProtocolError(detail, code=code, raw_text=text, visible_text=prefix, tool_name=tool_name)
    token = "｜DSML｜" if envelope.startswith(MARKERS[0]) else "|DSML|"
    close = f"</{token}tool_calls>"
    if close in envelope and envelope.split(close, 1)[1].strip() not in {"", "<｜end▁of▁sentence｜>"}:
        return text, []
    pattern = rf"<{re.escape(token)}tool_calls>\s*(.*?)\s*{re.escape(close)}(?:\s*<｜end▁of▁sentence｜>)?\s*"
    outer = re.fullmatch(pattern, envelope, flags=re.S)
    if not outer:
        reject("Incomplete DSML tool_calls envelope. Close every invoke/parameter and the tool_calls envelope.")
    declared = {}
    for tool in tools_schema:
        definition = tool.get("function", tool)
        name = definition["name"]
        if name in declared:
            reject("Ambiguous DSML tool name: " + name, "unavailable_tool", name)
        declared[name] = definition.get("parameters", definition.get("input_schema", {}))
    invoke = re.compile(rf'<{re.escape(token)}invoke\s+name="([^"<>]+)">\s*(.*?)\s*</{re.escape(token)}invoke>', re.S)
    parameter = re.compile(rf'<{re.escape(token)}parameter\s+name="([^"<>]+)"\s+string="(true|false)">(.*?)</{re.escape(token)}parameter>', re.S)
    body, cursor, calls = outer.group(1), 0, []
    for match in invoke.finditer(body):
        if body[cursor:match.start()].strip():
            reject("Unexpected text between DSML invoke blocks.")
        name, parameters = match.group(1), match.group(2)
        if name not in declared and compatibility_schema is not None:
            schema = compatibility_schema(name, declared)
            if schema is not None:
                declared[name] = schema
        if name not in declared:
            reject("Tool is unavailable: " + name + ". Use a tool declared in the current tools schema.", "unavailable_tool", name)
        args, offset = {}, 0
        items = list(parameter.finditer(parameters))
        properties = declared[name].get("properties", {})
        # Some compatible gateways wrap the full native argument object in one
        # DSML parameter. Only unwrap this unambiguous variant; never merge it
        # with sibling parameters or bypass the real tool's input validation.
        if len(items) == 1 and items[0].group(1) == "arguments" and "arguments" not in properties:
            item = items[0]
            if parameters[:item.start()].strip() or parameters[item.end():].strip() or item.group(2) != "false":
                reject("Invalid wrapped arguments parameter in " + name, tool_name=name)
            try:
                args = parse_tool_arguments(item.group(3))
            except ToolProtocolError as exc:
                reject(str(exc), tool_name=name)
            unknown = args.keys() - properties.keys()
            if unknown:
                reject("Unknown wrapped parameters in " + name + ": " + ", ".join(sorted(unknown)), tool_name=name)
            offset = len(parameters)
            items = []
        for item in items:
            key, string, value = item.groups()
            if parameters[offset:item.start()].strip():
                reject("Malformed parameter markup before " + key + " in " + name, tool_name=name)
            if key in args:
                reject("Duplicate parameter " + key + " in " + name, tool_name=name)
            if key not in declared[name].get("properties", {}):
                reject("Unknown parameter " + key + " in " + name + ". Allowed parameters: " +
                       ", ".join(declared[name].get("properties", {})), "unknown_parameter", name)
            try:
                args[key] = value if string == "true" else _decode_value(value)
            except (ValueError, TypeError, RecursionError):
                reject("Parameter " + key + " in " + name + " is not valid JSON. Use string=true only for strings.", tool_name=name)
            offset = item.end()
        if parameters[offset:].strip():
            reject("Malformed or unclosed parameter markup in " + name, tool_name=name)
        missing = set(declared[name].get("required", [])) - args.keys()
        if missing:
            reject("Missing required parameters in " + name + ": " + ", ".join(sorted(missing)), tool_name=name)
        calls.append({"id": "call_dsml_" + uuid.uuid4().hex, "name": name, "arguments": json.dumps(args, ensure_ascii=False)})
        cursor = match.end()
    if not calls or body[cursor:].strip() or len(calls) > 100:
        reject("Invalid DSML call list; supply between 1 and 100 complete invoke blocks.")
    return prefix, calls
