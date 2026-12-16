"""Versioned public environment data. One task may pin a view across awaits."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import RLock
from typing import Any, Iterator

from .server_environments import ServerEnvironments


@dataclass(frozen=True)
class EnvironmentSnapshot:
    revision: int
    sha256: str
    updated_at: str
    body: str
    assets: ServerEnvironments
    catalog: str = ""
    editor: str = ""

    @classmethod
    def build(cls, data: dict[str, Any], revision: int, updated_at: str, *,
              catalog: str = "", editor: str = "") -> EnvironmentSnapshot:
        # Keep display order in the body, but make the wire digest independent of JSON key order.
        canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return cls(revision, digest, updated_at, json.dumps(data, ensure_ascii=False),
                   ServerEnvironments.from_data(data), catalog, editor)

    @property
    def etag(self) -> str:
        return f'"{self.revision}-{self.sha256}"'

    def data(self) -> dict[str, Any]:
        return json.loads(self.body)

    def public(self) -> dict[str, Any]:
        return {"revision": self.revision, "sha256": self.sha256, "updated_at": self.updated_at,
                "environments": self.data()}


class EnvironmentSource:
    def __init__(self) -> None:
        self._lock = RLock()
        self._active: EnvironmentSnapshot
        self._pinned: ContextVar[EnvironmentSnapshot | None] = ContextVar("environment", default=None)

    def current(self) -> EnvironmentSnapshot:
        pinned = self._pinned.get()
        if pinned is not None:
            return pinned
        with self._lock:
            return self._active

    @contextmanager
    def pin(self, snapshot: EnvironmentSnapshot | None = None) -> Iterator[EnvironmentSnapshot]:
        view = snapshot or self.current()
        token = self._pinned.set(view)
        try:
            yield view
        finally:
            self._pinned.reset(token)
