"""Temporarily hold tool dispatch while a voice command is being settled."""
import asyncio
import time
import uuid


class VoiceGate:
    """One session gate. A stale recorder cannot release a newer recording."""

    def __init__(self, *, timeout=60.0, clock=time.monotonic):
        self.timeout = timeout
        self.clock = clock
        self.identity = None
        self.deadline = 0.0
        self.abort = None
        self.released = asyncio.Event()
        self.released.set()
        self.owner = self.hook = self.timer = None

    def attach(self, engine):
        # A permanent BeforeToolUse hook is an ordering barrier even when idle.
        if self.owner is not engine:
            self.detach()
            self.hook = engine.add_hook("BeforeToolUse", before_tool)
            self.owner = engine
        if self.timer is None:
            self.timer = asyncio.get_running_loop().call_later(self.timeout, self.expire)

    def expire(self):
        self.timer = None
        remaining = self.deadline - self.clock()
        if remaining > 0 and self.identity:
            self.timer = asyncio.get_running_loop().call_later(remaining, self.expire)
        else:
            self.end(self.identity)

    def detach(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.owner is not None:
            self.owner.remove_hook(self.hook)
            self.owner = self.hook = None

    def begin(self, identity, abort):
        try:
            uuid.UUID(identity)
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid voice input ID") from None
        self.identity = identity
        self.abort = abort
        self.deadline = self.clock() + self.timeout
        self.released.clear()
        return {"id": identity, "holding": True}

    def renew(self, identity):
        """Extend only the active recording, including while transcription is in flight."""
        if identity and identity == self.identity:
            self.deadline = self.clock() + self.timeout
        return {"id": self.identity, "holding": self.identity is not None}

    def end(self, identity):
        if not identity or identity != self.identity:
            return {"id": self.identity, "holding": self.identity is not None}
        self.identity = None
        self.abort = None
        self.deadline = 0.0
        self.released.set()
        self.detach()
        return {"id": identity, "holding": False}

    async def wait(self):
        """Wait outside the model loop; engine stop checks still own cancellation."""
        while self.identity is not None:
            identity = self.identity
            remaining = self.deadline - self.clock()
            if remaining <= 0:
                self.end(identity)
                return
            if self.abort is not None and self.abort.is_set():
                self.end(identity)
                return
            released = asyncio.create_task(self.released.wait())
            stopped = asyncio.create_task(self.abort.wait()) if self.abort is not None else None
            try:
                await asyncio.wait({released, *([stopped] if stopped else [])}, timeout=remaining,
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                released.cancel()
                if stopped is not None:
                    stopped.cancel()
                await asyncio.gather(released, *([stopped] if stopped else []), return_exceptions=True)
            if identity == self.identity and self.abort is not None and self.abort.is_set():
                self.end(identity)


_GATES = {}


def gate(identity):
    return _GATES.setdefault(identity, VoiceGate())


async def before_tool(payload):
    current = _GATES.get(payload.get("session_id"))
    if current is not None:
        await current.wait()
    return None


def close(payload):
    identity = payload.get("session_id")
    current = _GATES.pop(identity, None)
    if current is not None and current.identity is not None:
        current.end(current.identity)
    return None
