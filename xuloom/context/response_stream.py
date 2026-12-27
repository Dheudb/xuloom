"""Cross-check streamed Responses events before authorizing any function."""

from xuloom.protocols.stream_watch import StreamInterrupted


class ResponseFragments:
    def __init__(self):
        self.calls = {}
        self.text = {}
        self.refusal = False

    @staticmethod
    def _index(event, field):
        value = event.get(field)
        if value is not None and (type(value) is not int or value < 0):
            raise StreamInterrupted("Invalid Responses stream index.")
        return value

    def track_call(self, event, item):
        kind = event["type"]
        index = self._index(event, "output_index")
        item_id = event.get("item_id") or item.get("id")
        call_id = item.get("call_id")
        if any(value is not None and (not isinstance(value, str) or not value.strip())
               for value in (item_id, call_id)):
            raise StreamInterrupted("Invalid Responses call identity.")
        # Index is authoritative when supplied. Some gateways emit only IDs.
        key = (index, None, None) if index is not None else (None, item_id, call_id if not item_id else None)
        record = self.calls.setdefault(key, {"fragments": []})
        for field, value in (("id", item_id), ("call_id", call_id), ("name", item.get("name") or event.get("name"))):
            if value and record.setdefault(field, value) != value:
                raise StreamInterrupted("Responses changed a function identity.")
        if record.get("complete"):
            raise StreamInterrupted("More data after a completed Responses call.")
        if kind == "response.function_call_arguments.delta":
            if "arguments" in record or not isinstance(event.get("delta"), str):
                raise StreamInterrupted("Invalid Responses argument fragment.")
            record["fragments"].append(event["delta"])
        elif kind == "response.output_item.added":
            if item.get("arguments"):
                if not isinstance(item["arguments"], str):
                    raise StreamInterrupted("Invalid Responses argument prefix.")
                record["fragments"].append(item["arguments"])
        else:
            if kind == "response.output_item.done":
                if not call_id or item.get("status") not in (None, "completed"):
                    raise StreamInterrupted("Invalid Responses tool completion.")
                record["complete"] = True
            args = item.get("arguments", event.get("arguments"))
            if not isinstance(args, str) or record.setdefault("arguments", args) != args:
                raise StreamInterrupted("Responses changed completed arguments.")

    def verify(self, output):
        functions = {i: item for i, item in enumerate(output) if item["type"] == "function_call"}
        if functions and self.refusal:
            raise StreamInterrupted("Refused Responses cannot authorize function calls.")
        for (index, item_id, call_id), record in self.calls.items():
            if index is None:
                matches = [i for i, item in functions.items() if
                           (not item_id or item.get("id") == item_id) and (not call_id or item.get("call_id") == call_id)]
                index = matches[0] if len(matches) == 1 else None
            final = functions.get(index)
            if not final or any(final.get(k) != value for k, value in record.items() if k not in {"fragments", "complete"}):
                raise StreamInterrupted("Responses omitted or changed a streamed function call.")
            if record["fragments"] and not str(final.get("arguments", "")).startswith("".join(record["fragments"])):
                raise StreamInterrupted("Responses changed streamed arguments.")

    def text_tail(self, event):
        """Emit each text block's missing suffix exactly once, including on abrupt EOF."""
        key = (self._index(event, "output_index"), self._index(event, "content_index"))
        chunks = self.text.setdefault(key, [])
        if event["type"].endswith(".delta"):
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise StreamInterrupted("Invalid Responses text fragment.")
            chunks.append(delta)
            return delta
        prefix = "".join(chunks)
        text = event.get("text", event.get("refusal"))
        if not isinstance(text, str) or not text.startswith(prefix):
            raise StreamInterrupted("Responses changed a streamed text block.")
        chunks[:] = [text]
        return text[len(prefix):]
