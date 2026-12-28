"""Cross-check streamed Responses events before authorizing any function."""

from xuloom.protocols.stream_watch import StreamInterrupted


def checked_text(value):
    if not isinstance(value, str):
        raise StreamInterrupted("Invalid Responses text fragment.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise StreamInterrupted("Responses text is not valid UTF-8.") from None
    return value


class _TextMessage:
    def __init__(self):
        self.index = None
        self.identity = None
        self.blocks = {}
        self.done = False


class ResponseFragments:
    def __init__(self):
        self.calls = {}
        self._by_index = {}
        self._by_id = {}
        self._current = None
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

    def _message(self, event):
        # Gateways can omit the ID or index on any delta, then supply both on
        # the receipt. Resolve aliases before appending to a message's blocks.
        index = self._index(event, "output_index")
        identity = event.get("item_id") or event.get("item", {}).get("id")
        if identity is not None and (not isinstance(identity, str) or not identity.strip()):
            raise StreamInterrupted("Invalid Responses message identity.")
        by_index = self._by_index.get(index)
        by_id = self._by_id.get(identity)
        if by_index and by_id and by_index is not by_id:
            raise StreamInterrupted("Responses changed a message identity.")
        message = by_index or by_id
        if message is None:
            current = self._current
            if (current and current.done and index is None and identity is None
                    and event["type"] == "response.output_item.done"):
                # With no identifiers or intervening deltas a repeated receipt
                # cannot be distinguished from a retransmission.
                parts = event["item"].get("content")
                if isinstance(parts, list) and len(parts) == len(current.blocks) and all(
                        isinstance(part, dict) and current.blocks.get(i) == [part.get("text", part.get("refusal"))]
                        for i, part in enumerate(parts)):
                    return current
            if (current and not current.done
                    and (index is None or current.index in (None, index))
                    and (identity is None or current.identity in (None, identity))):
                message = current
            else:
                message = _TextMessage()
        if index is not None:
            if message.index not in (None, index):
                raise StreamInterrupted("Responses changed a message index.")
            message.index = index
            self._by_index[index] = message
        if identity is not None:
            if message.identity not in (None, identity):
                raise StreamInterrupted("Responses changed a message identity.")
            message.identity = identity
            self._by_id[identity] = message
        self._current = message
        return message

    def text_tail(self, event):
        """Reconcile deltas, block receipts and message receipts before the final response."""
        kind = event["type"]
        if kind in ("response.output_text.delta", "response.output_text.done",
                    "response.refusal.delta", "response.refusal.done"):
            refused = kind.startswith("response.refusal.")
            delta = kind.endswith(".delta")
            value = event.get("delta" if delta else "refusal" if refused else "text")
            return self._append(self._message(event), self._index(event, "content_index"), value, refused, delta)
        if kind in ("response.content_part.added", "response.content_part.done"):
            part = event.get("part")
            if not isinstance(part, dict):
                raise StreamInterrupted("Invalid Responses content part.")
            message = self._message(event)
            if kind.endswith(".added"):
                self.refusal |= part.get("type") == "refusal"
                return ""
            return self._part(message, self._index(event, "content_index"), part)
        if kind in ("response.output_item.added", "response.output_item.done") and event.get("item", {}).get("type") == "message":
            message = self._message(event)
            if kind.endswith(".added"):
                return ""
            item = event["item"]
            parts = item.get("content")
            if item.get("role") != "assistant" or not isinstance(parts, list):
                raise StreamInterrupted("Invalid Responses message receipt.")
            tail = "".join(self._part(message, index, part) for index, part in enumerate(parts))
            message.done = True
            return tail
        return ""

    def _part(self, message, index, part):
        if not isinstance(part, dict) or part.get("type") not in ("refusal", "output_text"):
            raise StreamInterrupted("Invalid Responses message block.")
        refused = part["type"] == "refusal"
        return self._append(message, index, part.get("refusal" if refused else "text"), refused, False)

    def _append(self, message, index, value, refused, delta):
        checked_text(value)
        self.refusal |= refused
        chunks = message.blocks.setdefault(index if index is not None else 0, [])
        if delta:
            if message.done:
                raise StreamInterrupted("More data after a completed Responses message.")
            chunks.append(value)
            return value
        prefix = "".join(chunks)
        if not value.startswith(prefix) or (message.done and prefix != value):
            raise StreamInterrupted("Responses changed a streamed text block.")
        chunks[:] = [value]
        return value[len(prefix):]
