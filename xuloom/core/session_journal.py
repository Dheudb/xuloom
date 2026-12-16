"""Bounded main-session journal. The .json file is always the atomic commit point."""
from dataclasses import dataclass, replace
import hashlib
import json
import math
import os
import stat

from xuloom.core.session_lock import SessionConflictError
from xuloom.core.storage import IOPath, atomic_copy, file_hash

FORMAT = "xuloom-journal-v1"
MIN_SNAPSHOT_BYTES = 1024 * 1024
MAX_HEAD_BYTES = 1024 * 1024
SNAPSHOT_INTERVAL = 32


def snapshot_path(path):
    return IOPath(str(path) + ".snapshot")


def _stamp(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
        raise SessionConflictError("Linked or invalid session snapshot")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _same(a, b):
    """Equality against a detached JSON tree, including in-place and numeric type changes."""
    if a is b:
        return True
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if len(a) != len(b):
            return False
        for key, value in a.items():
            if key not in b or not _same(value, b[key]):
                return False
        return True
    if isinstance(a, list):
        if len(a) != len(b):
            return False
        for x, y in zip(a, b):
            if not _same(x, y):
                return False
        return True
    if isinstance(a, float) and a == 0:
        return b == 0 and math.copysign(1, a) == math.copysign(1, b)
    return a == b


def _title(messages):
    for row in messages:
        if (isinstance(row, dict) and row.get("role") == "user" and not row.get("_is_meta")
                and row.get("_origin") not in ("team", "subagent")):
            value = row.get("_display_text")
            if not isinstance(value, str):
                value = row.get("content")
            if isinstance(value, list):
                value = next((b.get("text") for b in value if isinstance(b, dict) and b.get("type") == "text"), "")
            return value[:80].split("\n")[0] if isinstance(value, str) else ""
    return ""


def encode(payload):
    from pydantic_core import to_json
    try:
        return to_json(payload, inf_nan_mode="constants")
    except (TypeError, ValueError, OverflowError):
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def decode(data):
    if len(data) >= MIN_SNAPSHOT_BYTES:
        # Decode UTF-8 directly, avoiding a transcript-sized Unicode temporary.
        try:
            from pydantic_core import from_json
            return from_json(data, cache_strings="keys")
        except (ImportError, TypeError, ValueError, OverflowError):
            pass  # Older cores and legacy encodings use the standard decoder.
    return json.loads(data)


def snapshot_chunks(payload):
    """Keep ordinary JSON readable by existing snapshot readers."""
    yield b'{"messages":['
    messages = payload["messages"]
    for start in range(0, len(messages), 32):
        if start:
            yield b","
        yield memoryview(encode(messages[start:start + 32]))[1:-1]
    yield b'],'
    yield memoryview(encode({"metadata": payload["metadata"], "revision": payload["revision"]}))[1:]


def _copy_tree(value):
    # Decoded JSON has no cycles or mutable scalar values.
    if type(value) is dict:
        return {key: _copy_tree(item) for key, item in value.items()}
    if type(value) is list:
        return [_copy_tree(item) for item in value]
    return value


def _numeric(value):
    if type(value) is dict:
        return any(map(_numeric, value.values()))
    if type(value) is list:
        return any(map(_numeric, value))
    return type(value) in (int, float, bool)


def _checksum(head):
    # Stable across JSON encoders, including different exponent representations.
    return hashlib.sha256(json.dumps(head, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Baseline:
    path: str
    revision: int
    digest: str
    size: int
    messages: list
    entries: list
    stamp: tuple | None = None
    numeric: bytes = b""

    def detached(self):
        return replace(self, messages=_copy_tree(self.messages), entries=_copy_tree(self.entries),
                       numeric=bytes(map(_numeric, self.messages)))

    def flags(self, messages, keep):
        if keep == len(self.messages) == len(messages):
            return self.numeric
        return self.numeric[:keep] + bytes(_numeric(messages[i]) for i in range(keep, len(messages)))

    def freeze(self, messages, convert):
        keep = 0
        for current, prior in zip(messages, self.messages):
            # Built-in container comparison runs in C. Numeric rows also need
            # exact types and signed zeros (True == 1 == 1.0 in Python).
            if self.numeric[keep]:
                if not _same(current, prior):
                    break
            elif current != prior:
                break
            keep += 1
        if keep == len(messages) == len(self.messages):
            return self.messages, keep
        frozen = self.messages[:keep]
        frozen.extend(convert(messages[i]) for i in range(keep, len(messages)))
        return frozen, keep

    def verify(self):
        if self.entries:
            path = snapshot_path(self.path)
            try:
                if _stamp(path) != self.stamp and file_hash(path) != self.digest:
                    raise SessionConflictError("Session snapshot was changed")
            except FileNotFoundError as error:
                raise SessionConflictError("Session snapshot is missing") from error

    def after_commit(self):
        # Dropping the original hard link can change the inode's ctime on Unix.
        try:
            stamp = _stamp(snapshot_path(self.path))
        except OSError:
            return self
        if self.stamp and self.stamp[:-1] == stamp[:-1]:
            return replace(self, stamp=stamp)
        return self

    def prepare(self, payload, keep):
        if keep == 0 or len(self.entries) + 1 >= SNAPSHOT_INTERVAL:
            return None
        messages = payload["messages"]
        entries = [*self.entries, {"revision": payload["revision"], "keep": keep, "append": messages[keep:]}]
        log = {"format": FORMAT, "base_revision": self.revision, "sha256": self.digest, "entries": entries,
               "length": len(messages), "title": _title(messages)}
        head = {**payload, "messages": log}
        # Reserve space for the SHA-256 field before hashing a potentially oversized edit.
        if len(encode(head)) + 100 >= min(MAX_HEAD_BYTES, self.size // 2):
            return None
        head["checksum"] = _checksum(head)
        base = snapshot_path(self.path)
        if not self.entries:
            # Until the head is replaced the complete primary wins, even after a crash.
            if base.exists():
                _stamp(base)
                base.unlink()
            try:
                os.link(IOPath(self.path), base)
            except OSError:
                atomic_copy(base, self.path, self.digest)
        stamp = _stamp(base)
        return head, Baseline(self.path, self.revision, self.digest, self.size, messages, entries, stamp, self.flags(messages, keep))


def _replay(path, head):
    log = head["messages"]
    checksum = head.pop("checksum", None)
    if log.get("format") != FORMAT or checksum != _checksum(head):
        raise ValueError("invalid session journal format or checksum")
    base = snapshot_path(path)
    stamp = _stamp(base)
    data = base.read_bytes()
    if hashlib.sha256(data).hexdigest() != log["sha256"]:
        raise ValueError("invalid session snapshot checksum")
    full = decode(data)
    if isinstance(full, list):
        full = {"messages": full}
    revision = full.get("revision", 0)
    messages = full["messages"]
    entries = log["entries"]
    if (type(revision) is not int or revision < 0 or type(log["base_revision"]) is not int
            or revision != log["base_revision"] or not isinstance(messages, list)
            or not isinstance(entries, list) or not entries or not isinstance(full.get("metadata", {}), dict)):
        raise ValueError("invalid session snapshot")
    for expected, entry in enumerate(entries, revision + 1):
        keep, suffix = entry["keep"], entry["append"]
        if (type(keep) is not int or not 0 <= keep <= len(messages) or not isinstance(suffix, list)
                or type(entry["revision"]) is not int or entry["revision"] != expected):
            raise ValueError("invalid session journal sequence")
        del messages[keep:]
        messages.extend(suffix)
    if (type(head["revision"]) is not int or head["revision"] != revision + len(entries)
            or type(log["length"]) is not int or len(messages) != log["length"]
            or not isinstance(head["metadata"], dict)):
        raise ValueError("invalid session journal head")
    head["messages"] = messages
    return Baseline(str(path), revision, log["sha256"], len(data), messages, entries, stamp)


def read_state(path):
    """Retry a reader racing snapshot rotation. Never accept a partial history."""
    path = IOPath(path)
    data = path.read_bytes()
    retries = 2
    while True:
        try:
            state = decode(data)
            baseline = None
            if isinstance(state, dict) and (isinstance(state.get("messages"), dict) or "checksum" in state):
                baseline = _replay(path, state)
            return state, data, baseline
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            latest = path.read_bytes()
            if latest == data or not retries:
                raise SessionConflictError("Session checkpoint could not be decoded or verified; history was preserved.") from error
            retries -= 1
            data = latest


def read_checkpoint(path):
    return read_state(path)[0]
