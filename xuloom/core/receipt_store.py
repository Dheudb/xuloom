"""Engine-owned call receipts; lifetime and indexing are per session."""
from __future__ import annotations

import copy
from itertools import chain, islice
import weakref
from typing import TypeVar, TypedDict

T = TypeVar("T")


class ToolIntent(TypedDict, total=False):
    tool_use_id: str
    tool_name: str
    requested_name: str
    user_turn_id: str
    input_preview: str
    status: str
    input_digest: str
    execution_digest: str
    read_only: bool
    phase: str
    recovery_uncertain: bool


class ToolReceipt(TypedDict, total=False):
    tool_use_id: str
    tool_name: str
    requested_name: str
    user_turn_id: str
    input_digest: str
    declaration_digest: str
    receipt_scope: str
    result_preview: str
    tool_result: dict[str, object]
    status: str
    execution_status: str
    execution_started: bool
    delivery_status: str
    delivery_error: str
    error_code: str
    metadata: dict[str, object]
    media: list[dict[str, object]]
    compacted: bool
    continuation_observation_hash: str
    command_status: dict[str, object]
    observation_digest: str


def _tracked(method):
    """Legacy edits invalidate the cache, including edits inside native blocks."""
    def mutate(self, *args, **kwargs):
        owner = self._owner()
        if owner is not None:
            owner._invalidate()
        return method(self, *args, **kwargs)
    return mutate


class _Object(dict):
    __slots__ = ("_owner",)
    _owner: weakref.ReferenceType[ReceiptList]
    __setitem__ = _tracked(dict.__setitem__)
    __delitem__ = _tracked(dict.__delitem__)
    __ior__ = _tracked(dict.__ior__)
    clear = _tracked(dict.clear)
    update = _tracked(dict.update)
    pop = _tracked(dict.pop)
    popitem = _tracked(dict.popitem)
    setdefault = _tracked(dict.setdefault)

    def __copy__(self):
        return dict(self)

    def __deepcopy__(self, memo):
        return copy.deepcopy(dict(self), memo)


class _Array(list[T]):
    __slots__ = ("_owner",)
    _owner: weakref.ReferenceType[ReceiptList]
    __setitem__ = _tracked(list.__setitem__)
    __delitem__ = _tracked(list.__delitem__)
    __iadd__ = _tracked(list.__iadd__)
    __imul__ = _tracked(list.__imul__)
    insert = _tracked(list.insert)
    extend = _tracked(list.extend)
    append = _tracked(list.append)
    pop = _tracked(list.pop)
    remove = _tracked(list.remove)
    reverse = _tracked(list.reverse)
    sort = _tracked(list.sort)
    clear = _tracked(list.clear)

    def __copy__(self):
        return list(self)

    def __deepcopy__(self, memo):
        return copy.deepcopy(list(self), memo)


def _adopt(value, owner):
    """Copy JSON containers, sharing only immutable leaves and same-owner rows."""
    if isinstance(value, dict):
        obj = value if isinstance(value, _Object) and value._owner is owner else _Object()
        obj._owner = owner
        for key, item in value.items():
            dict.__setitem__(obj, key, _adopt(item, owner))
        return obj
    if isinstance(value, (list, tuple)):
        if isinstance(value, _Array) and value._owner is owner:
            for i, item in enumerate(value):
                list.__setitem__(value, i, _adopt(item, owner))
            return value
        arr = _Array(_adopt(v, owner) for v in value)
        arr._owner = owner
        return arr
    return value


def _key(row):
    return row.get("user_turn_id"), row.get("tool_use_id")


class ReceiptList(_Array[ToolReceipt]):
    """Newest first, including all active-turn evidence, not just UI previews.

    Engine writes use record(). Legacy list edits invalidate the derived lookup
    and JSON cache; neither is persisted or shared with a different engine.
    """

    def __init__(self, rows=()):
        self._owner = weakref.ref(self)
        self._index: dict[tuple[str | None, str | None], ToolReceipt] = {}
        self._frozen: list[dict[str, object]] = []
        self._dirty = False
        super().__init__(_adopt(row, self._owner) for row in rows)
        for row in self:
            if row.get("tool_result"):
                self._index.setdefault(_key(row), row)

    def __copy__(self):
        return ReceiptList(self)

    def __deepcopy__(self, memo):
        return ReceiptList(self)

    def _invalidate(self):
        self._index.clear()
        self._dirty = True
        self._frozen.clear()

    def _prepare(self):
        if self._dirty:
            index: dict[tuple[str | None, str | None], ToolReceipt] = {}
            for i, row in enumerate(self):
                row = _adopt(row, self._owner)
                list.__setitem__(self, i, row)
                if row.get("tool_result"):
                    index.setdefault(_key(row), row)
            self._index = index
            self._dirty = False

    def lookup(self, owner: str, call_id: str) -> ToolReceipt | None:
        self._prepare()
        return self._index.get((owner, call_id))

    def record(self, row: ToolReceipt, prior_limit: int) -> "ReceiptList":
        self._prepare()
        turn = row.get("user_turn_id")
        active = self
        if self and self[0].get("user_turn_id") != turn:
            current = [r for r in self if r.get("user_turn_id") == turn]
            older = (r for r in self if r.get("user_turn_id") != turn)
            active = ReceiptList(chain(current, islice(older, prior_limit)))
        stored = _adopt(row, active._owner)
        list.insert(active, 0, stored)
        active._index[_key(stored)] = stored
        return active

    def _freeze_recent(self, manager) -> list[dict[str, object]]:
        """Only convert new rows. The checkpoint owns its detached list."""
        from xuloom.core.session import SessionManager
        self._prepare()
        added = len(self) - len(self._frozen)
        if added:
            self._frozen[:0] = [SessionManager._make_json_safe(manager, row) for row in self[:added]]
        return self._frozen.copy()


def candidates(rows, owner, call_id):
    if isinstance(rows, ReceiptList):
        found = rows.lookup(owner, call_id)
        return (found,) if found is not None else ()
    return rows
