from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace

from router.routing.types import session_digest


@dataclass(frozen=True)
class AffinityEntry:
    model: str
    target_id: str
    tree_revision: str
    ttl_seconds: int
    expires_at: float


class SessionAffinity:
    def __init__(self, *, max_entries: int = 10000, clock=time.monotonic):
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.max_entries = max_entries
        self.clock = clock
        self._entries: OrderedDict[str, AffinityEntry] = OrderedDict()
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(
        self, session_id: str, *, tree_revision: str, touch: bool = True,
    ) -> AffinityEntry | None:
        if not session_id:
            return None
        key = session_digest(session_id)
        now = self.clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.expires_at <= now or entry.tree_revision != tree_revision:
                if touch:
                    self._entries.pop(key, None)
                return None
            if not touch:
                return entry
            entry = replace(entry, expires_at=now + entry.ttl_seconds)
            self._entries[key] = entry
            self._entries.move_to_end(key)
            return entry

    def put_if_absent(
        self, session_id: str, model: str, *, target_id: str,
        tree_revision: str, ttl_seconds: int,
    ) -> bool:
        if not session_id:
            return False
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be positive")
        key = session_digest(session_id)
        now = self.clock()
        with self._lock:
            current = self._entries.get(key)
            if (
                current is not None
                and current.expires_at > now
                and current.tree_revision == tree_revision
            ):
                return False
            self._entries.pop(key, None)
            self._entries[key] = AffinityEntry(
                model=model,
                target_id=target_id,
                tree_revision=tree_revision,
                ttl_seconds=ttl_seconds,
                expires_at=now + ttl_seconds,
            )
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            return True

    def invalidate(self, session_id: str, *, expected: AffinityEntry) -> bool:
        if not session_id:
            return False
        key = session_digest(session_id)
        with self._lock:
            if self._entries.get(key) is not expected:
                return False
            self._entries.pop(key, None)
            return True
