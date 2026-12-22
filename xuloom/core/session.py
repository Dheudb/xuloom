import asyncio
from dataclasses import dataclass
from contextlib import suppress
from concurrent.futures import ThreadPoolExecutor
import os
import json
import time
import hashlib
from pathlib import Path
from xuloom.core.storage import session_directory, data_directory, IOPath, file_hash
from xuloom.core import session_journal as journal
from xuloom.core.session_lock import SessionLock, SessionConflictError, session_identity

_PUBLICATIONS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="xuloom-checkpoint")


@dataclass(frozen=True)
class _Snapshot:
    path: str
    state: dict
    version: tuple
    size: int
    base: journal.Baseline | None


class SessionManager:
    """Own writer leases, revisions and one detached large-session baseline."""
    def __init__(self, session_dir=None, cwd=None):
        self.cwd = os.path.realpath(cwd or os.getcwd())
        self.session_dir = str(session_dir if session_dir is not None else session_directory(cwd))
        IOPath(self.session_dir).mkdir(parents=True, exist_ok=True)
        self.last_save_error = ""
        self.last_save_path = ""
        self.last_save_ok = True
        self._writers = {}
        self._versions = {}
        self._sizes = {}
        self._baseline: journal.Baseline | None = None
        self._pending_publication = None
        self.checkpoint_lock = asyncio.Lock()
        self._deleted_sessions = set()
        self.lock_directory = Path(self.session_dir) / ".locks" if session_dir is not None else data_directory() / "session-locks"
        self.central = session_dir is None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release_writer()

    def acquire_writer(self, session_id):
        self._settle_publication()
        session_id = session_identity(session_id)
        if session_id in self._deleted_sessions:
            raise SessionConflictError("This owner deleted the session; create a new engine before executing or saving.")
        created = session_id not in self._writers
        if session_id not in self._writers:
            lock = SessionLock(self.lock_directory, session_id)
            lock.acquire()
            self._writers[session_id] = lock
        if self.central:
            try:
                from xuloom.core.session_mutation import recover_pending
                recover_pending(session_id, self._writers)
            except BaseException as error:
                if created:
                    self.release_writer(session_id)
                if isinstance(error, (OSError, ValueError, KeyError)):
                    raise SessionConflictError("Pending session storage operation could not finish; history was preserved. Resolve the storage error before executing: " + str(error)) from error
                raise

    def release_writer(self, session_id=None):
        self._settle_publication()
        if self._baseline and (session_id is None or self._baseline.path == self._session_path(session_id)):
            self._baseline = None
        for identity in list(self._writers):
            if session_id is None or identity == session_id:
                self._writers.pop(identity).close()

    def owns_writer(self, session_id):
        return session_id in self._writers

    @staticmethod
    def _payload_revision(payload, *, legacy=False):
        if legacy and isinstance(payload, list):
            return 0
        if (not isinstance(payload, dict) or not isinstance(payload.get("messages", []), list)
                or not isinstance(payload.get("metadata", {}), dict)):
            raise SessionConflictError("Invalid session checkpoint structure; existing history was preserved.")
        revision = payload.get("revision", 0)
        if type(revision) is not int or revision < 0:
            raise SessionConflictError("Invalid session revision: expected a non-negative integer; existing history was preserved.")
        return revision

    @classmethod
    def _decode(cls, data, *, child=False):
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError) as error:
            raise SessionConflictError("Session checkpoint could not be decoded; existing history was preserved.") from error
        revision = cls._payload_revision(payload, legacy=not child)
        return payload, (revision, hashlib.sha256(data).hexdigest())

    def _version(self, path):
        known = self._versions.get(path)
        base = self._baseline
        try:
            if known and base and base.path == path:
                if file_hash(path) != known[1]:
                    raise SessionConflictError("Session changed since it was loaded. Reload before saving.")
                base.verify()
                return known
            if self._sizes.get(path, 0) < journal.MIN_ACTIVITY_BYTES:
                raw = IOPath(path).read_bytes()
                if known and hashlib.sha256(raw).hexdigest() == known[1]:
                    return known
                return self._decode(raw)[1]
            payload, raw, _ = journal.read_state(path)
        except FileNotFoundError:
            return (0, None)
        return self._payload_revision(payload, legacy=True), hashlib.sha256(raw).hexdigest()

    def _freeze(self, path, messages, metadata):
        base = self._baseline
        if base and base.path == path and isinstance(messages, list):
            frozen, keep = base.freeze(messages, self._make_json_safe)
        else:
            frozen, keep = self._make_json_safe(messages), 0
        return {"messages": frozen, "metadata": self._make_json_safe(metadata)}, keep

    def _session_path(self, session_id):
        return os.path.join(self.session_dir, session_identity(session_id) + ".json")

    def _save(self, path, payload, owner, keep=None):
        self._payload_revision(payload)
        owned = self.owns_writer(owner)
        self.acquire_writer(owner)
        try:
            self._acknowledge(path, self._publish(path, payload, keep))
        except BaseException:
            if not owned:
                self.release_writer(owner)
            raise

    def _publish(self, path, payload, keep):
        current = self._version(path)
        expected = self._versions.get(path, (0, None))
        if current != expected:
            raise SessionConflictError("Session changed since it was loaded. Reload the latest state before executing or saving; the existing checkpoint was preserved.")
        payload["revision"] = current[0] + 1
        base = self._baseline
        if keep is not None and base and base.path == path:
            delta = base.prepare(payload, keep)
            if delta:
                head, next_base = delta
                digest, _ = self._write_json_atomic(path, head)
                if not base.entries:
                    next_base = next_base.after_commit()
                return (payload["revision"], digest), next_base.size, next_base
        rotating = keep is not None and base is not None and base.path == path
        if rotating:
            from xuloom.core.storage import atomic_chunks
            digest, size = atomic_chunks(path, journal.snapshot_chunks(payload))
        else:
            digest, size = self._write_json_atomic(path, payload)
        next_base = None
        if keep is not None:
            if journal.needs_baseline(size, payload["metadata"]):
                messages = payload["messages"]
                flags = (base.flags(messages, keep) if base and base.path == path
                         else bytes(map(journal._numeric, messages)))
                next_base = journal.Baseline(path, payload["revision"], digest, size, messages, [], numeric=flags,
                                             recent=journal.recent_rows(payload["metadata"]))
            # A full primary is self-contained. A failed cleanup is harmless.
            if rotating or self._sizes.get(path, 0) >= journal.MIN_ACTIVITY_BYTES:
                with suppress(OSError):
                    journal.snapshot_path(path).unlink(missing_ok=True)
        return (payload["revision"], digest), size, next_base

    def _acknowledge(self, path, published):
        self._versions[path], self._sizes[path], base = published
        if base or (self._baseline and self._baseline.path == path):
            self._baseline = base

    def _settle_publication(self):
        # Synchronous callers (including steering and close) must never pass a
        # submitted write. The worker depends only on files and detached data.
        if self._pending_publication is None:
            return
        path, job = self._pending_publication
        try:
            self._acknowledge(path, job.result())
            self.last_save_error = ""
            self.last_save_ok = True
        except Exception as error:
            self.last_save_error = str(error)
            self.last_save_ok = False
        finally:
            self.last_save_path = path
            self._pending_publication = None

    def large_session(self, session_id):
        return self._sizes.get(self._session_path(session_id), 0) >= 256 * 1024

    async def save_owned_checkpoint(self, session_id, messages, metadata, *, child=None):
        """Publish a detached checkpoint while retaining the existing writer."""
        if not self.owns_writer(session_id):
            raise SessionConflictError("Checkpoint requires the current session writer")
        path = ""
        try:
            self.acquire_writer(session_id)
            if child is None:
                path = self._session_path(session_id)
                payload, keep = self._freeze(path, messages, metadata)
            else:
                path = self.get_subagent_transcript_path(child)
                child_payload, _ = self._subagent_payload(child, {
                    "messages": messages, "metadata": metadata, "session_id": session_id,
                })
                payload, keep = self._make_json_safe(child_payload), None
            self._payload_revision(payload)
            job = _PUBLICATIONS.submit(self._publish, path, payload, keep)
        except Exception as error:
            self.last_save_path, self.last_save_ok, self.last_save_error = path, False, str(error)
            return False
        self._pending_publication = (path, job)
        # Shield the actual publication even if the owner is cancelled repeatedly.
        waiting = asyncio.wrap_future(job)
        cancelled = False
        try:
            while not waiting.done():
                try:
                    await asyncio.shield(waiting)
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    break
        finally:
            if self._pending_publication and self._pending_publication[1] is job:
                self._settle_publication()
        failure = waiting.exception()
        if cancelled:
            raise asyncio.CancelledError
        return failure is None

    def check_current(self, session_id):
        path = self._session_path(session_id)
        self._check_current_path(path)

    def check_subagent_current(self, agent_id):
        self._check_current_path(self.get_subagent_transcript_path(agent_id))

    def _check_current_path(self, path):
        self._settle_publication()
        if self._version(path) != self._versions.get(path, (0, None)):
            raise SessionConflictError("Session changed since it was loaded. Reload before executing; the existing checkpoint was preserved.")

    def load_subagent_transcript(self, agent_id):
        path = self.get_subagent_transcript_path(agent_id)
        data = IOPath(path).read_bytes()
        payload, version = self._decode(data, child=True)
        self._versions[path] = version
        return payload

    def _make_json_safe(self, value):
        if value is None or isinstance(value, (str, int, float, bool)):
            return value

        if isinstance(value, dict):
            return {
                str(key): self._make_json_safe(item)
                for key, item in value.items()
            }

        if isinstance(value, (list, tuple, set)):
            if type(value) is not list:
                from xuloom.core.receipt_store import ReceiptList
                if type(value) is ReceiptList:
                    return value._freeze_recent(self)
            return [self._make_json_safe(item) for item in value]

        if hasattr(value, "model_dump") and callable(value.model_dump):
            return self._make_json_safe(value.model_dump())

        if hasattr(value, "dict") and callable(value.dict):
            return self._make_json_safe(value.dict())

        if hasattr(value, "to_dict") and callable(value.to_dict):
            return self._make_json_safe(value.to_dict())

        if hasattr(value, "__dict__"):
            return self._make_json_safe(vars(value))

        return repr(value)

    def _write_json_atomic(self, path: str, payload: dict):
        from xuloom.core.storage import atomic_bytes
        content = journal.encode(payload)
        digest = hashlib.sha256(content).hexdigest()
        try:
            atomic_bytes(path, content)
        except OSError as error:
            # A publisher can report an error after replacing the destination.
            # A failed or different read must never advance our write baseline.
            try:
                published = IOPath(path).read_bytes()
            except OSError:
                raise error from None
            if published != content:
                raise
        return digest, len(content)
        
    def save_session_state(self, session_id: str, messages: list, metadata: dict | None = None):
        path = ""
        try:
            path = self._session_path(session_id)
            self._settle_publication()
            payload, keep = self._freeze(path, messages, metadata or {})
            self._save(path, payload, session_id, keep)
            self.last_save_ok = True
            self.last_save_error = ""
            self.last_save_path = path
            return True
        except Exception as e:
            self.last_save_ok = False
            self.last_save_error = str(e)
            self.last_save_path = path
            return False

    def save_session(self, session_id: str, messages: list):
        self.save_session_state(session_id, messages, metadata={})
            
    @classmethod
    def read_snapshot(cls, path):
        """Validate and detach once, before a desktop engine or writer exists."""
        path = str(path)
        payload, data, base = journal.read_state(path)
        revision = cls._payload_revision(payload, legacy=True)
        digest = hashlib.sha256(data).hexdigest()
        size = len(data)
        del data
        if isinstance(payload, list):
            payload = {"messages": payload}
        messages = payload.get("messages", [])
        if base is None and journal.needs_baseline(size, payload.get("metadata")):
            base = journal.Baseline(path, revision, digest, size, messages, [],
                                    recent=journal.recent_rows(payload.get("metadata")))
        state = {"messages": messages, "metadata": payload.get("metadata", {}), "_valid": True}
        return _Snapshot(path, state, (revision, digest), base.size if base else size,
                         base.detached() if base else None)

    def accept_snapshot(self, session_id, snapshot):
        path = self._session_path(session_id)
        if path != snapshot.path:
            raise SessionConflictError("Snapshot belongs to another session")
        self._versions[path] = snapshot.version
        self._sizes[path] = snapshot.size
        if snapshot.base or (self._baseline and self._baseline.path == path):
            self._baseline = snapshot.base
        return snapshot.state

    def load_session_state(self, session_id: str) -> dict:
        self._settle_publication()
        try:
            snapshot = self.read_snapshot(self._session_path(session_id))
        except FileNotFoundError:
            return {"messages": [], "metadata": {}}
        return self.accept_snapshot(session_id, snapshot)

    def load_session(self, session_id: str) -> list:
        return self.load_session_state(session_id).get("messages", [])

    @staticmethod
    def _subagent_payload(agent_id, payload):
        owner = payload.get("session_id") or payload.get("metadata", {}).get("delegation", {}).get("owner_session_id") or agent_id
        nested = payload.get("metadata", {}).get("agent", {}).get("agent_id")
        if payload.get("agent_id", agent_id) != agent_id or nested not in (None, agent_id):
            raise ValueError("Subagent checkpoint identity does not match its destination")
        delegated_owner = payload.get("metadata", {}).get("delegation", {}).get("owner_session_id")
        if delegated_owner is not None and owner != delegated_owner:
            raise ValueError("Subagent checkpoint owner does not match its delegation")
        payload = {**payload, "agent_id": agent_id, "session_id": owner}
        return payload, owner

    def save_subagent_transcript(self, agent_id: str, payload: dict):
        path = ""
        try:
            path = self.get_subagent_transcript_path(agent_id)
            payload, owner = self._subagent_payload(agent_id, payload)
            self._save(path, self._make_json_safe(payload), owner)
            self.last_save_ok = True
            self.last_save_error = ""
            self.last_save_path = path
            return True
        except Exception as e:
            self.last_save_ok = False
            self.last_save_error = str(e)
            self.last_save_path = path
            return False

    def get_subagent_transcript_path(self, agent_id: str) -> str:
        agent_id = session_identity(agent_id)
        subagent_dir = os.path.join(self.session_dir, "subagents")
        IOPath(subagent_dir).mkdir(parents=True, exist_ok=True)
        return os.path.join(subagent_dir, f"{agent_id}.json")
            
    def get_recent_sessions(self) -> str:
        """Returns string representation of the last 5 sessions."""
        try:
            files = [f for f in os.listdir(IOPath(self.session_dir)) if f.endswith('.json')]
            if not files:
                return "No existing sessions found."
                
            sorted_files = sorted(
                files, 
                key=lambda x: IOPath(self.session_dir, x).stat().st_mtime,
                reverse=True
            )
            
            out = "[bold cyan]Active Sessions Cache[/bold cyan]\n"
            for f in sorted_files[:5]:
                sid = f.replace('.json', '')
                mtime = IOPath(self.session_dir, f).stat().st_mtime
                time_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(mtime))
                # Listing history must not replace the loaded execution snapshot's revision.
                state = json.loads(IOPath(self.session_dir, f).read_bytes())
                if not isinstance(state, dict):
                    state = {}
                metadata = state.get("metadata", {})
                mode = metadata.get("plan", {}).get("mode", "normal")
                todo_count = len(metadata.get("todos", []))
                subagent_count = len(metadata.get("subagents", []))
                sandbox = metadata.get("sandbox", {})
                sandbox_label = sandbox.get("branch", "none") if sandbox else "none"
                out += (
                    f"  - ID: [green]{sid}[/green] (Last Modified: {time_str})\n"
                    f"    mode={mode}, todos={todo_count}, subagents={subagent_count}, sandbox={sandbox_label}\n"
                )
            out += "\n[dim]To resume, type: /resume <ID>[/dim]"
            return out
        except Exception as e:
            return f"Error retrieving sessions: {e}"

    def delete_session(self, session_id: str) -> bool:
        session_id = session_identity(session_id)
        if session_id in self._deleted_sessions:
            return False
        owned = self.owns_writer(session_id)
        self.acquire_writer(session_id)
        try:
            path = self._session_path(session_id)
            found = IOPath(path).exists()
            if self.central:
                from xuloom.core.session_mutation import mutate
                mutate({"action": "delete", "sessions": [{"project": self.cwd, "session_id": session_id}]}, held=self._writers)
            else:
                if found:
                    IOPath(path).unlink()
                journal.snapshot_path(path).unlink(missing_ok=True)
                self._cleanup_subagents_for_session(session_id)
            self._cleanup_plan_files_for_session(session_id)
            self._versions.pop(path, None)
            self._sizes.pop(path, None)
            return found
        finally:
            # Deletion retires this owner's in-memory history, even if later resource cleanup fails.
            # Otherwise engine.aclose() could recreate the checkpoint that the user just removed.
            if not IOPath(self._session_path(session_id)).exists():
                self._deleted_sessions.add(session_id)
                self.release_writer(session_id)
            elif not owned:
                self.release_writer(session_id)

    def _cleanup_subagents_for_session(self, session_id: str):
        """Remove subagent transcripts that belong to the given session."""
        subagent_dir = os.path.join(self.session_dir, "subagents")
        if not IOPath(subagent_dir).is_dir():
            return
        for fname in os.listdir(IOPath(subagent_dir)):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(subagent_dir, fname)
            try:
                with IOPath(fpath).open("r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("session_id") == session_id:
                    IOPath(fpath).unlink()
            except Exception:
                pass

    def _cleanup_plan_files_for_session(self, session_id: str):
        """Remove plan files generated by the given session."""
        try:
            from xuloom.features.plans import get_plan_file_path, get_plans_directory
        except ImportError:
            return
        plan_path = get_plan_file_path(session_id)
        if os.path.exists(plan_path):
            os.unlink(plan_path)
        plans_dir = get_plans_directory()
        if not os.path.isdir(plans_dir):
            return
        from xuloom.features.plans import _make_plan_slug
        slug = _make_plan_slug(session_id)
        for fname in os.listdir(plans_dir):
            if fname.startswith(slug) and fname.endswith(".md"):
                try:
                    os.unlink(os.path.join(plans_dir, fname))
                except Exception:
                    pass

    def list_session_ids(self) -> list:
        try:
            files = [f for f in os.listdir(IOPath(self.session_dir)) if f.endswith('.json')]
            return [f.replace('.json', '') for f in sorted(
                files,
                key=lambda x: IOPath(self.session_dir, x).stat().st_mtime,
                reverse=True,
            )]
        except Exception:
            return []

    def clear_all_sessions(self) -> int:
        identities = self.list_session_ids()
        acquired = []
        try:
            # Preflight every writer before deleting anything. A busy session is explicit,
            # and a failed batch never retains leases acquired solely for deletion.
            for sid in identities:
                if not self.owns_writer(sid):
                    self.acquire_writer(sid)
                    acquired.append(sid)
            return sum(self.delete_session(sid) for sid in identities)
        finally:
            for sid in acquired:
                self.release_writer(sid)
