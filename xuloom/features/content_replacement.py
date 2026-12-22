import logging
import copy
import os
import time
import hashlib
from typing import Optional
from xuloom.core.storage import IOPath, artifact_directory


TOOL_RESULT_BUDGET_CHARS = 200_000
PREVIEW_CHARS = 2000


class ContentReplacementManager:
    def __init__(self, base_dir: Optional[str] = None, session_id: Optional[str] = None):
        self.base_dir = base_dir if base_dir is not None else str(artifact_directory())
        self.session_id = session_id
        self._exchange_cache: dict[tuple[int, int], tuple] = {}
        self._verified: dict[str, tuple] = {}
        self.registry: dict[str, dict] = {}
        self.cleanup_history: list[dict] = []
        self.seen_ids: set[str] = set()
        self.replacements: dict[str, str] = {}

    def set_session(self, session_id: str):
        if self.session_id != session_id:
            self.session_id = session_id
            self.load_state({})

    def get_session_dir(self) -> str:
        if self.session_id:
            return os.path.abspath(os.path.join(self.base_dir, self.session_id))
        return os.path.abspath(self.base_dir)

    def register_spill(
        self,
        *,
        file_path: str,
        tool_name: str = "",
        tool_use_id: str = "",
        original_content_chars: int = 0,
        metadata: Optional[dict] = None,
    ) -> dict:
        abs_path = os.path.abspath(file_path)
        entry = {
            "path": abs_path,
            "tool_name": tool_name,
            "tool_use_id": tool_use_id,
            "original_content_chars": int(original_content_chars or 0),
            "metadata": copy.deepcopy(metadata or {}),
            "timestamp": time.time(),
            "exists": os.path.exists(abs_path),
        }
        self.registry[abs_path] = entry
        return entry

    def cleanup_orphans(self) -> list[dict]:
        session_dir = self.get_session_dir()
        if not os.path.isdir(session_dir):
            return []

        known_paths = set(self.registry.keys())
        removed = []
        for file_name in os.listdir(session_dir):
            file_path = os.path.abspath(os.path.join(session_dir, file_name))
            if not os.path.isfile(file_path):
                continue
            if file_path in known_paths:
                continue
            try:
                size = os.path.getsize(file_path)
            except Exception:
                size = 0
            try:
                os.remove(file_path)
                removed.append({
                    "path": file_path,
                    "size": size,
                    "timestamp": time.time(),
                })
            except Exception:
                continue

        if removed:
            self.cleanup_history = (removed + self.cleanup_history)[:20]
        return removed

    def mark_existing_entries(self):
        for path, entry in list(self.registry.items()):
            entry["exists"] = os.path.exists(path)

    def export_state(self) -> dict:
        # Persistence runs at every tool barrier. Existence is a display hint;
        # refresh on load/summary and verify again before projecting any output.
        return {
            "session_id": self.session_id,
            "registry": copy.deepcopy(self.registry),
            "cleanup_history": copy.deepcopy(self.cleanup_history),
            "seen_ids": list(self.seen_ids),
            "replacements": copy.deepcopy(self.replacements),
        }

    def load_state(self, payload):
        payload = payload or {}
        self._exchange_cache = {}
        self._verified = {}
        if self.session_id is None:
            self.session_id = payload.get("session_id")
        elif payload.get("session_id", self.session_id) != self.session_id:
            payload = {}
        self.registry = dict(payload.get("registry", {}) or {})
        self.cleanup_history = list(payload.get("cleanup_history", []) or [])[:20]
        self.seen_ids = set(payload.get("seen_ids", []) or [])
        self.replacements = dict(payload.get("replacements", {}) or {})
        self.mark_existing_entries()

    def verified_archive(self, path, digest, original, *, persist, tool_name, tool_use_id, size, format):
        """Verify a content-addressed file before referencing it from the request."""
        from xuloom.core.session_journal import _stamp
        from xuloom.core.storage import atomic_text, file_hash
        key = str(path)
        try:
            try:
                stamp = _stamp(path)
            except FileNotFoundError:
                if not persist:
                    return False
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_text(path, original(), create_only=True)
                stamp = _stamp(path)
            if os.name == "nt":
                # Windows ctime is creation time. Restoring mtime after a
                # same-size edit defeats stat-only checks, so compare bytes.
                with path.open("rb") as stream:
                    checksum = hashlib.sha256()
                    for chunk in iter(lambda: stream.read(65536), b""):
                        checksum.update(chunk)
                if checksum.hexdigest() != digest or stamp != _stamp(path):
                    raise ValueError("Archive failed content verification")
            elif self._verified.get(key) != (digest, stamp):
                if file_hash(path) != digest or stamp != _stamp(path):
                    raise ValueError("Archive changed or failed content verification")
                self._verified[key] = (digest, stamp)
            entry = self.registry.get(key)
            if persist and (not entry or (entry.get("metadata") or {}).get("sha256") != digest):
                self.register_spill(file_path=key, tool_name=tool_name, tool_use_id=tool_use_id,
                                    original_content_chars=size, metadata={"format": format, "sha256": digest})
            return True
        except (OSError, ValueError) as error:
            self._verified.pop(key, None)
            logging.getLogger("xuloom.context").warning("Keeping tool output inline: %s", type(error).__name__)
            return False

    def _preview(self, tid, text, digest, *, persist=False):
        # Derive both path and preview from the actual result. An old checkpoint's
        # unscoped ID or a path from another session cannot substitute its text.
        prefix = hashlib.sha256(tid.encode()).hexdigest()[:16]
        path = IOPath(self.get_session_dir()) / f"tool-result-{prefix}-{digest}.txt"
        note = (
            f"<persisted-output>\n"
            f"Output too large ({len(text):,} chars). Full output saved to: {path}\n\n"
            f"Preview (first {PREVIEW_CHARS} chars):\n"
            f"{text[:PREVIEW_CHARS]}\n...\n</persisted-output>"
        )
        if len(note) < len(text) and self.verified_archive(path, digest, lambda: text, persist=persist,
                tool_name="", tool_use_id=tid, size=len(text), format="tool_preview_text"):
            return note
        return None

    def apply_previews(self, messages):
        for message in messages:
            if message.get("role") != "user" or not isinstance(message.get("content"), list):
                continue
            for block in message["content"]:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                text = block.get("content")
                if isinstance(text, str) and len(text) > PREVIEW_CHARS and isinstance(block.get("tool_use_id"), str):
                    digest = hashlib.sha256(text.encode()).hexdigest()
                    tid = block.get("tool_use_id") or ""
                    if f"v2:{digest}:{tid}" in self.replacements:
                        block["content"] = self._preview(tid, text, digest) or text

    def enforce_budget(self, messages: list, budget: int = 0, *, stopped=None) -> int:
        """Budget each result batch independently, in place on the supplied request view."""
        budget = budget or TOOL_RESULT_BUDGET_CHARS
        newly_replaced = 0
        for msg in messages:
            if msg.get("role") != "user" or not isinstance(msg.get("content"), list):
                continue
            remaining = 0
            fresh = []
            for block in msg["content"]:
                if stopped is not None and stopped.is_set():
                    return newly_replaced
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                tid = block.get("tool_use_id") or ""
                text = block.get("content")
                if not isinstance(text, str):
                    continue
                if len(text) > PREVIEW_CHARS and isinstance(tid, str):
                    digest = hashlib.sha256(text.encode()).hexdigest()
                    key = f"v2:{digest}:{tid}"
                    if key in self.replacements:
                        block["content"] = self._preview(tid, text, digest) or text
                    elif key not in self.seen_ids:
                        fresh.append((block, tid, digest, key))
                remaining += len(block["content"])
            for block, tid, digest, key in sorted(fresh, key=lambda c: -len(c[0]["content"])):
                if stopped is not None and stopped.is_set():
                    return newly_replaced
                if remaining > budget:
                    text = block["content"]
                    replacement = self._preview(tid, text, digest, persist=True)
                    if replacement is None:
                        # A failed spill must remain eligible after a transient disk error.
                        continue
                    block["content"] = self.replacements[key] = replacement
                    remaining -= len(text) - len(replacement)
                    newly_replaced += 1
                self.seen_ids.add(key)
        return newly_replaced

    def project_history(self, messages: list, budget: int = 0, *, persist=True) -> list:
        """Project old completed pairs against one cumulative wire budget, not the transcript."""
        from xuloom.context.tool_history import project
        return project(self, messages, budget or TOOL_RESULT_BUDGET_CHARS, persist=persist)

    async def project_history_async(self, messages: list, budget: int = 0, *, context, enforce_budget=False) -> list:
        """Keep projections with file I/O off the loop and separate from live checkpoints."""
        if len(messages) < 64 and len(self.registry) < 16 and not any(
                isinstance(msg.get("content"), list) and any(
                    isinstance(block, dict) and block.get("type") == "tool_result" for block in msg["content"])
                for msg in messages):
            return self.project_history(messages, budget)
        import threading
        from xuloom.context.tool_history import project
        from xuloom.core.session_journal import _copy_tree
        from xuloom.tools.function import _run_sync
        from xuloom.core.run_result import PersistenceError

        # No live messages or mutable engine state are passed to the worker.
        # Cache rows are immutable snapshots. Only publish after a normal return.
        registry = self.registry
        worker = copy.copy(self)
        existing = set(registry)
        worker.registry = _copy_tree(registry)
        # When budgeting the same view, enforce_budget performs the preview pass.
        # Do not hash and verify each preview twice in a single request.
        previous = self.replacements.copy()
        worker.replacements = {} if enforce_budget else previous
        worker.seen_ids = self.seen_ids.copy()
        worker._verified = self._verified.copy()
        worker._exchange_cache = self._exchange_cache.copy()
        snapshot = _copy_tree(messages)
        stopped = threading.Event()
        def build():
            view = project(worker, snapshot, budget or TOOL_RESULT_BUDGET_CHARS, detached=True, stopped=stopped)
            if enforce_budget and not stopped.is_set():
                worker.replacements = previous
                worker.enforce_budget(view, budget, stopped=stopped)
            return view

        try:
            view = await _run_sync(context, build, {})
        finally:
            stopped.set()
        if self.registry is not registry or worker.get_session_dir() != self.get_session_dir():
            raise PersistenceError("Session changed while projecting tool receipts")
        for path in worker.registry.keys() - existing:
            registry.setdefault(path, worker.registry[path])
        if enforce_budget:
            self.seen_ids.update(worker.seen_ids)
            self.replacements.update(worker.replacements)
        self._exchange_cache = worker._exchange_cache
        self._verified.update(worker._verified)
        return view

    def render_summary(self) -> str:
        self.mark_existing_entries()
        active_entries = [item for item in self.registry.values() if item.get("exists")]
        missing_entries = [item for item in self.registry.values() if not item.get("exists")]
        return (
            f"Content replacements: active={len(active_entries)}, "
            f"missing={len(missing_entries)}, "
            f"budget_replaced={len(self.replacements)}, "
            f"cleanup_events={len(self.cleanup_history)}"
        )
